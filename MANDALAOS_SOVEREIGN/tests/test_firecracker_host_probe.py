"""Tests for MANDALAOS_SOVEREIGN/scripts/verify-firecracker-host.sh."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "verify-firecracker-host.sh"


class TestFirecrackerHostProbe(unittest.TestCase):
    def test_json_probe_reports_schema_and_honest_missing_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                ["bash", str(SCRIPT), "--json", f"--snapshot-dir={tmp}"],
                capture_output=True,
                text=True,
                check=True,
            )
            data = json.loads(proc.stdout)
            self.assertEqual(data["schema"], "mandala.gate_hard.host_probe.v1")
            self.assertFalse(data["snapshot"]["ready"])
            self.assertEqual(
                set(data["snapshot"]["missing_artifacts"]),
                {"kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap"},
            )
            self.assertIn("snapshot_artifacts_missing", data["blockers"])
            self.assertFalse(data["gate_hard_ready"])

    def test_json_probe_hashes_complete_snapshot_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp)
            for name in ("kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap"):
                (snap / name).write_bytes(b"artifact-" + name.encode())
            fake_fc = snap / "firecracker"
            fake_fc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_fc.chmod(0o755)
            env = dict(os.environ, MANDALA_FC_BIN=str(fake_fc))
            proc = subprocess.run(
                ["bash", str(SCRIPT), "--json", f"--snapshot-dir={snap}"],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            data = json.loads(proc.stdout)
            self.assertTrue(data["snapshot"]["ready"])
            self.assertEqual(data["snapshot"]["missing_artifacts"], [])
            for name in ("kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap"):
                self.assertTrue(str(data["snapshot"]["digests"][name]).startswith("sha256:"))
            self.assertTrue(str(data["binaries"]["firecracker_sha256"]).startswith("sha256:"))


if __name__ == "__main__":
    unittest.main()
