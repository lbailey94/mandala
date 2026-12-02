"""Unit tests for M10 + VPS soak status aggregation and `mandala-ctl soak-status`."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gate_lite import ctl
from gate_lite.soak_status import collect_soak_status, format_soak_status_markdown


def _write_json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


class TestSoakStatus(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _make_local_ckpt(self, **overrides) -> Path:
        data = {
            "schema": "mandala.soak_m10_rolling.v1",
            "started_at": 1796200000.0,
            "updated_at": 1796207200.0,
            "target_hours": 72.0,
            "elapsed_hours": 2.0,
            "runs_executed": 3,
            "runs_skipped": 2,
            "total_completed_cycles": 30,
            "total_failed_cycles": 0,
            "total_dual_verified_bundles": 30,
            "total_usd_minor": 600,
            "all_zero_host_drift": True,
            "all_billing_reconciled": True,
            "recent_ticks": [
                {
                    "ts": 1796203600.0,
                    "status": "ok",
                    "completed_cycles": 10,
                    "failed_cycles": 0,
                    "p50_ms": 141.5,
                    "zero_host_drift": True,
                    "statement_sha256": "sha256:" + "a" * 64,
                },
                {
                    "ts": 1796207200.0,
                    "status": "skipped",
                    "reason": "lakshmi_regime_conserve",
                    "harmony_score": 0.65,
                },
            ],
        }
        data.update(overrides)
        return _write_json(self.root / "soak_m10_72h.json", data)

    def _make_vps_ckpt(self, **overrides) -> Path:
        data = {
            "schema": "mandala.soak_gatelite_vps_rolling.v1",
            "host": "vps-test-node",
            "kernel": "6.12.0-amd64",
            "started_at": 1796200000.0,
            "updated_at": 1796210800.0,
            "target_hours": 72.0,
            "elapsed_hours": 3.0,
            "runs_executed": 6,
            "total_completed_cycles": 60,
            "total_failed_cycles": 0,
            "total_dual_verified_bundles": 60,
            "total_usd_minor": 1200,
            "all_zero_host_drift": True,
            "all_billing_reconciled": True,
            "recent_ticks": [
                {
                    "ts": 1796210800.0,
                    "ok": True,
                    "cycles": 10,
                    "p50_ms": 345.25,
                    "zero_host_drift": True,
                    "statement_sha256": "sha256:" + "b" * 64,
                }
            ],
        }
        data.update(overrides)
        return _write_json(self.root / "vps_soak_72h.json", data)

    def _make_billing(self, name: str, *, tenant_alpha: int, tenant_beta: int, verified: bool = True) -> Path:
        total = tenant_alpha + tenant_beta
        data = {
            "schema": "mandala.billing_statement.v1",
            "verified": verified,
            "bundle_count": 10,
            "dual_verified_count": 10,
            "grand_totals": {"USD": total},
            "rail_totals": {
                "x402": {"USD": tenant_alpha},
                "invoice": {"USD": tenant_beta},
            },
            "tenant_totals": {
                "tenant-alpha": {"USD": tenant_alpha},
                "tenant-beta": {"USD": tenant_beta},
            },
            "line_items": [{"task_id": "urn:uuid:1"}],
            "statement_sha256": "sha256:" + "c" * 64,
        }
        return _write_json(self.root / name, data)

    def test_local_only_healthy_and_latest_non_skipped_tick(self):
        ckpt = self._make_local_ckpt()
        rep = collect_soak_status(local_checkpoint=ckpt, now=1796207250.0)
        self.assertEqual(rep["schema"], "mandala.soak_status.v1")
        self.assertTrue(rep["healthy"])
        local = rep["sources"]["local"]
        self.assertTrue(local["present"])
        self.assertEqual(local["elapsed_hours"], 2.0)
        self.assertEqual(local["target_hours"], 72.0)
        self.assertAlmostEqual(local["progress_pct"], 2.78, places=2)
        self.assertEqual(local["runs_executed"], 3)
        self.assertEqual(local["runs_skipped"], 2)
        self.assertEqual(local["total_completed_cycles"], 30)
        self.assertEqual(local["total_dual_verified_bundles"], 30)
        self.assertEqual(local["total_usd_minor"], 600)
        self.assertEqual(local["latest_p50_ms"], 141.5)
        self.assertEqual(local["latest_statement_sha256"], "sha256:" + "a" * 64)
        self.assertEqual(local["age_s"], 50.0)
        self.assertEqual(local["grand_totals"], {"USD": 600})
        self.assertEqual(rep["combined"]["grand_totals"], {"USD": 600})

    def test_local_plus_vps_rollup_and_tenant_totals(self):
        l_ckpt = self._make_local_ckpt()
        l_bill = self._make_billing("local_billing.json", tenant_alpha=350, tenant_beta=250)
        v_ckpt = self._make_vps_ckpt()
        v_bill = self._make_billing("vps_billing_mirror.json", tenant_alpha=700, tenant_beta=500)

        rep = collect_soak_status(
            local_checkpoint=l_ckpt,
            local_billing_json=l_bill,
            vps_checkpoint=v_ckpt,
            vps_billing_json=v_bill,
            now=1796210900.0,
        )
        self.assertTrue(rep["healthy"])
        comb = rep["combined"]
        self.assertEqual(comb["total_completed_cycles"], 90)
        self.assertEqual(comb["total_failed_cycles"], 0)
        self.assertEqual(comb["total_dual_verified_bundles"], 90)
        self.assertTrue(comb["all_zero_host_drift"])
        self.assertTrue(comb["all_billing_reconciled"])
        self.assertEqual(comb["grand_totals"], {"USD": 1800})
        self.assertEqual(comb["rail_totals"], {"invoice": {"USD": 750}, "x402": {"USD": 1050}})
        self.assertEqual(comb["tenant_totals"], {"tenant-alpha": {"USD": 1050}, "tenant-beta": {"USD": 750}})

    def test_unhealthy_on_drift_failure_or_unverified_billing(self):
        # 1. Host drift detected
        drift_ckpt = self._make_local_ckpt(all_zero_host_drift=False)
        rep_drift = collect_soak_status(local_checkpoint=drift_ckpt, now=1796207200.0)
        self.assertFalse(rep_drift["healthy"])
        self.assertFalse(rep_drift["combined"]["all_zero_host_drift"])

        # 2. Failed cycle detected
        fail_ckpt = self._make_local_ckpt(total_failed_cycles=2)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ctl.main(["soak-status", "--local-checkpoint", str(fail_ckpt)])
        self.assertEqual(rc, 1)
        parsed = json.loads(buf.getvalue())
        self.assertFalse(parsed["healthy"])
        self.assertEqual(parsed["combined"]["total_failed_cycles"], 2)

        # 3. Unverified billing JSON
        ok_ckpt = self._make_local_ckpt()
        bad_bill = self._make_billing("bad_billing.json", tenant_alpha=100, tenant_beta=100, verified=False)
        with contextlib.redirect_stdout(io.StringIO()):
            rc_bill = ctl.main([
                "soak-status",
                "--local-checkpoint",
                str(ok_ckpt),
                "--local-billing-json",
                str(bad_bill),
            ])
        self.assertEqual(rc_bill, 1)

    def test_missing_checkpoint_and_ssh_failure_return_exit_1(self):
        missing = self.root / "does_not_exist.json"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ctl.main(["soak-status", "--local-checkpoint", str(missing)])
        self.assertEqual(rc, 1)
        rep = json.loads(buf.getvalue())
        self.assertFalse(rep["healthy"])
        self.assertFalse(rep["sources"]["local"]["present"])

        # SSH failure mocked without touching network
        ok_ckpt = self._make_local_ckpt()
        with patch("gate_lite.soak_status.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=["ssh"], returncode=255, stdout="", stderr="Connection timed out"
            )
            rep_ssh = collect_soak_status(
                local_checkpoint=ok_ckpt,
                vps_ssh="example-host",
                ssh_timeout=3,
                now=1796207250.0,
            )
        self.assertFalse(rep_ssh["healthy"])
        self.assertTrue(rep_ssh["sources"]["local"]["healthy"])
        self.assertFalse(rep_ssh["sources"]["vps"]["present"])
        self.assertIn("Connection timed out", rep_ssh["sources"]["vps"]["error"])
        called_cmd = mock_run.call_args[0][0]
        self.assertEqual(called_cmd[:5], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3"])

    def test_vps_ssh_success_strips_line_items_and_allows_missing_billing(self):
        ssh_payload = {
            "state_dir": "/home/wm/.local/state/mandala",
            "checkpoint": json.loads(self._make_vps_ckpt().read_text(encoding="utf-8")),
            "checkpoint_error": None,
            "billing": None,
            "billing_source": None,
            "billing_error": None,
        }
        with patch("gate_lite.soak_status.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=["ssh"], returncode=0, stdout=json.dumps(ssh_payload), stderr=""
            )
            rep = collect_soak_status(include_local=False, vps_ssh="example-host", now=1796210850.0)
        self.assertTrue(rep["healthy"])
        self.assertEqual(rep["sources"]["vps"]["total_completed_cycles"], 60)
        self.assertEqual(rep["combined"]["grand_totals"], {"USD": 1200})

    def test_ctl_soak_status_json_and_markdown(self):
        l_ckpt = self._make_local_ckpt()
        v_ckpt = self._make_vps_ckpt()
        v_bill = self._make_billing("vps_summary.json", tenant_alpha=600, tenant_beta=600)

        json_buf = io.StringIO()
        with contextlib.redirect_stdout(json_buf):
            rc = ctl.main([
                "soak-status",
                "--local-checkpoint",
                str(l_ckpt),
                "--vps-checkpoint",
                str(v_ckpt),
                "--vps-billing-json",
                str(v_bill),
            ])
        self.assertEqual(rc, 0)
        rep = json.loads(json_buf.getvalue())
        self.assertEqual(rep["schema"], "mandala.soak_status.v1")
        self.assertTrue(rep["healthy"])

        md_buf = io.StringIO()
        with contextlib.redirect_stdout(md_buf):
            rc_md = ctl.main([
                "soak-status",
                "--local-checkpoint",
                str(l_ckpt),
                "--vps-checkpoint",
                str(v_ckpt),
                "--vps-billing-json",
                str(v_bill),
                "--markdown",
            ])
        self.assertEqual(rc_md, 0)
        md = md_buf.getvalue()
        self.assertEqual(md.strip(), format_soak_status_markdown(rep).strip())
        self.assertIn("| `local` |", md)
        self.assertIn("| `vps` |", md)
        self.assertIn("| **combined** |", md)
        self.assertIn("Tenant totals:", md)


if __name__ == "__main__":
    unittest.main(verbosity=2)
