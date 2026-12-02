"""M9 End-to-End Receipt-Chain Verification and Billing Reconstruction (`mandala.billing_statement.v1`).

Reconstructs per-tenant, per-rail, and per-task billing exclusively from signed,
dual-verified (Python + Rust CPR 0.5.3) receipt bundles — never trusting mutable
in-memory counters or unverified logs.
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from .dual_verify import discover_rust_verifier, verify_bundle_dual

BILLING_SCHEMA = "mandala.billing_statement.v1"
BILLING_SUMMARY_SCHEMA = "mandala.billing_summary.v1"


def _canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def reconstruct_billing_from_bundles(
    bundles: list[dict[str, Any]],
    *,
    rust_verifier_bin: str | None = None,
    require_rust: bool = False,
) -> dict[str, Any]:
    """Verify every receipt bundle end-to-end and reconstruct deterministic billing totals.

    Fail-closed invariants checked per bundle:
      1. Full cryptographic receipt-chain verification (`verify_bundle_dual`).
      2. Every `settlement` with `gated_on_delivery=True` is preceded by a `delivery.attestation`
         whose `response_hash` matches the preceding `task.execution` `result_hash` (when executed).
      3. Cumulative settled minor units per task do not exceed the `session.pass.created` /
         `authority.grant` / `task.intent` `spend_cap` and match the cap currency.
    """
    rust_bin = rust_verifier_bin if rust_verifier_bin is not None else discover_rust_verifier()
    effective_require_rust = require_rust or (rust_bin is not None)

    line_items: list[dict[str, Any]] = []
    errors: list[str] = []
    tenant_totals: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    rail_totals: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    grand_totals: dict[str, int] = defaultdict(int)
    total_executions = 0
    total_settlements = 0
    dual_verified_count = 0

    for idx, bundle in enumerate(bundles):
        task_id = str(bundle.get("task_id") or f"unknown-{idx}")
        dual = verify_bundle_dual(
            bundle,
            rust_verifier_bin=rust_bin,
            require_rust=effective_require_rust,
        )
        if not dual.get("trusted"):
            errors.append(f"{task_id}: receipt chain failed verification ({dual.get('reason') or dual})")
            line_items.append(
                {
                    "task_id": task_id,
                    "trusted": False,
                    "dual_verified": bool(dual.get("dual_verified")),
                    "error": str(dual.get("reason") or "verification_failed"),
                }
            )
            continue

        if dual.get("dual_verified"):
            dual_verified_count += 1

        receipts = bundle.get("receipts") or []
        tenant_id = "unknown"
        agent_did = None
        sandbox_class = None
        toolchain_ro_sha256 = None
        spend_cap: dict[str, Any] | None = None
        last_exec_result_hash: str | None = None
        last_delivery_hash: str | None = None
        exec_count = 0
        task_settled_by_ccy: dict[str, int] = defaultdict(int)
        task_settlements: list[dict[str, Any]] = []
        delivery_bound = True
        within_spend_cap = True
        terminated = False

        for rec in receipts:
            rtype = rec.get("type")
            body = rec.get("body") or {}
            if rtype == "task.intent":
                if isinstance(body.get("budget"), dict):
                    b_minor = int(body["budget"].get("minor") or 0)
                    if b_minor > 0 and spend_cap is None:
                        spend_cap = {"minor": b_minor, "currency": str(body["budget"].get("currency") or "USD")}
                actor = rec.get("actor") or {}
                if actor.get("id"):
                    agent_did = str(actor["id"])
                if body.get("tenant_id"):
                    tenant_id = str(body["tenant_id"])
            elif rtype == "session.pass.created":
                if isinstance(body.get("spend_cap"), dict):
                    spend_cap = {
                        "minor": int(body["spend_cap"].get("minor") or 0),
                        "currency": str(body["spend_cap"].get("currency") or "USD"),
                    }
                if body.get("tenant_id"):
                    tenant_id = str(body["tenant_id"])
                if body.get("agent_id"):
                    agent_did = str(body["agent_id"])
            elif rtype == "authority.grant":
                if isinstance(body.get("spend_cap"), dict):
                    spend_cap = {
                        "minor": int(body["spend_cap"].get("minor") or 0),
                        "currency": str(body["spend_cap"].get("currency") or "USD"),
                    }
                if body.get("tenant_id"):
                    tenant_id = str(body["tenant_id"])
                if body.get("grantee"):
                    agent_did = str(body["grantee"])
            elif rtype == "task.execution":
                exec_count += 1
                total_executions += 1
                if body.get("sandbox_class"):
                    sandbox_class = str(body["sandbox_class"])
                vm_img = body.get("vm_image") or {}
                if isinstance(vm_img, dict) and vm_img.get("toolchain_ro_sha256"):
                    toolchain_ro_sha256 = str(vm_img["toolchain_ro_sha256"])
                for call in reversed(body.get("tool_calls") or []):
                    if call.get("name") == "mandala.exec" and call.get("result_hash"):
                        last_exec_result_hash = str(call["result_hash"])
                        break
            elif rtype == "delivery.attestation":
                last_delivery_hash = str(body.get("response_hash") or "")
                if last_exec_result_hash is not None and last_delivery_hash != last_exec_result_hash:
                    delivery_bound = False
                    errors.append(
                        f"{task_id}: delivery.attestation response_hash mismatch "
                        f"({last_delivery_hash} != {last_exec_result_hash})"
                    )
            elif rtype == "settlement":
                amt = body.get("amount") or {}
                minor = int(amt.get("minor") or 0)
                ccy = str(amt.get("currency") or "USD")
                rail = str(body.get("rail") or "unknown")
                rail_ref = str(body.get("rail_ref") or "")
                gated = bool(body.get("gated_on_delivery", False))
                if gated and last_delivery_hash is None:
                    delivery_bound = False
                    errors.append(f"{task_id}: gated settlement {rail_ref!r} missing delivery.attestation")
                task_settled_by_ccy[ccy] += minor
                tenant_totals[tenant_id][ccy] += minor
                rail_totals[rail][ccy] += minor
                grand_totals[ccy] += minor
                total_settlements += 1
                task_settlements.append(
                    {
                        "rail": rail,
                        "rail_ref": rail_ref,
                        "minor": minor,
                        "currency": ccy,
                        "gated_on_delivery": gated,
                        "settled_at": body.get("settled_at"),
                    }
                )
            elif rtype == "task.termination":
                terminated = True

        if spend_cap is not None:
            cap_ccy = spend_cap["currency"]
            cap_minor = spend_cap["minor"]
            for ccy, amt_minor in task_settled_by_ccy.items():
                if ccy != cap_ccy or amt_minor > cap_minor:
                    within_spend_cap = False
                    errors.append(
                        f"{task_id}: settled {amt_minor} {ccy} exceeds spend_cap {cap_minor} {cap_ccy}"
                    )

        line_items.append(
            {
                "task_id": task_id,
                "tenant_id": tenant_id,
                "agent_did": agent_did,
                "sandbox_class": sandbox_class,
                "toolchain_ro_sha256": toolchain_ro_sha256,
                "trusted": True,
                "dual_verified": bool(dual.get("dual_verified")),
                "terminated": terminated,
                "execution_count": exec_count,
                "delivery_bound": delivery_bound,
                "within_spend_cap": within_spend_cap,
                "spend_cap": spend_cap,
                "settled_by_currency": dict(task_settled_by_ccy),
                "settlements": task_settlements,
            }
        )

    statement_core = {
        "schema": BILLING_SCHEMA,
        "verified": len(errors) == 0,
        "bundle_count": len(bundles),
        "dual_verified_count": dual_verified_count,
        "total_executions": total_executions,
        "total_settlements": total_settlements,
        "grand_totals": dict(grand_totals),
        "rail_totals": {k: dict(v) for k, v in rail_totals.items()},
        "tenant_totals": {k: dict(v) for k, v in tenant_totals.items()},
        "line_items": line_items,
        "errors": errors,
    }
    statement_core["statement_sha256"] = _canonical_sha256(statement_core)
    return statement_core


def summarize_billing_statement(
    statement: dict[str, Any],
    *,
    mirrored_at: str | None = None,
) -> dict[str, Any]:
    """Produce a compact per-tenant/per-rail mirror summary without bulky line_items."""
    ts = mirrored_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    tenant_bundle_counts: dict[str, int] = defaultdict(int)
    tenant_rail_totals: dict[str, dict[str, dict[str, int]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(int))
    )
    for item in statement.get("line_items") or []:
        if not isinstance(item, dict):
            continue
        tenant_id = str(item.get("tenant_id") or "unknown")
        tenant_bundle_counts[tenant_id] += 1
        for st in item.get("settlements") or []:
            if not isinstance(st, dict):
                continue
            rail = str(st.get("rail") or "unknown")
            ccy = str(st.get("currency") or "USD")
            minor = int(st.get("minor") or 0)
            tenant_rail_totals[tenant_id][rail][ccy] += minor

    return {
        "schema": BILLING_SUMMARY_SCHEMA,
        "mirrored_at": ts,
        "verified": bool(statement.get("verified", False)),
        "bundle_count": int(statement.get("bundle_count", 0)),
        "dual_verified_count": int(statement.get("dual_verified_count", 0)),
        "total_executions": int(statement.get("total_executions", 0)),
        "total_settlements": int(statement.get("total_settlements", 0)),
        "grand_totals": dict(statement.get("grand_totals") or {}),
        "rail_totals": {
            k: dict(v) for k, v in (statement.get("rail_totals") or {}).items()
        },
        "tenant_totals": {
            k: dict(v) for k, v in (statement.get("tenant_totals") or {}).items()
        },
        "tenant_bundle_counts": dict(sorted(tenant_bundle_counts.items())),
        "tenant_rail_totals": {
            t: {r: dict(sorted(ccys.items())) for r, ccys in sorted(rails.items())}
            for t, rails in sorted(tenant_rail_totals.items())
        },
        "statement_sha256": statement.get("statement_sha256"),
        "errors": list(statement.get("errors") or []),
    }
