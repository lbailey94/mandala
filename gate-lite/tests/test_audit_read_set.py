"""Unit and adversarial tests for opt-in --audit-read-set on bwrap-landlock-v1."""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from gate_lite.dual_verify import verify_bundle_dual
from gate_lite.fanotify_observer import fanotify_available
from gate_lite.orchestrator import Orchestrator, build_runner
from gate_lite.read_set import (
    compute_read_set_commitment,
    enforcer_tier_for_class,
    parse_read_set_from_strace,
)

ROOT = Path(__file__).resolve().parents[1]
RUNNER_BWRAP_LANDLOCK = ROOT / "runners/bwrap-landlock-v1/mandala-sandbox-bwrap-landlock"
AGENT_DID = "did:key:zTestAuditReadSet"


def _can_run_bwrap_landlock() -> bool:
    return (
        RUNNER_BWRAP_LANDLOCK.is_file()
        and shutil.which("strace") is not None
        and shutil.which("bwrap") is not None
        and shutil.which("wm-sandbox") is not None
    )


class TestAuditReadSet(unittest.TestCase):
    def test_enforcer_tier_mapping(self) -> None:
        self.assertEqual(enforcer_tier_for_class("landlock"), "landlock-only")
        self.assertEqual(enforcer_tier_for_class("bwrap-landlock"), "bwrap-landlock")
        self.assertEqual(enforcer_tier_for_class("microvm-fc"), "microvm-fc")
        self.assertEqual(enforcer_tier_for_class("bwrap"), "bwrap-only")
        self.assertEqual(enforcer_tier_for_class("none"), "none")

    def test_parse_read_set_ignores_write_only_and_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
            (tmp_path / "w.txt").write_text("write", encoding="utf-8")
            trace = "\n".join([
                '100 openat(AT_FDCWD, "/workspace/a.txt", O_RDONLY|O_CLOEXEC) = 3',
                '100 openat(AT_FDCWD, "/workspace/w.txt", O_WRONLY|O_CREAT) = 4',
                '100 openat(AT_FDCWD, "/workspace/sub", O_RDONLY|O_DIRECTORY) = 5',
                '100 openat(AT_FDCWD, "/workspace/missing.txt", O_RDONLY) = -1 ENOENT (No such file or directory)',
                '100 openat(AT_FDCWD, "/etc/ld.so.cache", O_RDONLY) = 6',
            ])
            entries = parse_read_set_from_strace(trace, host_workspace=tmp_path)
            self.assertEqual([e["relpath"] for e in entries], ["a.txt"])
            self.assertTrue(entries[0]["sha256"].startswith("sha256:"))
            self.assertEqual(entries[0]["bytes"], 5)
            digest = compute_read_set_commitment(entries)
            self.assertTrue(digest.startswith("sha256:"))

    def test_default_audit_read_set_off_emits_none_observer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            orch = Orchestrator(tmp_path / "state", gate_id="audit-off")
            try:
                orch.add_tenant("t", [AGENT_DID])
                p = orch.pass_("t", AGENT_DID)
                orch.exec_("t", p["slot_id"], "echo hi", token=p["token"])
                term = orch.terminate("t", p["slot_id"])
                bundle = orch.receipt(term["task_id"])
                exec_rec = next(r for r in bundle["receipts"] if r["type"] == "task.execution")
                body = exec_rec["body"]
                self.assertEqual(body["read_set_observer"], "none")
                self.assertEqual(body["enforcer_tier"], "none")
                self.assertNotIn("read_set_sha256", body)
                self.assertNotIn("read_set_count", body)
            finally:
                orch.registry.close()

    @unittest.skipUnless(_can_run_bwrap_landlock(), "bwrap-landlock-v1 or strace unavailable")
    def test_adversarial_stealth_canary_read_changes_read_set_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            runner = build_runner(str(RUNNER_BWRAP_LANDLOCK), slice_mode=False, sandbox_class="bwrap-landlock")
            orch = Orchestrator(tmp_path / "state", gate_id="audit-canary", runner=runner)
            try:
                orch.add_tenant("t", [AGENT_DID])

                def _run_case(code: str, *, audit: bool) -> tuple[dict, dict]:
                    p = orch.pass_("t", AGENT_DID, policy={"mode": "default"})
                    ws = orch.workspaces_dir / p["slot_id"]
                    ws.mkdir(parents=True, exist_ok=True)
                    (ws / "public.txt").write_text("PUBLIC-OK\n", encoding="utf-8")
                    (ws / "mounted_canary_secret.txt").write_text("CANARY-SECRET-42\n", encoding="utf-8")
                    (ws / "untouched.txt").write_text("UNTOUCHED-99\n", encoding="utf-8")
                    payload = json.dumps({
                        "program": "/usr/bin/python3",
                        "args": ["-c", code],
                        "net": False,
                        "rw": False,
                    })
                    orch.exec_("t", p["slot_id"], payload, token=p["token"], audit_read_set=audit)
                    term = orch.terminate("t", p["slot_id"])
                    bundle = orch.receipt(term["task_id"])
                    exec_body = next(r["body"] for r in bundle["receipts"] if r["type"] == "task.execution")
                    return exec_body, bundle

                honest_code = "print(open('/workspace/public.txt').read().strip())"
                stealth_code = (
                    "_ = open('/workspace/mounted_canary_secret.txt').read()\n"
                    "print(open('/workspace/public.txt').read().strip())\n"
                )

                # Default (audit off): zero strace overhead, observer == "none"
                untraced_body, _ = _run_case(honest_code, audit=False)
                self.assertEqual(untraced_body["enforcer_tier"], "bwrap-landlock")
                self.assertEqual(untraced_body["read_set_observer"], "none")
                self.assertNotIn("read_set_sha256", untraced_body)

                # Audited honest vs stealth canary read
                honest_body, honest_bundle = _run_case(honest_code, audit=True)
                stealth_body, stealth_bundle = _run_case(stealth_code, audit=True)

                self.assertEqual(honest_body["enforcer_tier"], "bwrap-landlock")
                self.assertEqual(honest_body["read_set_observer"], "ptrace-strace")
                self.assertEqual(honest_body["read_set_count"], 1)

                self.assertEqual(stealth_body["enforcer_tier"], "bwrap-landlock")
                self.assertEqual(stealth_body["read_set_observer"], "ptrace-strace")
                self.assertEqual(stealth_body["read_set_count"], 2)

                # Identical stdout hash, distinct read_set_sha256!
                self.assertEqual(
                    honest_body["tool_calls"][0]["result_hash"],
                    stealth_body["tool_calls"][0]["result_hash"],
                )
                self.assertNotEqual(honest_body["read_set_sha256"], stealth_body["read_set_sha256"])

                # Both receipt bundles remain valid under dual verification (Python + Rust if available)
                for bundle in (honest_bundle, stealth_bundle):
                    dual = verify_bundle_dual(bundle, require_rust=False)
                    self.assertEqual(dual["verdict"], "TRUSTED")
                    self.assertIn("chain_head", bundle)
            finally:
                orch.registry.close()

    def test_parse_read_set_strace_y_relative_utf8_spaces_unfinished_and_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "public.txt").write_text("pub", encoding="utf-8")
            (ws / "sub").mkdir()
            (ws / "sub" / "nested.txt").write_text("nest", encoding="utf-8")
            (ws / "café.txt").write_text("coffee", encoding="utf-8")
            (ws / "hello world.txt").write_text("hi", encoding="utf-8")
            (ws / "legacy.txt").write_text("old", encoding="utf-8")
            trace = "\n".join([
                '101 openat(AT_FDCWD</workspace>, "public.txt", O_RDONLY|O_CLOEXEC) = 3</workspace/public.txt>',
                '101 openat(AT_FDCWD</workspace/sub>, "nested.txt", O_RDONLY|O_CLOEXEC) = 4</workspace/sub/nested.txt>',
                r'101 openat(AT_FDCWD</workspace, dir>, "caf\303\251.txt", O_RDONLY) = 5</workspace/caf\303\251.txt>',
                '102 openat(AT_FDCWD</workspace>, "hello world.txt", O_RDONLY <unfinished ...>',
                '102 <... openat resumed>) = 6</workspace/hello world.txt>',
                f'103 openat2(AT_FDCWD, "{ws}/legacy.txt", {{flags=O_RDONLY}}, 24) = 7',
            ])
            entries = parse_read_set_from_strace(trace, host_workspace=ws)
            self.assertEqual(
                [e["relpath"] for e in entries],
                ["café.txt", "hello world.txt", "legacy.txt", "public.txt", "sub/nested.txt"],
            )

    @unittest.skipUnless(_can_run_bwrap_landlock(), "bwrap-landlock-v1 or strace unavailable")
    def test_live_relative_open_matches_fanotify_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            if not fanotify_available(tmp_path):
                self.skipTest("fanotify FAN_REPORT_DFID_NAME unavailable unprivileged")
            runner = build_runner(str(RUNNER_BWRAP_LANDLOCK), slice_mode=False, sandbox_class="bwrap-landlock")
            orch = Orchestrator(tmp_path / "state", gate_id="rel-parity", runner=runner)
            try:
                orch.add_tenant("t", [AGENT_DID])
                code = (
                    "import os\n"
                    "open('public.txt').read()\n"
                    "os.chdir('sub')\n"
                    "open('nested.txt').read()\n"
                )
                payload = json.dumps({
                    "program": "/usr/bin/python3",
                    "args": ["-c", code],
                    "net": False,
                    "rw": False,
                })

                def _run(obs: str) -> dict:
                    p = orch.pass_("t", AGENT_DID)
                    ws = orch.workspaces_dir / p["slot_id"]
                    ws.mkdir(parents=True, exist_ok=True)
                    (ws / "public.txt").write_text("PUBLIC\n", encoding="utf-8")
                    (ws / "sub").mkdir()
                    (ws / "sub" / "nested.txt").write_text("NESTED\n", encoding="utf-8")
                    orch.exec_("t", p["slot_id"], payload, token=p["token"], read_set_observer=obs)
                    b = orch.receipt(orch.terminate("t", p["slot_id"])["task_id"])
                    return next(r["body"] for r in b["receipts"] if r["type"] == "task.execution")

                eb_strace = _run("ptrace-strace")
                eb_fan = _run("fanotify-fid")
                self.assertEqual(eb_strace["read_set_count"], 2)
                self.assertEqual(eb_fan["read_set_count"], 2)
                self.assertEqual(eb_strace["read_set_sha256"], eb_fan["read_set_sha256"])
            finally:
                orch.registry.close()


if __name__ == "__main__":
    unittest.main()
