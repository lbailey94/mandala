"""Focused unit & E2E tests for Thread 1 enforcement, transport, and CB/karma-debt wiring."""
from __future__ import annotations

import inspect
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT / "LAKSHMI"))

from continuity_receipt import keys  # noqa: E402
import dashboard as lakshmi_dashboard  # noqa: E402
from gate_lite import ctl  # noqa: E402
from gate_lite.gnosis import GnosisTelemetry, RECENT_EFFECT_EVENTS_MAX  # noqa: E402
from gate_lite.homeostat import karma_actuation_armed, read_gate_karmic_telemetry  # noqa: E402
from gate_lite.mcp_server import McpHttpServer, McpServer  # noqa: E402
from gate_lite.orchestrator import (  # noqa: E402
    Orchestrator,
    PassError,
    PolicyError,
    SandboxRunner,
    SliceRunner,
)
from test_env import controlled_test_env  # noqa: E402

WORKSPACE_ROOT = "/workspace"


def _make_orch(state_dir: Path, **kwargs) -> tuple[Orchestrator, str]:
    agent_did, _ = keys.generate(keys.deterministic_seed("w2-t1-agent"))
    gate_did, gate_key = keys.generate(keys.deterministic_seed("w2-t1-gate"))
    orch = Orchestrator(state_dir, gate_id="gate-w2-t1", gate_key=gate_key, gate_did=gate_did, **kwargs)
    orch.add_tenant("t1", [agent_did])
    return orch, agent_did


def _http_post_mcp(port: int, msg: dict) -> dict:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/mcp",
        data=json.dumps(msg).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


class TestSliceRunnerForwarding(unittest.TestCase):
    def test_signature_parity_with_sandbox_runner(self):
        slice_params = list(inspect.signature(SliceRunner.run).parameters.keys())
        sandbox_params = list(inspect.signature(SandboxRunner.run).parameters.keys())
        self.assertEqual(slice_params, sandbox_params)

    def test_slice_runner_forwards_tmpdir_and_ptrace_strace(self):
        with tempfile.TemporaryDirectory() as td:
            wrapper = Path(td) / "mandala-sandbox-landlock"
            wrapper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            wrapper.chmod(0o755)
            runner = SliceRunner(str(wrapper), sandbox_class="landlock")
            runner.sandbox_class = "landlock"
            runner._require_profile = lambda: None  # bypass pinned sha256 check in unit test
            runner._inspect_kill = lambda slot, proc: None

            slot = {"slot_id": "s1", "quotas": {"mem_mb": 128, "wall_ms": 5000}}
            payload = json.dumps({"program": "/bin/echo", "args": ["hi"], "workspace": td})

            seen_argvs: list[list[str]] = []

            def fake_popen(argv, **kwargs):
                if argv and argv[0] == "systemd-run":
                    seen_argvs.append(list(argv))
                proc = MagicMock()
                proc.pid = 12345
                proc.returncode = 0
                proc.communicate.return_value = (b"hi\n", b"")
                return proc

            with patch("gate_lite.orchestrator.subprocess.Popen", side_effect=fake_popen), \
                 patch("gate_lite.orchestrator.os.getpgid", return_value=12345):
                res1 = runner.run(slot, payload, read_set_observer="none", track_tmpdir_writes=True)
                self.assertEqual(res1.read_set_observer, "none")
                self.assertEqual(res1.resources["cpu_ms"], 0)
                self.assertTrue(any(a.startswith("--setenv=TMPDIR=") for a in seen_argvs[0]))

                res2 = runner.run(slot, payload, read_set_observer="ptrace-strace")
                self.assertEqual(res2.read_set_observer, "ptrace-strace")
                self.assertTrue(any("strace" in a for a in seen_argvs[1]))


class TestTransportsOptInParams(unittest.TestCase):
    def test_ctl_pass_and_exec_opt_in_and_omission_compat(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, controlled_test_env()):
            state = Path(td) / "state"
            agent_did, _ = keys.generate(keys.deterministic_seed("ctl-w2-t1"))
            eff_file = Path(td) / "eff.json"
            eff_file.write_text(json.dumps({"pure": True}), encoding="utf-8")

            self.assertEqual(ctl.main(["--state", str(state), "--demo", "tenant-add", "--tenant", "t1", "--agent", agent_did]), 0)

            # Omission backwards-compat
            self.assertEqual(ctl.main(["--state", str(state), "--demo", "pass", "--tenant", "t1", "--agent", agent_did]), 0)

            # Opt-in --declared-effects on pass and --declared-effects/@file + --read-set-observer + --strict-assurance on exec
            import io
            from contextlib import redirect_stdout
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ctl.main([
                    "--state", str(state), "--demo", "pass",
                    "--tenant", "t1", "--agent", agent_did,
                    "--declared-effects", f"@{eff_file}",
                ])
            self.assertEqual(rc, 0)
            p = json.loads(buf.getvalue())

            payload = json.dumps({"program": "/bin/echo", "args": ["ok"], "workspace": WORKSPACE_ROOT})
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = ctl.main([
                    "--state", str(state), "--demo", "exec",
                    "--tenant", "t1", "--slot", p["slot_id"],
                    "--payload-ref", payload, "--token", p["token"],
                    "--declared-effects", '{"pure": true}',
                    "--read-set-observer", "none",
                    "--strict-assurance",
                ])
            self.assertEqual(rc2, 0)
            ex = json.loads(buf2.getvalue())
            self.assertEqual(ex["exit"], 0)

    def test_mcp_and_http_opt_in_and_omission_compat(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, controlled_test_env()):
            orch, agent_did = _make_orch(Path(td) / "state")
            mcp = McpServer(orch, "t1")
            server = McpHttpServer(("127.0.0.1", 0), mcp)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                tools_resp = _http_post_mcp(port, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
                self.assertIn("declared_effects", tools["mandala.pass"]["inputSchema"]["properties"])
                self.assertNotIn("declared_effects", tools["mandala.pass"]["inputSchema"]["required"])
                for k in ("declared_effects", "read_set_observer", "strict_assurance"):
                    self.assertIn(k, tools["mandala.exec"]["inputSchema"]["properties"])
                    self.assertNotIn(k, tools["mandala.exec"]["inputSchema"]["required"])

                # Omission backwards-compat over HTTP
                p1 = json.loads(_http_post_mcp(port, {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "mandala.pass", "arguments": {"agent": agent_did}},
                })["result"]["content"][0]["text"])
                e1 = json.loads(_http_post_mcp(port, {
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {
                        "name": "mandala.exec",
                        "arguments": {
                            "agent": agent_did, "slot": p1["slot_id"],
                            "payload_ref": json.dumps({"program": "/bin/echo", "args": ["compat"], "workspace": WORKSPACE_ROOT}),
                            "token": p1["token"],
                        },
                    },
                })["result"]["content"][0]["text"])
                self.assertEqual(e1["exit"], 0)

                # Opt-in over HTTP
                p2 = json.loads(_http_post_mcp(port, {
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {
                        "name": "mandala.pass",
                        "arguments": {"agent": agent_did, "declared_effects": {"pure": True}},
                    },
                })["result"]["content"][0]["text"])
                e2 = json.loads(_http_post_mcp(port, {
                    "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                    "params": {
                        "name": "mandala.exec",
                        "arguments": {
                            "agent": agent_did, "slot": p2["slot_id"],
                            "payload_ref": json.dumps({"program": "/bin/echo", "args": ["strict"], "workspace": WORKSPACE_ROOT}),
                            "token": p2["token"],
                            "declared_effects": {"pure": True},
                            "read_set_observer": "none",
                            "strict_assurance": False,
                        },
                    },
                })["result"]["content"][0]["text"])
                self.assertEqual(e2["exit"], 0)
            finally:
                server.shutdown()
                server.server_close()


class TestCbAndKarmaDebtConsumer(unittest.TestCase):
    def test_gnosis_telemetry_bounded_and_fail_soft_and_lakshmi_readonly(self):
        with tempfile.TemporaryDirectory() as td:
            primary = Path(td) / "gnosis_gate.json"
            # Unwritable mirror path (file where dir expected) must not crash
            bad_mirror = Path(td) / "not_a_dir"
            bad_mirror.write_text("x", encoding="utf-8")
            gt = GnosisTelemetry(
                primary,
                gate_id="g1",
                gate_did="did:key:z1",
                policy_version="v1",
                receipt_spec="0.5",
                mirror_path=bad_mirror / "mirror.json",
            )
            for i in range(RECENT_EFFECT_EVENTS_MAX + 5):
                snap = gt.record_effect_check(
                    slot_id=f"s{i}",
                    circuit_action="CB_OPEN" if i % 2 == 0 else "WARN",
                    debt="0.2500",
                    runner=None,
                    slot_counts={"total": 1},
                )
            self.assertEqual(len(snap["karmic_effects"]["recent_events"]), RECENT_EFFECT_EVENTS_MAX)
            self.assertEqual(snap["counters"]["effect_cb_open"], 8)
            self.assertEqual(snap["counters"]["effect_debt_nonzero"], 15)
            self.assertEqual(snap["karmic_effects"]["debt_total"], "3.7500")

            # homeostat & LAKSHMI read-only consumers
            hs_k = read_gate_karmic_telemetry(primary)
            self.assertTrue(hs_k["ok"])
            self.assertEqual(hs_k["effect_cb_open"], 8)
            self.assertEqual(hs_k["debt_total"], "3.7500")

            lak_snap = lakshmi_dashboard.gnosis_snapshot(
                str(Path(td) / "missing_lak"),
                gate_telemetry_path=str(primary),
                kekkai_stats_path=str(Path(td) / "missing_kekkai"),
                board_dir=str(Path(td) / "missing_board"),
            ) if hasattr(lakshmi_dashboard, "gnosis_snapshot") else lakshmi_dashboard.mandala_shell_snapshot(
                str(Path(td) / "missing_lak"),
                gate_telemetry_path=str(primary),
                kekkai_stats_path=str(Path(td) / "missing_kekkai"),
                board_dir=str(Path(td) / "missing_board"),
            )["gnosis"]
            self.assertEqual(lak_snap["gate_lite"]["karmic_effects"]["debt_total"], "3.7500")
            self.assertEqual(read_gate_karmic_telemetry(Path(td) / "absent.json")["ok"], False)

    def test_wm_actuation_zero_and_policy_quarantine_trip_and_reset(self):
        cb_open_env = {
            "schema": "mandala.effect_check.v1",
            "circuit_action": "CB_OPEN",
            "debt": 1.5,
            "violations": [{"kind": "write_violation", "weight": 1.5}],
        }
        payload = json.dumps({"program": "/bin/echo", "args": ["hi"], "workspace": WORKSPACE_ROOT})

        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, controlled_test_env()):
            # 1. WM_ACTUATION=0 -> telemetry-only even when karma_quarantine_enabled=True
            with patch.dict(os.environ, {"WM_ACTUATION": "0"}), \
                 patch("gate_lite.orchestrator.build_effect_check_envelope", return_value=dict(cb_open_env)):
                self.assertFalse(karma_actuation_armed())
                orch, agent_did = _make_orch(Path(td) / "s_disarmed", karma_quarantine_enabled=True)
                p1 = orch.pass_("t1", agent_did, declared_effects={"pure": True})
                orch.exec_("t1", p1["slot_id"], payload, token=p1["token"])
                snap = orch.gnosis_snapshot()
                self.assertEqual(snap["counters"]["effect_cb_open"], 1)
                self.assertEqual(snap["counters"]["karma_quarantine_trips"], 0)
                # Subsequent pass_ succeeds because WM_ACTUATION=0
                p2 = orch.pass_("t1", agent_did)
                self.assertIn("slot_id", p2)

            # 2. WM_ACTUATION=1 + karma_quarantine_enabled=True -> trips quarantine, blocks pass/exec, resets cleanly
            with patch.dict(os.environ, {"WM_ACTUATION": "1"}), \
                 patch("gate_lite.orchestrator.build_effect_check_envelope", return_value=dict(cb_open_env)):
                self.assertTrue(karma_actuation_armed())
                orch2, agent_did2 = _make_orch(Path(td) / "s_armed", karma_quarantine_enabled=True)
                p_pre = orch2.pass_("t1", agent_did2, declared_effects={"pure": True})
                p_other = orch2.pass_("t1", agent_did2)
                orch2.exec_("t1", p_pre["slot_id"], payload, token=p_pre["token"])

                snap2 = orch2.gnosis_snapshot()
                self.assertEqual(snap2["counters"]["karma_quarantine_trips"], 1)
                self.assertIn("tenant:t1", snap2["karmic_effects"]["quarantined_keys"])

                with self.assertRaises(PassError):
                    orch2.pass_("t1", agent_did2)
                with self.assertRaises(PolicyError):
                    orch2.exec_("t1", p_other["slot_id"], payload, token=p_other["token"])

                orch2.reset_karma_quarantine("t1", p_pre["slot_id"])
                p_after = orch2.pass_("t1", agent_did2)
                self.assertIn("slot_id", p_after)


if __name__ == "__main__":
    unittest.main()
