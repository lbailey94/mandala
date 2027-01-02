from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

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


class TestOtelExport(unittest.TestCase):
    def test_project_match_span_zero_float_and_digest(self) -> None:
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
        self.assertEqual(len(span["trace_id"]), 32)
        self.assertEqual(len(span["span_id"]), 16)
        self.assertEqual(span["status"]["code"], "OK")
        attrs = span["attributes"]
        self.assertEqual(attrs["gen_ai.operation.name"], "execute_tool")
        self.assertEqual(attrs["gen_ai.system"], "google.gemini")
        self.assertEqual(attrs["mandala.profile"], EMBODIED_PROFILE)
        self.assertTrue(attrs["mandala.action_envelope_digest"].startswith("sha384:"))
        self.assertIs(attrs["mandala.zero_float"], True)
        self.assertEqual(attrs["mandala.tetragon.events_total"], 18)
        self.assertEqual(attrs["mandala.lakshmi.memory_pressure_bps"], 1200)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "mandala_otel.jsonl"
            res = export_spans_jsonl([span], out)
            self.assertEqual(res["exported_spans"], 1)
            line = json.loads(out.read_text(encoding="utf-8").strip())
            self.assertEqual(line, span)
            assert_zero_float(line)

    def test_project_mismatch_span_marks_error(self) -> None:
        span = project_flight_recorder_span(
            run_id="run-002",
            chain_head=CHAIN_HEAD,
            effect_check=_mismatch_effect_check(),
            model="qwen2.5-local",
            started_at="2026-12-30T21:01:00Z",
            duration_ms=10,
        )
        self.assertEqual(span["status"]["code"], "ERROR")
        self.assertIn("MISMATCH:CB_OPEN", span["status"]["message"])
        self.assertEqual(span["attributes"]["gen_ai.system"], "ollama.local")

    def test_zero_float_rejects_floats_in_envelope_and_duration(self) -> None:
        with self.assertRaisesRegex(ValueError, "zero-float violation"):
            project_flight_recorder_span(
                run_id="run-003",
                chain_head=CHAIN_HEAD,
                effect_check=_match_effect_check(),
                lakshmi_snapshot={"karma_debt_fixed": 0.25},  # type: ignore[dict-item]
            )
        with self.assertRaisesRegex(ValueError, "duration_ms"):
            project_flight_recorder_span(
                run_id="run-004",
                chain_head=CHAIN_HEAD,
                effect_check=_match_effect_check(),
                duration_ms=1.5,  # type: ignore[arg-type]
            )

    def test_cli_exports_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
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
            self.assertEqual(rc, 0)
            rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["attributes"]["mandala.action_envelope_digest"].startswith("sha384:"))


if __name__ == "__main__":
    unittest.main()
