"""Read-only Gnosis Portal telemetry mirror for gate-lite (`gnosis.gate_lite.v1`).

Atomically writes a Zero-PII JSON snapshot of gate-lite runner identity,
active slot counts, pre_command / covert-egress denial counters, and latest
execution/receipt evidence so LAKSHMI (`/api/gnosis`, `/mandala`) and
`wm3-tui` (`SidecarBusSnapshot`) can observe confinement state without
touching gate-lite's SQLite registry or private VFS host handles.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GNOSIS_GATE_SCHEMA = "gnosis.gate_lite.v1"
RECENT_DENIALS_MAX = 10


def _rfc3339(ts: float | None = None) -> str:
    val = time.time() if ts is None else ts
    return datetime.fromtimestamp(val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".gnosis-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _sanitize_runner_info(runner: Any) -> dict[str, Any]:
    """Extract Zero-PII runner identity (no raw host filesystem paths)."""
    info: dict[str, Any] = {
        "sandbox_class": getattr(runner, "sandbox_class", "unknown"),
        "profile_id": getattr(runner, "profile_id", None),
        "profile_status": getattr(runner, "profile_status", "stub" if getattr(runner, "sandbox_class", None) == "none" else "unknown"),
        "executable_digest": getattr(runner, "runner_digest", None),
    }
    if hasattr(runner, "side_channel_posture"):
        posture = runner.side_channel_posture()
        if posture:
            info["side_channel_posture"] = posture
    return info


class GnosisTelemetry:
    """Fail-soft atomic snapshot writer for gate-lite observability."""

    def __init__(
        self,
        primary_path: Path,
        *,
        gate_id: str,
        gate_did: str,
        policy_version: str,
        receipt_spec: str,
        mirror_path: str | Path | None = None,
    ):
        self.primary_path = Path(primary_path)
        env_mirror = (os.environ.get("MANDALA_GNOSIS_GATE_PATH") or "").strip()
        resolved_mirror = mirror_path if mirror_path is not None else (env_mirror or None)
        self.mirror_path = Path(resolved_mirror).expanduser() if resolved_mirror else None
        self.gate_id = gate_id
        self.gate_did = gate_did
        self.policy_version = policy_version
        self.receipt_spec = receipt_spec

        self._counters: dict[str, int] = {
            "passes_issued": 0,
            "exec_allowed": 0,
            "exec_denied_pre_command": 0,
            "exec_denied_covert_egress": 0,
            "exec_failed": 0,
            "trace_guard_pass": 0,
            "trace_guard_fail": 0,
        }
        self._last_execution: dict[str, Any] | None = None
        self._recent_denials: list[dict[str, Any]] = []
        self._load_existing()

    def _load_existing(self) -> None:
        if not self.primary_path.is_file():
            return
        try:
            data = json.loads(self.primary_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or data.get("schema") != GNOSIS_GATE_SCHEMA:
            return
        prev_counters = data.get("counters")
        if isinstance(prev_counters, dict):
            for key in self._counters:
                val = prev_counters.get(key)
                if isinstance(val, int) and val >= 0:
                    self._counters[key] = val
        prev_last = data.get("last_execution")
        if isinstance(prev_last, dict):
            self._last_execution = dict(prev_last)
        prev_denials = data.get("recent_denials")
        if isinstance(prev_denials, list):
            self._recent_denials = [d for d in prev_denials if isinstance(d, dict)][-RECENT_DENIALS_MAX:]

    def snapshot(self, *, runner: Any, slot_counts: dict[str, int]) -> dict[str, Any]:
        now = time.time()
        return {
            "schema": GNOSIS_GATE_SCHEMA,
            "written_at": round(now, 3),
            "ts": _rfc3339(now),
            "gate_id": self.gate_id,
            "gate_did": self.gate_did,
            "policy_version": self.policy_version,
            "receipt_spec": self.receipt_spec,
            "runner": _sanitize_runner_info(runner),
            "slots": dict(slot_counts),
            "counters": dict(self._counters),
            "last_execution": dict(self._last_execution) if self._last_execution else None,
            "recent_denials": list(self._recent_denials),
        }

    def flush(self, *, runner: Any, slot_counts: dict[str, int]) -> dict[str, Any]:
        payload = self.snapshot(runner=runner, slot_counts=slot_counts)
        for target in (self.primary_path, self.mirror_path):
            if target is None:
                continue
            try:
                _atomic_write_json(target, payload)
            except OSError:
                # Fail-soft: telemetry mirror issues never block governed execution.
                pass
        return payload

    def record_pass(self, *, runner: Any, slot_counts: dict[str, int]) -> dict[str, Any]:
        self._counters["passes_issued"] += 1
        return self.flush(runner=runner, slot_counts=slot_counts)

    def record_denial(
        self,
        *,
        rule: str,
        scope: str | None,
        property_name: str = "ScopeConfinement",
        runner: Any,
        slot_counts: dict[str, int],
    ) -> dict[str, Any]:
        if rule == "covert_egress_host":
            self._counters["exec_denied_covert_egress"] += 1
        else:
            self._counters["exec_denied_pre_command"] += 1
        self._recent_denials.append(
            {
                "ts": _rfc3339(),
                "rule": str(rule),
                "scope": str(scope or rule),
                "property": str(property_name),
            }
        )
        self._recent_denials = self._recent_denials[-RECENT_DENIALS_MAX:]
        return self.flush(runner=runner, slot_counts=slot_counts)

    def record_exec(
        self,
        *,
        slot_id: str,
        exit_code: int,
        sandbox_class: str,
        egress_enforced: bool,
        egress_evidence_complete: bool,
        receipt_id: str,
        pre_command_allowed: bool | None,
        trace_guard_ok: bool | None,
        runner: Any,
        slot_counts: dict[str, int],
    ) -> dict[str, Any]:
        if exit_code == 0 and egress_evidence_complete:
            self._counters["exec_allowed"] += 1
        else:
            self._counters["exec_failed"] += 1
        if trace_guard_ok is True:
            self._counters["trace_guard_pass"] += 1
        elif trace_guard_ok is False:
            self._counters["trace_guard_fail"] += 1
        self._last_execution = {
            "ts": _rfc3339(),
            "slot_id": slot_id,
            "exit_code": int(exit_code),
            "sandbox_class": str(sandbox_class),
            "egress_enforced": bool(egress_enforced),
            "egress_evidence_complete": bool(egress_evidence_complete),
            "pre_command_allowed": pre_command_allowed,
            "trace_guard_ok": trace_guard_ok,
            "receipt_id": str(receipt_id),
        }
        return self.flush(runner=runner, slot_counts=slot_counts)
