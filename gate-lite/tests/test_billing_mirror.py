"""Unit tests for M9 per-tenant billing summary, VPS billing mirror CLI, and soak checkpoint accumulation."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

GATE_LITE_ROOT = Path(__file__).resolve().parents[1]
if str(GATE_LITE_ROOT) not in sys.path:
    sys.path.insert(0, str(GATE_LITE_ROOT))

from gate_lite.billing import (  # noqa: E402
    BILLING_SUMMARY_SCHEMA,
    reconstruct_billing_from_bundles,
    summarize_billing_statement,
)
from gate_lite.orchestrator import Orchestrator  # noqa: E402


def _load_tool(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, GATE_LITE_ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_signed_bundles(state_dir: Path, specs: list[tuple[str, str, str, int]]) -> list[dict]:
    orch = Orchestrator(state_dir, gate_id="billing-mirror-test")
    seen_tenants: set[str] = set()
    bundles: list[dict] = []
    for idx, (tenant, agent, rail, minor) in enumerate(specs):
        if tenant not in seen_tenants:
            orch.add_tenant(tenant, [agent])
            seen_tenants.add(tenant)
        p = orch.pass_(tenant, agent, spend_cap={"minor": 500, "currency": "USD"})
        orch.exec_(tenant, p["slot_id"], f"mirror-job-{idx}", token=p["token"])
        orch.settle(tenant, p["slot_id"], rail, f"{rail}-ref-{idx}", minor, "USD", gated_on_delivery=True)
        term = orch.terminate(tenant, p["slot_id"])
        bundles.append(orch.receipt(term["task_id"]))
    return bundles


class TestBillingMirrorAndCheckpoints(unittest.TestCase):
    def test_summarize_billing_statement_preserves_sha_and_breaks_down_tenants(self):
        with tempfile.TemporaryDirectory(prefix="mandala-bm-sum-") as tmp:
            bundles = _make_signed_bundles(
                Path(tmp) / "state",
                [
                    ("tenant-alpha", "did:key:zAlpha", "x402", 25),
                    ("tenant-alpha", "did:key:zAlpha", "invoice", 15),
                    ("tenant-beta", "did:key:zBeta", "invoice", 40),
                ],
            )
            stmt = reconstruct_billing_from_bundles(bundles, require_rust=False)
            self.assertTrue(stmt["verified"])
            summary = summarize_billing_statement(stmt, mirrored_at="2026-12-02T17:00:00Z")
            self.assertEqual(summary["schema"], BILLING_SUMMARY_SCHEMA)
            self.assertEqual(summary["mirrored_at"], "2026-12-02T17:00:00Z")
            self.assertNotIn("line_items", summary)
            self.assertEqual(summary["statement_sha256"], stmt["statement_sha256"])
            self.assertEqual(summary["grand_totals"], {"USD": 80})
            self.assertEqual(summary["tenant_totals"], {"tenant-alpha": {"USD": 40}, "tenant-beta": {"USD": 40}})
            self.assertEqual(summary["tenant_bundle_counts"], {"tenant-alpha": 2, "tenant-beta": 1})
            self.assertEqual(
                summary["tenant_rail_totals"],
                {
                    "tenant-alpha": {"invoice": {"USD": 15}, "x402": {"USD": 25}},
                    "tenant-beta": {"invoice": {"USD": 40}},
                },
            )

    def test_vps_billing_mirror_cli_writes_summary_dedups_history_and_rejects_tamper(self):
        mirror_mod = _load_tool("vps_billing_mirror_mod", "tools/vps_billing_mirror.py")
        with tempfile.TemporaryDirectory(prefix="mandala-bm-cli-") as tmp:
            root = Path(tmp)
            rdir = root / "receipts"
            rdir.mkdir()
            bundles = _make_signed_bundles(
                root / "state",
                [
                    ("tenant-alpha", "did:key:zAlpha", "x402", 30),
                    ("tenant-beta", "did:key:zBeta", "invoice", 20),
                ],
            )
            for idx, b in enumerate(bundles):
                (rdir / f"b{idx}.json").write_text(json.dumps(b, sort_keys=True), encoding="utf-8")

            out_full = root / "vps_billing_mirror.json"
            out_sum = root / "vps_billing_summary.json"
            out_hist = root / "vps_billing_mirror_history.jsonl"

            argv = [
                "--receipts-dir", str(rdir),
                "--out-json", str(out_full),
                "--summary-out-json", str(out_sum),
                "--history-jsonl", str(out_hist),
            ]
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc1 = mirror_mod.main(argv)
            self.assertEqual(rc1, 0)
            stdout_sum = json.loads(buf.getvalue())
            self.assertEqual(stdout_sum["tenant_totals"], {"tenant-alpha": {"USD": 30}, "tenant-beta": {"USD": 20}})
            self.assertNotIn("line_items", stdout_sum)

            full_doc = json.loads(out_full.read_text(encoding="utf-8"))
            sum_doc = json.loads(out_sum.read_text(encoding="utf-8"))
            self.assertEqual(len(full_doc["line_items"]), 2)
            self.assertNotIn("line_items", sum_doc)
            self.assertEqual(sum_doc["statement_sha256"], full_doc["statement_sha256"])
            self.assertEqual(len(out_hist.read_text(encoding="utf-8").splitlines()), 1)

            # Second identical run must deduplicate history entry
            with redirect_stdout(io.StringIO()):
                rc2 = mirror_mod.main(argv)
            self.assertEqual(rc2, 0)
            self.assertEqual(len(out_hist.read_text(encoding="utf-8").splitlines()), 1)

            # Adding a third bundle appends a second history entry
            extra = _make_signed_bundles(root / "state2", [("tenant-gamma", "did:key:zGamma", "x402", 50)])[0]
            (rdir / "b2.json").write_text(json.dumps(extra, sort_keys=True), encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                rc3 = mirror_mod.main(argv)
            self.assertEqual(rc3, 0)
            self.assertEqual(len(out_hist.read_text(encoding="utf-8").splitlines()), 2)
            sum3 = json.loads(out_sum.read_text(encoding="utf-8"))
            self.assertEqual(sum3["tenant_totals"]["tenant-gamma"], {"USD": 50})
            self.assertEqual(sum3["tenant_bundle_counts"]["tenant-gamma"], 1)

            # Tampering with a receipt bundle fails closed (exit 1)
            tampered = json.loads((rdir / "b0.json").read_text(encoding="utf-8"))
            for rec in tampered["receipts"]:
                if rec.get("type") == "settlement":
                    rec["body"]["amount"]["minor"] = 99999
            (rdir / "b0.json").write_text(json.dumps(tampered), encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                rc4 = mirror_mod.main(argv)
            self.assertEqual(rc4, 1)

    def test_soak_checkpoints_upgrade_legacy_and_accumulate_tenant_totals(self):
        vps_mod = _load_tool("soak_vps_mod", "tools/soak_gatelite_vps.py")
        m10_mod = _load_tool("soak_m10_mod", "tools/soak_firecracker_m10.py")

        with tempfile.TemporaryDirectory(prefix="mandala-ckpt-up-") as tmp:
            root = Path(tmp)
            # Legacy VPS checkpoint missing tenant_totals/rail_totals
            vps_ckpt = root / "vps_soak_72h.json"
            vps_ckpt.write_text(
                json.dumps({
                    "schema": "mandala.soak_gatelite_vps_rolling.v1",
                    "started_at": 1700000000.0,
                    "runs_executed": 1,
                    "total_completed_cycles": 10,
                    "total_failed_cycles": 0,
                    "total_dual_verified_bundles": 10,
                    "total_usd_minor": 200,
                    "all_zero_host_drift": True,
                    "all_billing_reconciled": True,
                    "recent_ticks": [],
                }),
                encoding="utf-8",
            )
            loaded_vps = vps_mod._load_or_init_ckpt(vps_ckpt, max_hours=72.0)
            self.assertEqual(loaded_vps["tenant_totals"], {})
            merged = vps_mod._merge_nested_totals(
                {"tenant-alpha": {"USD": 100}},
                {"tenant-alpha": {"USD": 30}, "tenant-beta": {"USD": 40}},
            )
            self.assertEqual(merged, {"tenant-alpha": {"USD": 130}, "tenant-beta": {"USD": 40}})

            # Legacy M10 checkpoint upgraded + accumulated via _record_checkpoint_tick
            m10_ckpt = root / "soak_m10_72h.json"
            m10_ckpt.write_text(
                json.dumps({
                    "schema": "mandala.soak_m10_rolling.v1",
                    "started_at": 1700000000.0,
                    "runs_executed": 1,
                    "runs_skipped": 0,
                    "total_completed_cycles": 10,
                    "total_failed_cycles": 0,
                    "total_dual_verified_bundles": 10,
                    "total_usd_minor": 200,
                    "all_zero_host_drift": True,
                    "all_billing_reconciled": True,
                    "recent_ticks": [],
                }),
                encoding="utf-8",
            )
            updated = m10_mod._record_checkpoint_tick(
                m10_ckpt,
                max_hours=72.0,
                tick={"ts": 1700000100.0, "status": "ok", "tenant_totals": {"tenant-alpha": {"USD": 60}}},
                executed_rep={
                    "completed_cycles": 6,
                    "failed_cycles": 0,
                    "m9_billing": {
                        "dual_verified_count": 6,
                        "reconciled": True,
                        "reconstructed_grand_totals": {"USD": 110},
                        "tenant_totals": {"tenant-alpha": {"USD": 60}, "tenant-beta": {"USD": 50}},
                        "rail_totals": {"x402": {"USD": 60}, "invoice": {"USD": 50}},
                    },
                    "host_drift": {"zero_host_drift": True},
                },
            )
            self.assertEqual(updated["tenant_totals"], {"tenant-alpha": {"USD": 60}, "tenant-beta": {"USD": 50}})
            self.assertEqual(updated["rail_totals"], {"x402": {"USD": 60}, "invoice": {"USD": 50}})
            self.assertEqual(updated["total_usd_minor"], 310)


if __name__ == "__main__":
    unittest.main()
