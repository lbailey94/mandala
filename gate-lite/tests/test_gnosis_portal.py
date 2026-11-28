"""Tests for gate-lite read-only Gnosis Portal telemetry (`gnosis.gate_lite.v1`)."""
import json
import tempfile
import unittest
from pathlib import Path

from gate_lite.orchestrator import Orchestrator, PolicyError, StubRunner


class TestGnosisPortalTelemetry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.mirror = self.root / "mirror" / "gate_lite_telemetry.json"
        self.orch = Orchestrator(self.state, runner=StubRunner(), gnosis_path=self.mirror)
        self.agent = "did:key:zGnosisAgent"
        self.orch.add_tenant("tenant", [self.agent])

    def test_emits_zero_pii_snapshot_across_pass_deny_exec_and_terminate(self):
        vfs = [
            {
                "cap": "docs",
                "virt": "/vfs/docs",
                "host_handle": "vault://top-secret-bucket/docs",
                "mode": "ro",
            }
        ]
        issued = self.orch.pass_(
            "tenant",
            self.agent,
            vfs=vfs,
            policy={"mode": "strict"},
        )
        self.assertTrue((self.state / "gnosis_gate.json").is_file())
        self.assertTrue(self.mirror.is_file())

        snap1 = json.loads(self.mirror.read_text(encoding="utf-8"))
        self.assertEqual(snap1["schema"], "gnosis.gate_lite.v1")
        self.assertEqual(snap1["counters"]["passes_issued"], 1)
        self.assertEqual(snap1["slots"]["placed"], 1)
        self.assertNotIn("top-secret-bucket", json.dumps(snap1))

        # Trigger both pre_command and covert_egress_host denials without burning token
        with self.assertRaises(PolicyError):
            self.orch.exec_("tenant", issued["slot_id"], "cat .env", token=issued["token"])
        with self.assertRaises(PolicyError):
            self.orch.exec_(
                "tenant",
                issued["slot_id"],
                "echo https://web.archive.org/save/secret",
                token=issued["token"],
            )

        snap2 = json.loads(self.mirror.read_text(encoding="utf-8"))
        self.assertEqual(snap2["counters"]["exec_denied_pre_command"], 1)
        self.assertEqual(snap2["counters"]["exec_denied_covert_egress"], 1)
        self.assertEqual(
            [d["rule"] for d in snap2["recent_denials"]],
            ["credential_access", "covert_egress_host"],
        )

        # Allowed execution with trace_guard
        trace_file = self.root / "good_trace.json"
        trace_file.write_text(
            json.dumps({"steps": [{"type": "exec", "ok": True, "tokens": 10}]}),
            encoding="utf-8",
        )
        res = self.orch.exec_(
            "tenant",
            issued["slot_id"],
            "echo gnosis-ok",
            token=issued["token"],
            trace_path=str(trace_file),
        )
        self.assertEqual(res["exit"], 0)
        self.orch.terminate("tenant", issued["slot_id"])

        snap3 = json.loads(self.mirror.read_text(encoding="utf-8"))
        self.assertEqual(snap3["counters"]["exec_allowed"], 1)
        self.assertEqual(snap3["counters"]["trace_guard_pass"], 1)
        self.assertEqual(snap3["slots"]["terminated"], 1)
        self.assertEqual(snap3["last_execution"]["exit_code"], 0)
        self.assertTrue(snap3["last_execution"]["trace_guard_ok"])
        self.assertTrue(snap3["last_execution"]["pre_command_allowed"])
        self.assertEqual(snap3["last_execution"]["receipt_id"], res["receipt_ids"][1])
        self.assertNotIn("top-secret-bucket", json.dumps(snap3))

    def test_unwritable_mirror_is_fail_soft_and_does_not_block_exec(self):
        # Point mirror to a path whose parent is a regular file so atomic write fails
        blocker = self.root / "not_a_dir"
        blocker.write_text("file", encoding="utf-8")
        orch = Orchestrator(
            self.root / "state2",
            runner=StubRunner(),
            gnosis_path=blocker / "nested" / "mirror.json",
        )
        orch.add_tenant("tenant", [self.agent])
        issued = orch.pass_("tenant", self.agent)
        res = orch.exec_("tenant", issued["slot_id"], "echo ok", token=issued["token"])
        self.assertEqual(res["exit"], 0)
        self.assertTrue((self.root / "state2" / "gnosis_gate.json").is_file())


if __name__ == "__main__":
    unittest.main()
