# SCITT-01 & `continuity-receipt` v0.5.6 Loop Closure Notes (Wave C)

> **Status:** Local prototype & compatibility check complete (`NO_PUSH=1`, `NO_SEND=1`, `RED_LANE=HOLD`).  
> **Repos inspected (read-only on `continuity-receipt`):**  
> - `MANDALA_OS` isolated branch `feat/karma-effects-wave-c` off `7b95528` (`.venv` ships `continuity-receipt==0.5.0`)  
> - `continuity-receipt` `main@9ca0302` (`pyproject.toml` version `0.5.6`)

## 1. Compatibility Finding (`continuity-receipt` v0.5.6)

- **`schema/cpr-assurance-1.0.schema.json`**: defines `"additionalProperties": true` at root, `authority_binding`, and `review_gates`. Adding an optional compact `effect_assurance` claim object validates cleanly with **zero breaking schema changes**.
- **`schema/verification-receipt-1.schema.json`**: defines `"additionalProperties": true` and a free-form `"summary"` object. Attaching `summary.effect_assurance` preserves existing `continuity-receipt-verification` v1 signatures and offline consistency checks (`error_codes`, `verdict`).
- **Zero-float canonical JSON invariant**: `effect_check["debt"]` and violation weights remain fixed-point decimal strings (`"0.0000"`, `"3.0000"`); `gate_lite.effect_assurance.validate_effect_check()` rejects Python `float`/`bool` values fail-closed.

## 2. Prototype Contract (`gate_lite/effect_assurance.py`)

`build_effect_assurance_claim(execution_body["effect_check"])` emits a compact `mandala.effect_assurance.v1` claim:
- `effect_check_sha256` (canonical SHA-256 of the full `effect_check` block)
- `declared_effect_sha256` (matches pass claim pin)
- `verdict` (`MATCH | MISMATCH | INSUFFICIENT_EVIDENCE`), `circuit_action` (`ALLOW | WARN | CB_OPEN`), `assurance_status` (`PASS | WARN | FAIL`)
- `debt` (4-dp fixed-point string), `observer`, `enforcer_tier`
- `observer_incomplete`, `incomplete_reasons`, `violation_count`, `violation_rules`, `breach_classes`

`attach_effect_assurance_to_verification_summary(summary, bundle, strict=...)` projects this claim onto `verification-receipt-1` `summary.effect_assurance` (no-op when `effect_check` is absent, preserving legacy receipts).

`build_scitt_effect_statement(chain_head=..., run_id=..., effect_check=...)` produces a `scitt.effect_assurance.v1` statement payload suitable for:
- `gate-lite/tools/scitt_anchor.py` (`scitt.chain_head.v1` offline Merkle log binding `chain_head` + `effect_check_sha256`)
- `continuity_receipt.scitt_cose` (`COSE_Sign1` `#6.18` + `vdp` header 396)
- `continuity_receipt.scitt_supersession` (`supersedes` / `revokes` / `amends` chains when an effect verdict is retroactively revoked).

## 3. Staged Spec Follow-Up (Held on `NO_PUSH=1` / `NO_SEND=1`)

1. Do **not** push or submit PRs to `continuity-receipt` while `NO_PUSH=1` / `NO_SEND=1` / `RED_LANE=HOLD`.
2. When the operator clears a `continuity-receipt` minor-spec wave: add optional `$defs/effect_assurance` as an informative extension property in `cpr-assurance-1.0.schema.json` and one golden test vector (`MATCH`, `MISMATCH`, `INSUFFICIENT_EVIDENCE` under `strict=True`).
3. Keep `MANDALA_OS/gate-lite/.venv` pinned version (`0.5.0`) separate from any `0.5.6` upgrade until explicit merge/pin approval.
