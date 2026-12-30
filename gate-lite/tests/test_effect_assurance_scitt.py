"""Unit tests for `gate_lite.effect_assurance` & CPR v0.5.6 / SCITT-01 compatibility."""
from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

from gate_lite.effect_assurance import (
    ASSURANCE_CLAIM_SCHEMA,
    SCITT_EFFECT_STATEMENT_SCHEMA,
    attach_effect_assurance_to_verification_summary,
    build_effect_assurance_claim,
    build_scitt_effect_statement,
    extract_execution_effect_check,
    validate_effect_check,
)

try:
    import jsonschema
except ImportError:  # pragma: no cover
    jsonschema = None

DECL_SHA = "sha256:" + "a" * 64
CHAIN_HEAD = "sha256:" + "b" * 64


def _resolve_cpr_schema_dir() -> Path:
    override = os.environ.get("CONTINUITY_RECEIPT_SCHEMA_DIR")
    if override:
        return Path(override).expanduser()
    sibling = Path(__file__).resolve().parents[3] / "continuity-receipt" / "schema"
    return sibling


CPR_SCHEMA_DIR = _resolve_cpr_schema_dir()


def _match_ec() -> dict:
    return {
        "verdict": "MATCH",
        "mismatch": False,
        "debt": "0.0000",
        "violations": [],
        "circuit_action": "ALLOW",
        "observer": "fanotify-fid",
        "enforcer_tier": "bwrap-landlock",
        "declared_effect_sha256": DECL_SHA,
        "observer_incomplete": False,
        "incomplete_reasons": [],
    }


def _mismatch_ec() -> dict:
    return {
        "verdict": "MISMATCH",
        "mismatch": True,
        "debt": "3.0000",
        "violations": [
            {
                "rule": "b1_undeclared_write",
                "breach_class": "B1",
                "expected": "()",
                "observed": ["dirty.txt"],
                "weight": "3.0000",
            }
        ],
        "circuit_action": "CB_OPEN",
        "observer": "fanotify-fid",
        "enforcer_tier": "bwrap-landlock",
        "declared_effect_sha256": DECL_SHA,
        "observer_incomplete": False,
        "incomplete_reasons": [],
    }


def _insufficient_ec() -> dict:
    return {
        "verdict": "INSUFFICIENT_EVIDENCE",
        "mismatch": False,
        "debt": "0.0000",
        "violations": [],
        "circuit_action": "WARN",
        "observer": "none",
        "enforcer_tier": "bwrap-landlock",
        "declared_effect_sha256": DECL_SHA,
        "observer_incomplete": True,
        "incomplete_reasons": ["fanotify_unavailable"],
    }


class TestEffectAssuranceScitt(unittest.TestCase):
    def test_build_claims_match_mismatch_insufficient(self) -> None:
        c_ok = build_effect_assurance_claim(_match_ec())
        self.assertEqual(c_ok["schema"], ASSURANCE_CLAIM_SCHEMA)
        self.assertEqual(c_ok["assurance_status"], "PASS")
        self.assertEqual(c_ok["debt"], "0.0000")
        self.assertTrue(c_ok["effect_check_sha256"].startswith("sha256:"))

        c_bad = build_effect_assurance_claim(_mismatch_ec())
        self.assertEqual(c_bad["assurance_status"], "FAIL")
        self.assertEqual(c_bad["violation_count"], 1)
        self.assertEqual(c_bad["violation_rules"], ["b1_undeclared_write"])
        self.assertEqual(c_bad["breach_classes"], ["B1"])

        c_warn = build_effect_assurance_claim(_insufficient_ec(), strict=False)
        self.assertEqual(c_warn["assurance_status"], "WARN")
        c_fail = build_effect_assurance_claim(_insufficient_ec(), strict=True)
        self.assertEqual(c_fail["assurance_status"], "FAIL")

    def test_fail_closed_rejects_floats_and_inconsistent_verdicts(self) -> None:
        float_ec = _match_ec()
        float_ec["debt"] = 0.0
        self.assertTrue(any("invalid_debt" in e for e in validate_effect_check(float_ec)))
        with self.assertRaises(ValueError):
            build_effect_assurance_claim(float_ec)

        bad_match = _match_ec()
        bad_match["circuit_action"] = "CB_OPEN"
        self.assertIn("match_must_allow:'CB_OPEN'", validate_effect_check(bad_match))

        bad_mismatch = _mismatch_ec()
        bad_mismatch["violations"] = []
        self.assertIn("mismatch_without_violations", validate_effect_check(bad_mismatch))

        zero_debt_mismatch = _mismatch_ec()
        zero_debt_mismatch["debt"] = "0.0000"
        self.assertIn("mismatch_zero_debt", validate_effect_check(zero_debt_mismatch))

        allow_insuff = _insufficient_ec()
        allow_insuff["circuit_action"] = "ALLOW"
        self.assertIn("insufficient_evidence_cannot_allow", validate_effect_check(allow_insuff))

        bad_bool = _match_ec()
        bad_bool["observer_incomplete"] = "false"
        self.assertTrue(any("invalid_observer_incomplete" in e for e in validate_effect_check(bad_bool)))

    def test_extract_attach_and_scitt_statement(self) -> None:
        bundle = {"receipts": [{"type": "task.execution", "body": {"effect_check": _match_ec()}}]}
        self.assertEqual(extract_execution_effect_check(bundle), _match_ec())

        summary = attach_effect_assurance_to_verification_summary({"receipts": 3}, bundle)
        self.assertEqual(summary["receipts"], 3)
        self.assertEqual(summary["effect_assurance"]["assurance_status"], "PASS")

        # Legacy bundle without effect_check is left untouched.
        legacy = {"receipts": [{"type": "task.execution", "body": {}}]}
        self.assertEqual(
            attach_effect_assurance_to_verification_summary({"receipts": 3}, legacy),
            {"receipts": 3},
        )

        stmt = build_scitt_effect_statement(
            chain_head=CHAIN_HEAD,
            run_id="run-wave-c-01",
            effect_check=_mismatch_ec(),
            issued_at="2026-12-30T15:00:00Z",
        )
        self.assertEqual(stmt["schema"], SCITT_EFFECT_STATEMENT_SCHEMA)
        self.assertEqual(stmt["chain_head"], CHAIN_HEAD)
        self.assertEqual(stmt["effect_assurance"]["assurance_status"], "FAIL")

    @unittest.skipUnless(
        jsonschema is not None and (CPR_SCHEMA_DIR / "cpr-assurance-1.0.schema.json").is_file(),
        "jsonschema or continuity-receipt v0.5.6 schemas unavailable",
    )
    def test_compatible_with_cpr_v056_assurance_and_verification_schemas(self) -> None:
        claim = build_effect_assurance_claim(_match_ec())
        cpr_assurance_schema = json.loads(
            (CPR_SCHEMA_DIR / "cpr-assurance-1.0.schema.json").read_text(encoding="utf-8")
        )
        sample_assurance_bundle = {
            "assurance_profile": "CPR-Assurance/1.0",
            "authority_binding": {
                "workload_actor": {
                    "key_id": "did:key:zWorkload",
                    "binary_digest": DECL_SHA,
                },
                "human_authority": {"key_id": "did:key:zHuman"},
                "signature_meaning": "reviewed",
            },
            "effect_assurance": claim,
        }
        self.assertEqual(
            list(jsonschema.Draft202012Validator(cpr_assurance_schema).iter_errors(sample_assurance_bundle)),
            [],
        )

        ver_schema = json.loads(
            (CPR_SCHEMA_DIR / "verification-receipt-1.schema.json").read_text(encoding="utf-8")
        )
        sample_ver = {
            "kind": "continuity-receipt-verification",
            "version": 1,
            "bundle_digest": CHAIN_HEAD,
            "verdict": "TRUSTED",
            "error_codes": [],
            "errors": [],
            "provisional_reasons": [],
            "insufficient_reasons": [],
            "summary": {"receipts": 3, "effect_assurance": claim},
            "verified_at": "2026-12-30T15:00:00Z",
            "verifier": {"implementation": "gate-lite-wave-c", "version": "0.1.0"},
            "issuer": "did:key:zVerifier",
            "sig": {"alg": "ed25519", "key": "did:key:zVerifier", "value": "AAAA"},
        }
        self.assertEqual(
            list(jsonschema.Draft202012Validator(ver_schema).iter_errors(sample_ver)),
            [],
        )


if __name__ == "__main__":
    unittest.main()
