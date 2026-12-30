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
RECENT_EFFECT_EVENTS_MAX = 10
QUARANTINED_KEYS_MAX = 50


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
            "effect_cb_open": 0,
            "effect_debt_nonzero": 0,
            "karma_quarantine_trips": 0,
        }
        self._last_execution: dict[str, Any] | None = None
        self._recent_denials: list[dict[str, Any]] = []
        self._karma_debt_total: float = 0.0
        self._last_effect_check: dict[str, Any] | None = None
        self._recent_effect_events: list[dict[str, Any]] = []
        self._quarantined_keys: dict[str, dict[str, Any]] = {}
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
        prev_karmic = data.get("karmic_effects")
        if isinstance(prev_karmic, dict):
            try:
                self._karma_debt_total = max(0.0, float(prev_karmic.get("debt_total") or 0.0))
            except (TypeError, ValueError):
                self._karma_debt_total = 0.0
            if isinstance(prev_karmic.get("last_effect_check"), dict):
                self._last_effect_check = dict(prev_karmic["last_effect_check"])
            if isinstance(prev_karmic.get("recent_events"), list):
                self._recent_effect_events = [
                    e for e in prev_karmic["recent_events"] if isinstance(e, dict)
                ][-RECENT_EFFECT_EVENTS_MAX:]
            if isinstance(prev_karmic.get("quarantined_keys"), dict):
                self._quarantined_keys = {
                    str(k): dict(v)
                    for k, v in list(prev_karmic["quarantined_keys"].items())[-QUARANTINED_KEYS_MAX:]
                    if isinstance(v, dict)
                }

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
            "karmic_effects": {
                "debt_total": f"{self._karma_debt_total:.4f}",
                "last_effect_check": dict(self._last_effect_check) if self._last_effect_check else None,
                "recent_events": list(self._recent_effect_events),
                "quarantined_keys": dict(self._quarantined_keys),
            },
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

    def record_effect_check(
        self,
        *,
        slot_id: str,
        circuit_action: str,
        debt: str | float,
        strict_assurance: bool = False,
        quarantined: bool = False,
        quarantine_keys: tuple[str, ...] = (),
        quarantine_record: dict[str, Any] | None = None,
        runner: Any,
        slot_counts: dict[str, int],
    ) -> dict[str, Any]:
        try:
            debt_val = max(0.0, float(debt))
        except (TypeError, ValueError):
            debt_val = 0.0
        if circuit_action == "CB_OPEN":
            self._counters["effect_cb_open"] += 1
        if debt_val > 0.0:
            self._counters["effect_debt_nonzero"] += 1
            self._karma_debt_total = round(self._karma_debt_total + debt_val, 4)
        if quarantined:
            self._counters["karma_quarantine_trips"] += 1
            for qk in quarantine_keys:
                self._quarantined_keys[str(qk)] = dict(quarantine_record or {"active": True})
            if len(self._quarantined_keys) > QUARANTINED_KEYS_MAX:
                excess = len(self._quarantined_keys) - QUARANTINED_KEYS_MAX
                for old_k in list(self._quarantined_keys.keys())[:excess]:
                    del self._quarantined_keys[old_k]
        event = {
            "ts": _rfc3339(),
            "slot_id": str(slot_id),
            "circuit_action": str(circuit_action),
            "debt": f"{debt_val:.4f}",
            "strict_assurance": bool(strict_assurance),
            "quarantined": bool(quarantined),
        }
        self._last_effect_check = dict(event)
        if circuit_action == "CB_OPEN" or debt_val > 0.0 or quarantined:
            self._recent_effect_events.append(event)
            self._recent_effect_events = self._recent_effect_events[-RECENT_EFFECT_EVENTS_MAX:]
        return self.flush(runner=runner, slot_counts=slot_counts)

    def clear_quarantine(
        self,
        keys: tuple[str, ...],
        *,
        runner: Any,
        slot_counts: dict[str, int],
    ) -> dict[str, Any]:
        for k in keys:
            self._quarantined_keys.pop(str(k), None)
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

    def record_effect_check(
        self,
        *,
        slot_id: str,
        circuit_action: str,
        debt: str | float,
        strict_assurance: bool = False,
        quarantined: bool = False,
        quarantine_keys: tuple[str, ...] = (),
        quarantine_record: dict[str, Any] | None = None,
        runner: Any,
        slot_counts: dict[str, int],
    ) -> dict[str, Any]:
        try:
            debt_val = max(0.0, float(debt))
        except (TypeError, ValueError):
            debt_val = 0.0
        if circuit_action == "CB_OPEN":
            self._counters["effect_cb_open"] += 1
        if debt_val > 0.0:
            self._counters["effect_debt_nonzero"] += 1
            self._karma_debt_total = round(self._karma_debt_total + debt_val, 4)
        if quarantined:
            self._counters["karma_quarantine_trips"] += 1
            for qk in quarantine_keys:
                self._quarantined_keys[str(qk)] = dict(quarantine_record or {"active": True})
            if len(self._quarantined_keys) > QUARANTINED_KEYS_MAX:
                excess = len(self._quarantined_keys) - QUARANTINED_KEYS_MAX
                for old_k in list(self._quarantined_keys.keys())[:excess]:
                    del self._quarantined_keys[old_k]
        event = {
            "ts": _rfc3339(),
            "slot_id": str(slot_id),
            "circuit_action": str(circuit_action),
            "debt": f"{debt_val:.4f}",
            "strict_assurance": bool(strict_assurance),
            "quarantined": bool(quarantined),
        }
        self._last_effect_check = dict(event)
        if circuit_action == "CB_OPEN" or debt_val > 0.0 or quarantined:
            self._recent_effect_events.append(event)
            self._recent_effect_events = self._recent_effect_events[-RECENT_EFFECT_EVENTS_MAX:]
        return self.flush(runner=runner, slot_counts=slot_counts)

    def clear_quarantine(
        self,
        keys: tuple[str, ...],
        *,
        runner: Any,
        slot_counts: dict[str, int],
    ) -> dict[str, Any]:
        for k in keys:
            self._quarantined_keys.pop(str(k), None)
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

    def record_effect_check(
        self,
        *,
        slot_id: str,
        circuit_action: str,
        debt: str | float,
        strict_assurance: bool = False,
        quarantined: bool = False,
        quarantine_keys: tuple[str, ...] = (),
        quarantine_record: dict[str, Any] | None = None,
        runner: Any,
        slot_counts: dict[str, int],
    ) -> dict[str, Any]:
        try:
            debt_val = max(0.0, float(debt))
        except (TypeError, ValueError):
            debt_val = 0.0
        if circuit_action == "CB_OPEN":
            self._counters["effect_cb_open"] += 1
        if debt_val > 0.0:
            self._counters["effect_debt_nonzero"] += 1
            self._karma_debt_total = round(self._karma_debt_total + debt_val, 4)
        if quarantined:
            self._counters["karma_quarantine_trips"] += 1
            for qk in quarantine_keys:
                self._quarantined_keys[str(qk)] = dict(quarantine_record or {"active": True})
            if len(self._quarantined_keys) > QUARANTINED_KEYS_MAX:
                excess = len(self._quarantined_keys) - QUARANTINED_KEYS_MAX
                for old_k in list(self._quarantined_keys.keys())[:excess]:
                    del self._quarantined_keys[old_k]
        event = {
            "ts": _rfc3339(),
            "slot_id": str(slot_id),
            "circuit_action": str(circuit_action),
            "debt": f"{debt_val:.4f}",
            "strict_assurance": bool(strict_assurance),
            "quarantined": bool(quarantined),
        }
        self._last_effect_check = dict(event)
        if circuit_action == "CB_OPEN" or debt_val > 0.0 or quarantined:
            self._recent_effect_events.append(event)
            self._recent_effect_events = self._recent_effect_events[-RECENT_EFFECT_EVENTS_MAX:]
        return self.flush(runner=runner, slot_counts=slot_counts)

    def clear_quarantine(
        self,
        keys: tuple[str, ...],
        *,
        runner: Any,
        slot_counts: dict[str, int],
    ) -> dict[str, Any]:
        for k in keys:
            self._quarantined_keys.pop(str(k), None)
        return self.flush(runner=runner, slot_counts=slot_counts)
