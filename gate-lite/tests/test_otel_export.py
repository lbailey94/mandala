from __future__ import annotations

import json
from pathlib import Path

import pytest

from gate_lite.otel_export import (
    EMBODIED_PROFILE,
    assert_zero_float,
    export_spans_jsonl,
    main as otel_main,
    project_flight_recorder_span,
)

DECL_SHA = "sha256:" + "a" * 64
CHAIN_HEAD = "sha256:" + "b" * 64


def _match_effect_check() -> dict:
    return {
        "verdict": "MATCH",
        "circuit_action": "ALLOW",
        "observer": "ebpf-tetragon",
        "enforcer_tier": "L2",
        "declared_effect_sha256": DECL_SHA,
        "debt": "0.0000",
        "observer_incomplete": False,
        "incomplete_reasons": [],
        "violations": [],
    }


def _mismatch_effect_check() -> dict:
    return {
        "verdict": "MISMATCH",
        "circuit_action": "CB_OPEN",
        "observer": "ebpf-tetragon",
        "enforcer_tier": "L2",
        "declared_effect_sha256": DECL_SHA,
        "debt": "3.0000",
        "observer_incomplete": False,
        "incomplete_reasons": [],
        "violations": [
            {
                "rule": "fs.write.outside_scope",
                "breach_class": "CLASS_C_KERNEL",
                "weight": "3.0000",
            }
        ],
    }


def test_project_match_span_zero_float_and_digest(tmp_path: Path) -> None:
    span = project_flight_recorder_span(
        run_id="run-001",
        chain_head=CHAIN_HEAD,
        effect_check=_match_effect_check(),
        model="gemini-helium-medium",
        started_at="2026-12-30T21:00:00Z",
        duration_ms=42,
        tetragon_summary={"events_total": 18, "dropped_events": 0, "observer_complete": True},
        lakshmi_snapshot={"karma_debt_fixed": "0.0000", "memory_pressure_bps": 1200},
    )
    assert_zero_float(span)
    assert len(span["trace_id"]) == 32
    assert len(span["span_id"]) == 16
    assert span["status"]["code"] == "OK"
    attrs = span["attributes"]
    assert attrs["gen_ai.operation.name"] == "execute_tool"
    assert attrs["gen_ai.system"] == "google.gemini"
    assert attrs["mandala.profile"] == EMBODIED_PROFILE
    assert attrs["mandala.action_envelope_digest"].startswith("sha384:")
    assert attrs["mandala.zero_float"] is True
    assert attrs["mandala.tetragon.events_total"] == 18
    assert attrs["mandala.lakshmi.memory_pressure_bps"] == 1200

    out = tmp_path / "mandala_otel.jsonl"
    res = export_spans_jsonl([span], out)
    assert res["exported_spans"] == 1
    line = json.loads(out.read_text(encoding="utf-8").strip())
    assert line == span
    assert_zero_float(line)


def test_project_mismatch_span_marks_error() -> None:
    span = project_flight_recorder_span(
        run_id="run-002",
        chain_head=CHAIN_HEAD,
        effect_check=_mismatch_effect_check(),
        model="qwen2.5-local",
        started_at="2026-12-30T21:01:00Z",
        duration_ms=10,
    )
    assert span["status"]["code"] == "ERROR"
    assert "MISMATCH:CB_OPEN" in span["status"]["message"]
    assert span["attributes"]["gen_ai.system"] == "ollama.local"


def test_zero_float_rejects_floats_in_envelope_and_duration() -> None:
    with pytest.raises(ValueError, match="zero-float violation"):
        project_flight_recorder_span(
            run_id="run-003",
            chain_head=CHAIN_HEAD,
            effect_check=_match_effect_check(),
            lakshmi_snapshot={"karma_debt_fixed": 0.25},  # type: ignore[dict-item]
        )
    with pytest.raises(ValueError, match="duration_ms"):
        project_flight_recorder_span(
            run_id="run-004",
            chain_head=CHAIN_HEAD,
            effect_check=_match_effect_check(),
            duration_ms=1.5,  # type: ignore[arg-type]
        )


def test_cli_exports_jsonl(tmp_path: Path) -> None:
    inp = tmp_path / "records.jsonl"
    out = tmp_path / "spans.jsonl"
    rec = {
        "run_id": "run-cli-1",
        "chain_head": CHAIN_HEAD,
        "effect_check": _match_effect_check(),
        "started_at": "2026-12-30T21:05:00Z",
        "duration_ms": 5,
    }
    inp.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    rc = otel_main(["--input", str(inp), "--out", str(out)])
    assert rc == 0
    rows = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(rows) == 1
    assert rows[0]["attributes"]["mandala.action_envelope_digest"].startswith("sha384:")
