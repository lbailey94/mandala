"""SCITT-01 & CPR-Assurance/1.0 compact effect-assurance claim helper (Wave C).

Bridges `gate-lite` `task.execution` `body["effect_check"]` into:
  1. Compact zero-float `effect_assurance` claims compatible with
     `continuity-receipt` v0.5.6 `cpr-assurance-1.0.schema.json` and
     `verification-receipt-1.schema.json` (`additionalProperties: true`).
  2. `scitt.chain_head.v1` / SCITT-01 statement payloads binding `chain_head`,
     `run_id`, `effect_check_sha256`, `declared_effect_sha256`, `verdict`, and
     `circuit_action` for offline transparency anchoring and revocation checks.

Pure-stdlib + canonical JSON (`continuity_receipt.canon` if available, with
deterministic sorted-key fallback matching `karmic_effects`). Zero floats are
ever emitted so CPR canonicalization invariants hold across 0.5.0 and 0.5.6.
"""
from __future__ import annotations

import re
from typing import Any

from .karmic_effects import (
    VALID_OBSERVERS,
    canonical_effect_sha256,
)

ASSURANCE_CLAIM_SCHEMA = "mandala.effect_assurance.v1"
SCITT_EFFECT_STATEMENT_SCHEMA = "scitt.effect_assurance.v1"
VALID_VERDICTS: frozenset[str] = frozenset({"MATCH", "MISMATCH", "INSUFFICIENT_EVIDENCE"})
VALID_CIRCUIT_ACTIONS: frozenset[str] = frozenset({"ALLOW", "WARN", "CB_OPEN"})
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_FIXED_DECIMAL_RE = re.compile(r"^\d+\.\d{4}$")


def _normalize_fixed_decimal(val: Any, *, field_name: str) -> str:
    """Validate zero-float fixed-point decimal encoding (CPR canonical rule)."""
    if isinstance(val, bool) or isinstance(val, float):
        raise ValueError(f"{field_name} must be a fixed-point decimal string (no float): {val!r}")
    if isinstance(val, int):
        if val < 0:
            raise ValueError(f"{field_name} must be non-negative: {val!r}")
        return f"{val:.4f}"
    if isinstance(val, str) and _FIXED_DECIMAL_RE.match(val):
        return val
    raise ValueError(f"{field_name} has invalid fixed-point format: {val!r}")


def extract_execution_effect_check(bundle: dict[str, Any]) -> dict[str, Any] | None:
    """Return `body['effect_check']` from the first `task.execution` receipt, if present."""
    if not isinstance(bundle, dict):
        raise ValueError("bundle must be a dict")
    for receipt in bundle.get("receipts", ()):
        if isinstance(receipt, dict) and receipt.get("type") == "task.execution":
            body = receipt.get("body")
            if isinstance(body, dict) and "effect_check" in body:
                ec = body["effect_check"]
                if not isinstance(ec, dict):
                    raise ValueError("execution_body['effect_check'] must be a dict")
                return ec
    return None


def validate_effect_check(effect_check: dict[str, Any]) -> list[str]:
    """Fail-closed structural validation of `execution_body['effect_check']`."""
    errors: list[str] = []
    if not isinstance(effect_check, dict):
        return ["effect_check_not_object"]

    verdict = effect_check.get("verdict")
    if verdict not in VALID_VERDICTS:
        errors.append(f"invalid_verdict:{verdict!r}")

    action = effect_check.get("circuit_action")
    if action not in VALID_CIRCUIT_ACTIONS:
        errors.append(f"invalid_circuit_action:{action!r}")

    observer = effect_check.get("observer")
    if observer not in VALID_OBSERVERS:
        errors.append(f"invalid_observer:{observer!r}")

    decl_sha = effect_check.get("declared_effect_sha256")
    if not isinstance(decl_sha, str) or not _DIGEST_RE.match(decl_sha):
        errors.append(f"invalid_declared_effect_sha256:{decl_sha!r}")

    try:
        debt_str = _normalize_fixed_decimal(effect_check.get("debt"), field_name="debt")
    except ValueError as exc:
        errors.append(f"invalid_debt:{exc}")
        debt_str = "0.0000"

    violations = effect_check.get("violations", [])
    if not isinstance(violations, list):
        errors.append("violations_not_list")
        violations = []
    else:
        for i, v in enumerate(violations):
            if not isinstance(v, dict):
                errors.append(f"violation_{i}_not_object")
                continue
            try:
                _normalize_fixed_decimal(v.get("weight"), field_name=f"violations[{i}].weight")
            except ValueError as exc:
                errors.append(f"invalid_violation_weight:{exc}")
            if not isinstance(v.get("rule"), str) or not v.get("rule"):
                errors.append(f"violation_{i}_missing_rule")
            if not isinstance(v.get("breach_class"), str) or not v.get("breach_class"):
                errors.append(f"violation_{i}_missing_breach_class")

    if "observer_incomplete" in effect_check and not isinstance(effect_check["observer_incomplete"], bool):
        errors.append(f"invalid_observer_incomplete:{effect_check['observer_incomplete']!r}")

    # Cross-check verdict/action/debt consistency.
    if verdict == "MATCH":
        if action != "ALLOW":
            errors.append(f"match_must_allow:{action!r}")
        if debt_str != "0.0000":
            errors.append(f"match_nonzero_debt:{debt_str}")
        if violations:
            errors.append("match_with_violations")
    elif verdict == "MISMATCH":
        if not violations:
            errors.append("mismatch_without_violations")
        if action == "ALLOW":
            errors.append("mismatch_cannot_allow")
        if debt_str == "0.0000":
            errors.append("mismatch_zero_debt")
    elif verdict == "INSUFFICIENT_EVIDENCE":
        if action == "ALLOW":
            errors.append("insufficient_evidence_cannot_allow")

    return errors


def build_effect_assurance_claim(
    effect_check: dict[str, Any],
    *,
    strict: bool = False,
) -> dict[str, Any]:
    """Build a compact zero-float `effect_assurance` claim for CPR-Assurance/1.0 & SCITT-01."""
    errors = validate_effect_check(effect_check)
    if errors:
        raise ValueError(f"invalid effect_check: {'; '.join(errors)}")

    debt_str = _normalize_fixed_decimal(effect_check["debt"], field_name="debt")
    violations = effect_check.get("violations") or []
    violation_rules = sorted({str(v["rule"]) for v in violations})
    breach_classes = sorted({str(v["breach_class"]) for v in violations})
    incomplete_reasons = sorted({str(r) for r in (effect_check.get("incomplete_reasons") or ())})
    digest = canonical_effect_sha256(effect_check)

    assurance_status = "PASS"
    if effect_check["verdict"] == "MISMATCH" or effect_check["circuit_action"] == "CB_OPEN":
        assurance_status = "FAIL"
    elif effect_check["verdict"] == "INSUFFICIENT_EVIDENCE":
        assurance_status = "FAIL" if strict else "WARN"

    return {
        "schema": ASSURANCE_CLAIM_SCHEMA,
        "effect_check_sha256": digest,
        "declared_effect_sha256": effect_check["declared_effect_sha256"],
        "verdict": effect_check["verdict"],
        "circuit_action": effect_check["circuit_action"],
        "assurance_status": assurance_status,
        "debt": debt_str,
        "observer": effect_check["observer"],
        "enforcer_tier": str(effect_check.get("enforcer_tier") or "unknown"),
        "observer_incomplete": bool(effect_check.get("observer_incomplete", False)),
        "incomplete_reasons": incomplete_reasons,
        "violation_count": len(violations),
        "violation_rules": violation_rules,
        "breach_classes": breach_classes,
    }


def attach_effect_assurance_to_verification_summary(
    verification_receipt_summary: dict[str, Any],
    bundle: dict[str, Any],
    *,
    strict: bool = False,
) -> dict[str, Any]:
    """Return a copy of a CPR verification `summary` with `effect_assurance` attached."""
    out = dict(verification_receipt_summary)
    ec = extract_execution_effect_check(bundle)
    if ec is None:
        return out
    out["effect_assurance"] = build_effect_assurance_claim(ec, strict=strict)
    return out


def build_scitt_effect_statement(
    *,
    chain_head: str,
    run_id: str,
    effect_check: dict[str, Any],
    issued_at: str | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Build a compact SCITT-01 statement payload binding `chain_head` + `effect_assurance`."""
    if not isinstance(chain_head, str) or not _DIGEST_RE.match(chain_head):
        raise ValueError(f"invalid chain_head digest: {chain_head!r}")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id must be a non-empty string")
    claim = build_effect_assurance_claim(effect_check, strict=strict)
    stmt: dict[str, Any] = {
        "schema": SCITT_EFFECT_STATEMENT_SCHEMA,
        "run_id": run_id.strip(),
        "chain_head": chain_head,
        "effect_assurance": claim,
    }
    if issued_at is not None:
        stmt["issued_at"] = issued_at
    return stmt
