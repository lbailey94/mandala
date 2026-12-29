"""Unit and adversarial tests for SCITT-style chain_head transparency log anchoring."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from gate_lite.orchestrator import Orchestrator
from tools.scitt_anchor import ScittLog, anchor_bundle_file, verify_scitt_receipt

HEAD_1 = "sha256:" + "11" * 32
HEAD_2 = "sha256:" + "22" * 32
HEAD_3 = "sha256:" + "33" * 32
HEAD_BAD = "sha256:" + "ff" * 32


class TestScittAnchor(unittest.TestCase):
    def test_valid_inclusion_across_multiple_tree_sizes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            log = ScittLog(tmp_path / "scitt")
            for i in range(5):
                head = f"sha256:{(i + 1) * 11:02x}" + f"{i:02x}" * 31
                rec = log.anchor(
                    chain_head=head,
                    spec_version="continuity-receipt/0.5",
                    run_id=f"run-{i}",
                    issued_at="2026-12-29T18:00:00Z",
                )
                sth = log.current_root()
                res = verify_scitt_receipt(
                    rec,
                    pinned_log_root=sth["payload"]["merkle_root"],
                    pinned_log_did=sth["log_did"],
                    expected_head=head,
                    min_tree_size=i + 1,
                )
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["status"], "VERIFIED")
                self.assertTrue(all(res["checks"].values()))

    def test_tampered_chain_head_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            log = ScittLog(tmp_path / "scitt")
            log.anchor(chain_head=HEAD_1, spec_version="continuity-receipt/0.5", run_id="r1")
            rec = log.anchor(chain_head=HEAD_2, spec_version="continuity-receipt/0.5", run_id="r2")
            sth = log.current_root()

            tampered = copy.deepcopy(rec)
            tampered["entry"]["chain_head"] = HEAD_BAD
            res = verify_scitt_receipt(
                tampered,
                pinned_log_root=sth["payload"]["merkle_root"],
                pinned_log_did=sth["log_did"],
                expected_head=HEAD_BAD,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "REJECTED")
            self.assertFalse(res["checks"]["inclusion_ok"])

    def test_rollback_to_older_head_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            log = ScittLog(tmp_path / "scitt")
            rec1 = log.anchor(chain_head=HEAD_1, spec_version="continuity-receipt/0.5", run_id="r1")
            log.anchor(chain_head=HEAD_2, spec_version="continuity-receipt/0.5", run_id="r2")
            rec3 = log.anchor(chain_head=HEAD_3, spec_version="continuity-receipt/0.5", run_id="r3")
            latest_sth = log.current_root()

            # Presenting older receipt rec1 when verifier expects HEAD_3 and min_tree_size=3
            res = verify_scitt_receipt(
                rec1,
                pinned_log_root=latest_sth["payload"]["merkle_root"],
                pinned_log_did=latest_sth["log_did"],
                expected_head=HEAD_3,
                min_tree_size=3,
            )
            self.assertFalse(res["ok"])
            self.assertFalse(res["checks"]["log_root_ok"])
            self.assertFalse(res["checks"]["min_tree_size_ok"])
            self.assertFalse(res["checks"]["expected_head_ok"])

            # Latest receipt verifies cleanly
            ok_res = verify_scitt_receipt(
                rec3,
                pinned_log_root=latest_sth["payload"]["merkle_root"],
                pinned_log_did=latest_sth["log_did"],
                expected_head=HEAD_3,
                min_tree_size=3,
            )
            self.assertTrue(ok_res["ok"])

    def test_wrong_log_root_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            log = ScittLog(tmp_path / "scitt")
            rec = log.anchor(chain_head=HEAD_1, spec_version="continuity-receipt/0.5", run_id="r1")
            wrong_root = "sha256:" + "00" * 32
            res = verify_scitt_receipt(
                rec,
                pinned_log_root=wrong_root,
                pinned_log_did=log.log_did,
                expected_head=HEAD_1,
            )
            self.assertFalse(res["ok"])
            self.assertFalse(res["checks"]["log_root_ok"])

    def test_bad_signature_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            log = ScittLog(tmp_path / "scitt")
            rec = log.anchor(chain_head=HEAD_1, spec_version="continuity-receipt/0.5", run_id="r1")
            sth = log.current_root()

            bad = copy.deepcopy(rec)
            sig = bad["signed_tree_head"]["sig"]
            flipped = ("A" if sig[0] != "A" else "B") + sig[1:]
            bad["signed_tree_head"]["sig"] = flipped
            res = verify_scitt_receipt(
                bad,
                pinned_log_root=sth["payload"]["merkle_root"],
                pinned_log_did=sth["log_did"],
                expected_head=HEAD_1,
            )
            self.assertFalse(res["ok"])
            self.assertFalse(res["checks"]["signature_ok"])

    def test_equivocation_same_run_id_different_head_refused(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            log = ScittLog(tmp_path / "scitt")
            log.anchor(chain_head=HEAD_1, spec_version="continuity-receipt/0.5", run_id="same-run")
            with self.assertRaisesRegex(ValueError, "equivocation refused"):
                log.anchor(chain_head=HEAD_2, spec_version="continuity-receipt/0.5", run_id="same-run")

    def test_wrong_pinned_log_did_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            log = ScittLog(tmp_path / "scitt")
            rec = log.anchor(chain_head=HEAD_1, spec_version="continuity-receipt/0.5", run_id="r1")
            other_log = ScittLog(tmp_path / "other")
            other_log.init()
            res = verify_scitt_receipt(
                rec,
                pinned_log_did=other_log.log_did,
                expected_head=HEAD_1,
            )
            self.assertFalse(res["ok"])
            self.assertFalse(res["checks"]["signature_ok"])

    def test_anchor_real_orchestrator_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            agent_did = "did:key:zTestScittAnchor"
            orch = Orchestrator(tmp_path / "state", gate_id="scitt-test")
            try:
                orch.add_tenant("t", [agent_did])
                p = orch.pass_("t", agent_did)
                orch.exec_("t", p["slot_id"], "echo ok", token=p["token"])
                term = orch.terminate("t", p["slot_id"])
                bundle = orch.receipt(term["task_id"])
                bundle_path = tmp_path / "bundle.json"
                bundle_path.write_text(json.dumps(bundle), encoding="utf-8")

                log_dir = tmp_path / "scitt"
                rec = anchor_bundle_file(bundle_path, log_dir)
                sth = ScittLog(log_dir).current_root()
                ver = verify_scitt_receipt(
                    rec,
                    pinned_log_root=sth["payload"]["merkle_root"],
                    pinned_log_did=sth["log_did"],
                    expected_head=bundle["chain_head"],
                )
                self.assertTrue(ver["ok"], ver)
            finally:
                orch.registry.close()


if __name__ == "__main__":
    unittest.main()
