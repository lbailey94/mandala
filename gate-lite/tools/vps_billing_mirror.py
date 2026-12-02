#!/usr/bin/env python3
"""M9 Dual-Verified Billing Statement Mirror + Per-Tenant Summary & Archive CLI.

Reads signed CPR 0.5 receipt bundles from `--receipts-dir`, verifies every bundle
dual-mode (Python + Rust), atomically writes:
  - `--out-json`: full `mandala.billing_statement.v1` statement
  - `--summary-out-json`: compact `mandala.billing_summary.v1` summary with
    `tenant_totals`, `tenant_bundle_counts`, `tenant_rail_totals`, `rail_totals`,
    `grand_totals`, and `statement_sha256` (omitting bulky `line_items`)
  - `--history-jsonl`: deduplicated append-only audit trail (only appends when
    `statement_sha256` or `bundle_count` changes)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gate_lite.billing import reconstruct_billing_from_bundles, summarize_billing_statement  # noqa: E402


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _last_history_entry(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if not lines:
            return None
        parsed = json.loads(lines[-1])
        return parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError):
        return None


def _append_history_dedup(path: Path, summary: dict[str, Any]) -> bool:
    last = _last_history_entry(path)
    if (
        last is not None
        and last.get("statement_sha256") == summary.get("statement_sha256")
        and last.get("bundle_count") == summary.get("bundle_count")
        and last.get("verified") == summary.get("verified")
    ):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(summary, sort_keys=True, separators=(",", ":")) + "\n")
    return True


def mirror_receipts_dir(
    receipts_dir: Path,
    *,
    out_json: Path | None = None,
    summary_out_json: Path | None = None,
    history_jsonl: Path | None = None,
    rust_verifier_bin: str | None = None,
    require_rust: bool = False,
    allow_empty: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    if not receipts_dir.is_dir():
        raise FileNotFoundError(f"receipts directory not found: {receipts_dir}")

    bundle_paths = sorted(p for p in receipts_dir.rglob("*.json") if p.is_file())
    bundles: list[dict[str, Any]] = []
    load_errors: list[str] = []
    for p in bundle_paths:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("receipts"), list):
                load_errors.append(f"{p.name}: not a valid CPR receipt bundle object")
            else:
                bundles.append(data)
        except (OSError, ValueError) as exc:
            load_errors.append(f"{p.name}: unreadable JSON ({exc})")

    stmt = reconstruct_billing_from_bundles(
        bundles,
        rust_verifier_bin=rust_verifier_bin,
        require_rust=require_rust,
    )
    if load_errors:
        stmt["errors"] = [*load_errors, *stmt["errors"]]
        stmt["verified"] = False
    if not bundles and not allow_empty:
        stmt["errors"] = ["no receipt bundles found", *stmt["errors"]]
        stmt["verified"] = False

    summary = summarize_billing_statement(stmt)
    if out_json is not None:
        _write_json_atomic(out_json, stmt)
    if summary_out_json is not None:
        _write_json_atomic(summary_out_json, summary)
    history_appended = False
    if history_jsonl is not None:
        history_appended = _append_history_dedup(history_jsonl, summary)
    return stmt, summary, history_appended


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Mirror M9 dual-verified CPR 0.5 billing statement with per-tenant summary & history archive"
    )
    ap.add_argument("--receipts-dir", required=True, help="directory containing signed CPR JSON receipt bundles")
    ap.add_argument("--out-json", default=None, help="atomic output path for full mandala.billing_statement.v1 JSON")
    ap.add_argument("--summary-out-json", default=None, help="atomic output path for compact mandala.billing_summary.v1 JSON")
    ap.add_argument("--history-jsonl", default=None, help="append-only deduplicated JSONL archive of summaries")
    ap.add_argument("--rust-verifier", default=None, help="override independent Rust continuity-receipt-verify binary")
    ap.add_argument("--require-rust", action="store_true", help="fail closed if independent Rust verifier is unavailable")
    ap.add_argument("--allow-empty", action="store_true", help="succeed with empty statement when receipts-dir is empty")
    args = ap.parse_args(argv)

    try:
        stmt, summary, _ = mirror_receipts_dir(
            Path(args.receipts_dir).expanduser(),
            out_json=Path(args.out_json).expanduser() if args.out_json else None,
            summary_out_json=Path(args.summary_out_json).expanduser() if args.summary_out_json else None,
            history_jsonl=Path(args.history_jsonl).expanduser() if args.history_jsonl else None,
            rust_verifier_bin=args.rust_verifier,
            require_rust=args.require_rust,
            allow_empty=args.allow_empty,
        )
    except FileNotFoundError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2

    print(json.dumps(summary, indent=2))
    return 0 if stmt["verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
