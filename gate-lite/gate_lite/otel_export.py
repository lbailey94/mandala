"""OpenTelemetry `gen_ai.*` flight-recorder exporter for MANDALA_OS (`gate-lite`).

Wires `/home/lucas/.local/bin/wm-otel-export` conventions onto MANDALA_OS's
SCITT-01 / `effect_assurance`, Tetragon eBPF observer, and Lakshmi homeostat
telemetry to emit deterministic, **zero-float** OpenTelemetry `gen_ai.*` JSONL
spans with canonical action-envelope digests compatible with `wm.embodied.v1`.

Pure stdlib + optional `wm-otel-export` loader (zero external dependencies).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

from .effect_assurance import (
    ASSURANCE_CLAIM_SCHEMA,
    SCITT_EFFECT_STATEMENT_SCHEMA,
    build_effect_assurance_claim,
    build_scitt_effect_statement,
)
from .karmic_effects import canonical_effect_sha256

DEFAULT_WM_OTEL_BIN = Path(
    os.environ.get("WM_OTEL_EXPORT_BIN", str(Path.home() / ".local" / "bin" / "wm-otel-export"))
)
EMBODIED_PROFILE = "wm.embodied.v1"


def _load_wm_otel_module(bin_path: Path = DEFAULT_WM_OTEL_BIN) -> Any | None:
    """Best-effort loader for `/home/lucas/.local/bin/wm-otel-export`."""
    if not bin_path.is_file():
        return None
    loader = importlib.machinery.SourceFileLoader("wm_otel_export_bin", str(bin_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception:
        return None
    return mod


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha384_digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "sha384:" + hashlib.sha384(canonical).hexdigest()


def assert_zero_float(value: Any, path: str = "$") -> None:
    """Recursively reject any Python `float` so JCS/CPR hashes stay bit-identical."""
    if isinstance(value, float):
        raise ValueError(f"zero-float violation at {path}: got float {value!r}")
    if isinstance(value, dict):
        for k, v in value.items():
            assert_zero_float(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            assert_zero_float(item, f"{path}[{i}]")


def _detect_system(model: str | None, wm_mod: Any | None) -> str:
    if wm_mod is not None and hasattr(wm_mod, "detect_genai_system"):
        return str(wm_mod.detect_genai_system(model))
    m = (model or "").strip().lower()
    if any(kw in m for kw in ("gemma", "ollama", "qwen")):
        return "ollama.local"
    return "google.gemini"


def _iso_to_unix_nano(ts_str: str | None, wm_mod: Any | None) -> int:
    if wm_mod is not None and hasattr(wm_mod, "_iso_to_unix_nano"):
        return int(wm_mod._iso_to_unix_nano(ts_str))
    if not ts_str:
        return 0
    from datetime import datetime, timezone

    s = str(ts_str).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp()) * 1_000_000_000 + dt.microsecond * 1_000
    except ValueError:
        return 0


def build_action_envelope_digest(
    *,
    run_id: str,
    chain_head: str,
    effect_check_sha256: str,
    declared_effect_sha256: str,
    tetragon_summary: dict[str, Any] | None = None,
    lakshmi_snapshot: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Construct canonical zero-float action envelope + `sha384:...` digest."""
    envelope: dict[str, Any] = {
        "profile": EMBODIED_PROFILE,
        "run_id": str(run_id),
        "chain_head": str(chain_head),
        "effect_check_sha256": str(effect_check_sha256),
        "declared_effect_sha256": str(declared_effect_sha256),
    }
    if tetragon_summary is not None:
        assert_zero_float(tetragon_summary, "tetragon_summary")
        envelope["tetragon_summary"] = tetragon_summary
    if lakshmi_snapshot is not None:
        assert_zero_float(lakshmi_snapshot, "lakshmi_snapshot")
        envelope["lakshmi_snapshot"] = lakshmi_snapshot
    assert_zero_float(envelope, "action_envelope")
    return _sha384_digest(envelope), envelope


def project_flight_recorder_span(
    *,
    run_id: str,
    chain_head: str,
    effect_check: dict[str, Any],
    model: str = "mandala-gate-lite",
    operation_name: str = "execute_tool",
    started_at: str | None = None,
    duration_ms: int = 0,
    tetragon_summary: dict[str, Any] | None = None,
    lakshmi_snapshot: dict[str, Any] | None = None,
    strict: bool = False,
    wm_otel_bin: Path = DEFAULT_WM_OTEL_BIN,
) -> dict[str, Any]:
    """Project MANDALA_OS flight-recorder telemetry to a zero-float OTel `gen_ai.*` span."""
    if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or duration_ms < 0:
        raise ValueError(f"duration_ms must be a non-negative int (no float/bool): {duration_ms!r}")

    assert_zero_float(effect_check, "effect_check")
    claim = build_effect_assurance_claim(effect_check, strict=strict)
    scitt_stmt = build_scitt_effect_statement(
        chain_head=chain_head,
        run_id=run_id,
        effect_check=effect_check,
        strict=strict,
    )
    envelope_digest, _envelope = build_action_envelope_digest(
        run_id=run_id,
        chain_head=chain_head,
        effect_check_sha256=claim["effect_check_sha256"],
        declared_effect_sha256=claim["declared_effect_sha256"],
        tetragon_summary=tetragon_summary,
        lakshmi_snapshot=lakshmi_snapshot,
    )

    wm_mod = _load_wm_otel_module(wm_otel_bin)
    start_ns = _iso_to_unix_nano(started_at, wm_mod)
    end_ns = start_ns + duration_ms * 1_000_000
    trace_id = _sha256_hex(f"mandala-run:{run_id}")[:32]
    parent_span_id = _sha256_hex(f"mandala-root:{run_id}")[:16]
    span_id = _sha256_hex(f"mandala-span:{run_id}:{claim['effect_check_sha256']}")[:16]

    status_code = "OK" if claim["assurance_status"] == "PASS" else "ERROR"
    otel_status: dict[str, Any] = {"code": status_code}
    if status_code == "ERROR":
        otel_status["message"] = f"{claim['verdict']}:{claim['circuit_action']}"

    attrs: dict[str, Any] = {
        "gen_ai.operation.name": operation_name,
        "gen_ai.system": _detect_system(model, wm_mod),
        "gen_ai.request.model": str(model),
        "mandala.profile": EMBODIED_PROFILE,
        "mandala.run_id": str(run_id),
        "mandala.chain_head": str(chain_head),
        "mandala.assurance_schema": ASSURANCE_CLAIM_SCHEMA,
        "mandala.scitt_statement_schema": SCITT_EFFECT_STATEMENT_SCHEMA,
        "mandala.scitt_statement_sha256": canonical_effect_sha256(scitt_stmt),
        "mandala.effect_check_sha256": claim["effect_check_sha256"],
        "mandala.declared_effect_sha256": claim["declared_effect_sha256"],
        "mandala.action_envelope_digest": envelope_digest,
        "mandala.verdict": claim["verdict"],
        "mandala.circuit_action": claim["circuit_action"],
        "mandala.assurance_status": claim["assurance_status"],
        "mandala.debt_fixed": claim["debt"],
        "mandala.observer": claim["observer"],
        "mandala.observer_incomplete": bool(claim["observer_incomplete"]),
        "mandala.violation_count": int(claim["violation_count"]),
        "mandala.zero_float": True,
        "mandala.wm_otel_export_wired": wm_mod is not None,
        "duration_ms": duration_ms,
    }
    if tetragon_summary is not None:
        attrs["mandala.tetragon.events_total"] = int(tetragon_summary.get("events_total", 0))
        attrs["mandala.tetragon.dropped_events"] = int(tetragon_summary.get("dropped_events", 0))
        attrs["mandala.tetragon.observer_complete"] = bool(tetragon_summary.get("observer_complete", True))
    if lakshmi_snapshot is not None:
        if "karma_debt_fixed" in lakshmi_snapshot:
            attrs["mandala.lakshmi.karma_debt_fixed"] = str(lakshmi_snapshot["karma_debt_fixed"])
        if "memory_pressure_bps" in lakshmi_snapshot:
            attrs["mandala.lakshmi.memory_pressure_bps"] = int(lakshmi_snapshot["memory_pressure_bps"])

    span = {
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "name": f"{operation_name} mandala.flight_recorder",
        "start_time_unix_nano": start_ns,
        "end_time_unix_nano": end_ns,
        "status": otel_status,
        "attributes": attrs,
    }
    assert_zero_float(span, "otel_span")
    return span


def export_spans_jsonl(spans: list[dict[str, Any]], out_path: Path) -> dict[str, Any]:
    """Validate zero-float invariant and write deterministic JSONL spans."""
    for idx, sp in enumerate(spans):
        assert_zero_float(sp, f"spans[{idx}]")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        for sp in spans:
            fh.write(json.dumps(sp, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n")
    return {"exported_spans": len(spans), "out_path": str(out_path)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mandala-otel-export",
        description="Export MANDALA_OS flight-recorder JSON records to zero-float OTel gen_ai.* JSONL.",
    )
    parser.add_argument("--input", type=Path, required=True, help="Input JSON or JSONL flight-recorder record(s)")
    parser.add_argument("--out", type=Path, required=True, help="Output OTel JSONL path")
    parser.add_argument("--strict", action="store_true", help="Treat INSUFFICIENT_EVIDENCE as ERROR")
    parser.add_argument("--dry-run", action="store_true", help="Validate & print summary without writing --out")
    args = parser.parse_args(argv)

    raw_text = args.input.read_text(encoding="utf-8").strip()
    if not raw_text:
        records: list[dict[str, Any]] = []
    elif raw_text.startswith("["):
        records = json.loads(raw_text)
    elif raw_text.startswith("{") and "\n" not in raw_text:
        records = [json.loads(raw_text)]
    else:
        records = [json.loads(line) for line in raw_text.splitlines() if line.strip()]

    spans = [
        project_flight_recorder_span(
            run_id=r["run_id"],
            chain_head=r["chain_head"],
            effect_check=r["effect_check"],
            model=r.get("model", "mandala-gate-lite"),
            started_at=r.get("started_at"),
            duration_ms=int(r.get("duration_ms", 0)),
            tetragon_summary=r.get("tetragon_summary"),
            lakshmi_snapshot=r.get("lakshmi_snapshot"),
            strict=args.strict,
        )
        for r in records
    ]
    if args.dry_run:
        print(json.dumps({"dry_run": True, "exported_spans": len(spans), "sample": spans[:1]}, indent=2))
        return 0
    result = export_spans_jsonl(spans, args.out)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
