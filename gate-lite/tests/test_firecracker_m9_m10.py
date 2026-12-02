"""M9 (end-to-end receipt chain + billing reconstruction) & M10 (KVM churn soak + zero host drift) tests."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from continuity_receipt import keys
from gate_lite.billing import reconstruct_billing_from_bundles
from gate_lite.dual_verify import discover_rust_verifier
from gate_lite.orchestrator import FirecrackerSnapRunner, Orchestrator, StubRunner

DEFAULT_SNAP_DIR = Path(
    os.environ.get("MANDALA_FC_SNAPSHOT_DIR")
    or (Path.home() / ".local" / "share" / "mandala" / "fc-snapshots" / "minimal-v1")
)
FC_RUNNER = ROOT / "runners" / "firecracker-snap-v1" / "mandala-sandbox-firecracker"
REAL_TESTS = os.environ.get("GATE_LITE_REAL_RUNNER_TESTS") == "1"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


class TestM9BillingUnitInvariants(unittest.TestCase):
    def test_cumulative_spend_cap_blocks_split_settlements_and_tamper_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent_a, _ = keys.generate(keys.deterministic_seed("m9-unit-alpha"))
            agent_b, _ = keys.generate(keys.deterministic_seed("m9-unit-beta"))
            orch = Orchestrator(Path(tmp) / "state", gate_id="m9-unit", runner=StubRunner())
            orch.add_tenant("alpha", [agent_a])
            orch.add_tenant("beta", [agent_b])

            s1 = orch.pass_("alpha", agent_a, spend_cap={"minor": 100, "currency": "USD"})
            orch.exec_("alpha", s1["slot_id"], "echo ok-1", token=s1["token"])
            orch.settle("alpha", s1["slot_id"], "x402", "tx-1a", 60, "USD")
            # Cumulative split overrun (60 + 50 = 110 > 100) MUST fail closed
            with self.assertRaises(ValueError) as ctx:
                orch.settle("alpha", s1["slot_id"], "x402", "tx-1b-over", 50, "USD")
            self.assertIn("spend cap exceeded", str(ctx.exception))
            # Currency mismatch MUST fail closed
            with self.assertRaises(ValueError):
                orch.settle("alpha", s1["slot_id"], "x402", "tx-1c-ccy", 10, "EUR")
            # Remaining 40 fits exactly (60 + 40 = 100)
            orch.settle("alpha", s1["slot_id"], "x402", "tx-1d", 40, "USD")
            t1 = orch.terminate("alpha", s1["slot_id"])

            s2 = orch.pass_("beta", agent_b, spend_cap={"minor": 250, "currency": "USD"})
            orch.exec_("beta", s2["slot_id"], "echo ok-2", token=s2["token"])
            orch.settle("beta", s2["slot_id"], "invoice", "inv-2a", 175, "USD")
            t2 = orch.terminate("beta", s2["slot_id"])

            b1 = orch.receipt(t1["task_id"])
            b2 = orch.receipt(t2["task_id"])

            stmt = reconstruct_billing_from_bundles([b1, b2])
            self.assertTrue(stmt["verified"], stmt)
            self.assertEqual(stmt["grand_totals"], {"USD": 275})
            self.assertEqual(stmt["rail_totals"], {"x402": {"USD": 100}, "invoice": {"USD": 175}})
            self.assertEqual(stmt["tenant_totals"], {"alpha": {"USD": 100}, "beta": {"USD": 175}})
            self.assertEqual(stmt["total_settlements"], 3)
            self.assertEqual(stmt["total_executions"], 2)
            items_by_tenant = {item["tenant_id"]: item for item in stmt["line_items"]}
            self.assertEqual(set(items_by_tenant.keys()), {"alpha", "beta"})
            self.assertEqual(items_by_tenant["alpha"]["agent_did"], agent_a)
            self.assertEqual(items_by_tenant["alpha"]["spend_cap"], {"minor": 100, "currency": "USD"})
            self.assertEqual(items_by_tenant["beta"]["agent_did"], agent_b)
            self.assertEqual(items_by_tenant["beta"]["spend_cap"], {"minor": 250, "currency": "USD"})
            for item in stmt["line_items"]:
                self.assertTrue(item["delivery_bound"])
                self.assertTrue(item["within_spend_cap"])
                self.assertTrue(item["terminated"])

            # Tamper 1 cent in b1 settlement -> must fail closed!
            tampered = copy.deepcopy(b1)
            for rec in tampered["receipts"]:
                if rec["type"] == "settlement":
                    rec["body"]["amount"]["minor"] += 1
                    break
            bad_stmt = reconstruct_billing_from_bundles([tampered, b2])
            self.assertFalse(bad_stmt["verified"])
            self.assertTrue(len(bad_stmt["errors"]) >= 1)


@unittest.skipUnless(
    REAL_TESTS
    and shutil.which("firecracker") is not None
    and os.access("/dev/kvm", os.R_OK | os.W_OK)
    and all((DEFAULT_SNAP_DIR / n).is_file() for n in ("kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap", "toolchain.ext4")),
    "requires GATE_LITE_REAL_RUNNER_TESTS=1, firecracker, /dev/kvm RW, and built minimal-v1 snapshot + toolchain.ext4",
)
class TestLiveFirecrackerM9andM10(unittest.TestCase):
    def _make_runner(self) -> FirecrackerSnapRunner:
        fc_bin = Path(shutil.which("firecracker")).resolve()
        digests = {
            name: _sha256(DEFAULT_SNAP_DIR / name)
            for name in ("kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap")
        }
        runner = FirecrackerSnapRunner(
            str(FC_RUNNER),
            snapshot_dir=DEFAULT_SNAP_DIR,
            expected_image_digests=digests,
            expected_firecracker_sha256=_sha256(fc_bin),
            cpuset="0-1",
            smt_isolated=True,
        )
        self.assertEqual(runner.profile_status, "locally_qualified")
        return runner

    def test_m9_live_kvm_receipt_chain_and_billing_reconstruction(self):
        runner = self._make_runner()
        rust_bin = discover_rust_verifier()

        with tempfile.TemporaryDirectory() as tmp:
            orch = Orchestrator(Path(tmp) / "state", gate_id="m9-live-kvm", runner=runner)
            agent_a, _ = keys.generate(keys.deterministic_seed("m9-live-alpha"))
            agent_b, _ = keys.generate(keys.deterministic_seed("m9-live-beta"))
            orch.add_tenant("tenant-alpha", [agent_a])
            orch.add_tenant("tenant-beta", [agent_b])

            # Tenant Alpha: python3 -m unittest inside KVM + x402 split settlements (35 + 40 = 75 <= 100)
            s_a = orch.pass_("tenant-alpha", agent_a, policy={"mode": "default"}, spend_cap={"minor": 100, "currency": "USD"})
            ws_a = orch.workspaces_dir / s_a["slot_id"]
            (ws_a / "test_billing.py").write_text(
                "import unittest\nclass B(unittest.TestCase):\n    def test_ok(self): self.assertEqual(6 * 7, 42)\n",
                encoding="utf-8",
            )
            r_a = orch.exec_(
                "tenant-alpha",
                s_a["slot_id"],
                json.dumps({"program": "/usr/bin/python3", "args": ["-m", "unittest", "discover", "-s", "."], "rw": False}),
                token=s_a["token"],
            )
            self.assertEqual(r_a["exit"], 0)
            orch.settle("tenant-alpha", s_a["slot_id"], "x402", "0xabc1", 35, "USD", gated_on_delivery=True)
            orch.settle("tenant-alpha", s_a["slot_id"], "x402", "0xabc2", 40, "USD", gated_on_delivery=True)
            with self.assertRaises(ValueError):
                orch.settle("tenant-alpha", s_a["slot_id"], "x402", "0xover", 30, "USD", gated_on_delivery=True)
            term_a = orch.terminate("tenant-alpha", s_a["slot_id"])

            # Tenant Beta: RW virtio-blk KVM workspace + invoice rail (225 <= 300)
            s_b = orch.pass_("tenant-beta", agent_b, policy={"mode": "default"}, spend_cap={"minor": 300, "currency": "USD"})
            ws_b = orch.workspaces_dir / s_b["slot_id"]
            (ws_b / "data.bin").write_bytes(b"B" * 8192)
            r_b = orch.exec_(
                "tenant-beta",
                s_b["slot_id"],
                json.dumps({"program": "/bin/cp", "args": ["data.bin", "out.bin"], "rw": True}),
                token=s_b["token"],
            )
            self.assertEqual(r_b["exit"], 0)
            self.assertEqual((ws_b / "out.bin").read_bytes(), b"B" * 8192)
            orch.settle("tenant-beta", s_b["slot_id"], "invoice", "inv-2026-001", 225, "USD", gated_on_delivery=True)
            term_b = orch.terminate("tenant-beta", s_b["slot_id"])

            bundle_a = orch.receipt(term_a["task_id"])
            bundle_b = orch.receipt(term_b["task_id"])
            stmt = reconstruct_billing_from_bundles(
                [bundle_a, bundle_b],
                rust_verifier_bin=rust_bin,
                require_rust=(rust_bin is not None),
            )
            self.assertTrue(stmt["verified"], stmt)
            self.assertEqual(stmt["grand_totals"], {"USD": 300})
            self.assertEqual(stmt["rail_totals"], {"x402": {"USD": 75}, "invoice": {"USD": 225}})
            self.assertEqual(stmt["tenant_totals"], {"tenant-alpha": {"USD": 75}, "tenant-beta": {"USD": 225}})
            if rust_bin is not None:
                self.assertEqual(stmt["dual_verified_count"], 2)
            for item in stmt["line_items"]:
                self.assertIn(item["tenant_id"], {"tenant-alpha", "tenant-beta"})
                self.assertIsNotNone(item["spend_cap"])
                self.assertEqual(item["sandbox_class"], "microvm-fc")
                self.assertTrue(item["toolchain_ro_sha256"])
                self.assertTrue(item["delivery_bound"])
                self.assertTrue(item["within_spend_cap"])

    def test_m10_live_kvm_churn_soak_zero_host_drift(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import soak_firecracker_m10 as soak_mod  # noqa: PLC0415

        rep = soak_mod.run_soak(
            snap_dir=DEFAULT_SNAP_DIR,
            iterations=12,
            duration_sec=None,
            concurrency=4,
            verify_sample_every=1,
        )
        self.assertTrue(rep["ok"], json.dumps(rep, indent=2))
        self.assertEqual(rep["completed_cycles"], 12)
        self.assertEqual(rep["failed_cycles"], 0)
        self.assertTrue(rep["m9_billing"]["reconciled"], rep["m9_billing"])
        self.assertTrue(rep["host_drift"]["zero_host_drift"], rep["host_drift"])


if __name__ == "__main__":
    unittest.main()
