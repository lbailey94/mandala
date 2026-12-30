#!/usr/bin/env python3
"""Lakshmi dashboard — stdlib reader for the local mirror + WM telemetry galaxy.

Serves a static page and a tiny JSON API on 127.0.0.1 (default :3109):

    GET /             the dashboard page
    GET /mandala      the living-Mandala view (P0 encoding harness)
    GET /shell        unified Mandala Shell radial command palette (IDE/OS/Browser)
    GET /api/live     latest mirror snapshot + sampler meta, annotated with
                      freshness (age/stale) and per-policy explain/band zones
    GET /api/history  mirror windows (hours/limit), enriched from the galaxy
                      when WM is reachable (deduped by ts)
    GET /api/observations  mirror observation ring merged with the galaxy
                      (deduped by ts+policy_id; newest guaranteed)
    GET /api/events   os_telemetry_threshold events via WM bus.recent
                      (explicit feed_ok so empty is not confused with down)
    GET /api/bridge   Yama bridge strip: last window counts, feed
                      reachability, newest sandbox/shadow records
    GET /api/gnosis   unified read-only Gnosis Portal snapshot (`gnosis.portal.v1`)
                      combining Lakshmi, gate-lite runner/receipt telemetry, and
                      installed Kekkai organ status (explicit feed_ok/stale)
    GET /api/shell    unified Mandala Shell state (`mandala.shell.v1`) with
                      4 local+cloud planes and 6 consent/rollback radial wedges
    GET /api/loom     strictly read-only mirror of wm-xp-mcp `read_open_loops`
                      (`wm-open-loops/1.0`, optional ?include_all & ?include_stars)
    GET /api/healthz  this server + WM link state

No dependencies and no writes: the sampler owns the mirror files, WM owns the
galaxy. If WM is down the page keeps working from the mirror (fail-soft).
"""

from __future__ import annotations

import argparse
import importlib.util
import inspect
import json
import math
import os
import sqlite3
import sys
import threading
import time
import urllib.request
from collections.abc import Callable
from wm_mcp import call_tool
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

STATE_DEFAULT = os.path.expanduser("~/.local/share/lakshmi")
GATE_TELEMETRY_DEFAULT = os.path.expanduser(
    os.environ.get("MANDALA_GNOSIS_GATE_PATH", "~/.local/share/mandala/gate_lite_telemetry.json")
)
KEKKAI_STATS_DEFAULT = os.path.expanduser(
    os.environ.get("MANDALA_KEKKAI_STATS_PATH", "~/.local/share/mandala/kekkai_stats.json")
)
MODELS_DIR_DEFAULT = os.path.expanduser(
    os.environ.get("WM_MODELS_DIR", "~/.local/share/whitemagic/models")
)
HUGINN_SOCK_DEFAULT = os.path.join(
    os.environ.get("WM_TRICAMERAL_SOCK_DIR", "/tmp"), "wm_huginn.sock"
)
SANGHA_BOARD_DEFAULT = os.path.expanduser(
    os.environ.get("MANDALA_SANGHA_BOARD_DIR", "~/SharedWorkspace/board")
)
XP_MCP_DIR_DEFAULT = os.path.expanduser(
    os.environ.get(
        "WM_XP_MCP_DIR",
        os.path.join(
            os.environ.get("WM_REPOS_DIR", "~/Desktop/front burner/repos"),
            "whitemagic-agy-kit",
            "tools",
            "wm-xp-mcp",
        ),
    )
)
GNOSIS_PORTAL_SCHEMA = "gnosis.portal.v1"
MANDALA_SHELL_SCHEMA = "mandala.shell.v1"
KEKKAI_KNOWN_ORGANS = (
    ("huginn-3-cua", "huginn3_cua_school_v2.tm7b"),
    ("huginn-3", "huginn3_school_v4.tm7b"),
    ("muninn-6", "muninn6_school_v4.tm7b"),
    ("valkyrie-m3", "valkyrie_m3_1B_school_v40_s3.tm7b"),
)
PAGE_NAME = "dashboard.html"
LIVE_STALE_SECONDS = 90.0  # mirror older than this is disclosed as stalled
BRIDGE_METRICS = ("sandbox_unconfined", "sandbox_degraded", "tetragon_shadow")

_FILE_CACHE_LOCK = threading.Lock()
_HISTORY_CACHE: dict[str, tuple[int, int, int, list[tuple[datetime | None, dict]]]] = {}
_OBS_CACHE: dict[str, tuple[int, int, int, list[dict]]] = {}


def wm_tool(base: str, tool: str, arguments: dict, timeout: float) -> dict:
    return call_tool(base, tool, arguments, timeout)

def wm_alive(base: str, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(base.rstrip("/") + "/healthz", timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def parse_ts(value: str) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def load_mirror_history(state_dir: str, hours: float, limit: int) -> list[dict]:
    path = os.path.join(state_dir, "history.jsonl")
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    try:
        st = os.stat(path)
    except OSError:
        return []
    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _FILE_CACHE_LOCK:
        cached = _HISTORY_CACHE.get(path)
        parsed = cached[3] if (cached is not None and cached[:3] == sig) else None
    if parsed is None:
        parsed = []
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    parsed.append((parse_ts(record.get("ts", "")), record))
        except OSError:
            return []
        with _FILE_CACHE_LOCK:
            if len(_HISTORY_CACHE) > 16:
                _HISTORY_CACHE.clear()
            _HISTORY_CACHE[path] = (*sig, parsed)
    rows = [record for stamp, record in parsed if stamp is None or stamp >= cutoff]
    return rows[-limit:]


def galaxy_history(base: str, galaxy: str, limit: int, timeout: float) -> tuple[list[dict], str | None]:
    reply = wm_tool(
        base,
        "memory.search",
        {"query": "telemetry.window", "galaxy": galaxy, "limit": max(limit, 10)},
        timeout,
    )
    if not isinstance(reply, dict) or "_error" in reply or reply.get("status") != "success":
        reason = reply.get("_error") if isinstance(reply, dict) else "unexpected reply"
        return [], str(reason)
    rows: list[dict] = []
    for hit in reply.get("results", []):
        content = hit.get("content") if isinstance(hit, dict) else None
        if not isinstance(content, str):
            continue
        try:
            record = json.loads(content)
        except ValueError:
            continue
        if (
            isinstance(record, dict)
            and record.get("kind") == "telemetry.window"
            and isinstance(record.get("dim_notes"), dict)
        ):
            rows.append(record)
    return rows, None


def merge_history(local: list[dict], remote: list[dict], limit: int) -> list[dict]:
    by_ts: dict[str, dict] = {}
    for record in local + remote:
        ts = record.get("ts")
        if isinstance(ts, str) and ts:
            by_ts[ts] = record
    rows = sorted(by_ts.values(), key=lambda r: str(r.get("ts", "")))
    return rows[-limit:]


def load_mirror_observations(state_dir: str, limit: int) -> list[dict]:
    """Read the sampler's bounded observation ring (oldest first)."""
    path = os.path.join(state_dir, "observations.jsonl")
    try:
        st = os.stat(path)
    except OSError:
        return []
    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _FILE_CACHE_LOCK:
        cached = _OBS_CACHE.get(path)
        rows = cached[3] if (cached is not None and cached[:3] == sig) else None
    if rows is None:
        rows = []
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if (
                        isinstance(record, dict)
                        and record.get("kind") == "telemetry.observation"
                    ):
                        rows.append(record)
        except OSError:
            return []
        rows.sort(key=lambda r: str(r.get("ts", "")))
        with _FILE_CACHE_LOCK:
            if len(_OBS_CACHE) > 16:
                _OBS_CACHE.clear()
            _OBS_CACHE[path] = (*sig, rows)
    return rows[-limit:]


def merge_observations(mirror: list[dict], remote: list[dict], limit: int) -> list[dict]:
    """Merge mirror + store observations, deduped by ``(ts, policy_id)``.

    Mirror-first: the sampler's local ring is authoritative for the records it
    has seen, so it wins a key collision; the store supplies deep history that
    is older than the ring (recency fix A — FTS ranking alone loses the tail).
    """
    by_key: dict[tuple[str, str], dict] = {}
    for record in remote:
        ts = record.get("ts")
        pid = record.get("policy_id")
        if isinstance(ts, str) and ts and isinstance(pid, str) and pid:
            by_key[(ts, pid)] = record
    for record in mirror:
        ts = record.get("ts")
        pid = record.get("policy_id")
        if isinstance(ts, str) and ts and isinstance(pid, str) and pid:
            by_key[(ts, pid)] = record
    rows = sorted(by_key.values(), key=lambda r: str(r.get("ts", "")))
    return rows[-limit:]


def rollup_to_point(record: dict) -> dict | None:
    """Normalize a telemetry.rollup into a window-shaped point for the UI."""
    if not isinstance(record, dict) or record.get("kind") != "telemetry.rollup":
        return None
    dims_in = record.get("dims")
    dims: dict[str, float] = {}
    if isinstance(dims_in, dict):
        for name, stats in dims_in.items():
            if isinstance(stats, dict) and isinstance(stats.get("avg"), (int, float)):
                dims[name] = stats["avg"]
    harmony = record.get("harmony")
    score = harmony.get("avg") if isinstance(harmony, dict) else None
    if not isinstance(score, (int, float)):
        return None
    ts = record.get("period_start") or record.get("ts")
    if not isinstance(ts, str):
        return None
    return {
        "kind": "telemetry.rollup",
        "ts": ts,
        "window_seconds": 3600,
        "harmony_score": score,
        "dims": dims,
        "samples": record.get("samples"),
        "events": [],
    }


def galaxy_rollups(
    base: str, galaxy: str, hours: float, limit: int, timeout: float
) -> tuple[list[dict], str | None]:
    reply = wm_tool(
        base,
        "memory.search",
        {"query": "telemetry.rollup", "galaxy": galaxy, "limit": max(limit, 10)},
        timeout,
    )
    if not isinstance(reply, dict) or "_error" in reply or reply.get("status") != "success":
        reason = reply.get("_error") if isinstance(reply, dict) else "unexpected reply"
        return [], str(reason)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    points: list[dict] = []
    for hit in reply.get("results", []):
        content = hit.get("content") if isinstance(hit, dict) else None
        if not isinstance(content, str):
            continue
        try:
            record = json.loads(content)
        except ValueError:
            continue
        point = rollup_to_point(record)
        if point is None:
            continue
        stamp = parse_ts(point["ts"])
        if stamp is not None and stamp < cutoff:
            continue
        points.append(point)
    points.sort(key=lambda p: str(p.get("ts", "")))
    return points[-limit:], None


def galaxy_observations(
    base: str, galaxy: str, limit: int, timeout: float
) -> tuple[list[dict], str | None]:
    reply = wm_tool(
        base,
        "memory.search",
        {"query": "telemetry.observation", "galaxy": galaxy, "limit": max(limit, 10)},
        timeout,
    )
    if not isinstance(reply, dict) or "_error" in reply or reply.get("status") != "success":
        reason = reply.get("_error") if isinstance(reply, dict) else "unexpected reply"
        return [], str(reason)
    rows: list[dict] = []
    for hit in reply.get("results", []):
        content = hit.get("content") if isinstance(hit, dict) else None
        if not isinstance(content, str):
            continue
        try:
            record = json.loads(content)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("kind") == "telemetry.observation":
            rows.append(record)
    rows.sort(key=lambda r: str(r.get("ts", "")))
    return rows[-limit:], None


def live_freshness(
    payload: dict, now: float | None = None, stale_after: float = LIVE_STALE_SECONDS
) -> dict:
    """Freshness disclosure for the mirror snapshot (no silent staleness).

    Anti-Maya / Reflection of State: the UI must render Lakshmi's real status,
    so a missing or old ``written_at`` is disclosed, never hidden behind a
    plausible-looking last value.
    """
    written = payload.get("written_at") if isinstance(payload, dict) else None
    if not isinstance(written, (int, float)):
        return {"written_at": None, "age_seconds": None, "stale": True}
    age = max(0.0, (now if now is not None else time.time()) - float(written))
    return {"written_at": written, "age_seconds": round(age, 1), "stale": age > stale_after}


def _number(value: object) -> str:
    return f"{value:g}" if isinstance(value, (int, float)) else "?"


def explain_policy(policy: dict) -> str:
    """Plain-language sentence for one step-0 policy (explain-first).

    Built only from the declared enter/exit/direction/dwell/cooldown/version —
    no guarantees beyond the record, no Rego.
    """
    direction = policy.get("direction")
    enter = policy.get("enter")
    exit_ = policy.get("exit")
    metric = str(policy.get("metric", "value"))
    dwell = policy.get("min_dwell_windows", 1)
    cooldown = policy.get("cooldown_windows", 0)
    version = policy.get("version", "?")
    if direction == "below":
        text = (
            f"enters when {metric} falls below {_number(enter)}; "
            f"clears once it recovers above {_number(exit_)}"
        )
    elif direction == "above":
        text = (
            f"enters when {metric} rises above {_number(enter)}; "
            f"clears once it returns to {_number(exit_)} or less"
        )
    else:
        text = (
            f"watches {metric} between enter {_number(enter)} "
            f"and exit {_number(exit_)}"
        )
    if isinstance(dwell, int) and dwell > 1:
        text += f"; confirms after {dwell} consecutive windows"
    if isinstance(cooldown, int) and cooldown > 0:
        text += f"; {cooldown}-window cooldown before re-entry"
    return text + f"; observe only (v{version})"


def samma_zone(policy: dict) -> str:
    """Classify the current value against the hysteresis band (Middle Way).

    Returns ``enter`` (on the threshold side), ``band`` (holding inside the
    enter/exit gap), ``clear`` (recovered past exit), or ``unknown``.
    """
    value = policy.get("value")
    enter = policy.get("enter")
    exit_ = policy.get("exit")
    direction = policy.get("direction")
    if (
        not isinstance(value, (int, float))
        or not isinstance(enter, (int, float))
        or not isinstance(exit_, (int, float))
    ):
        return "unknown"
    if direction == "below":
        if value < enter:
            return "enter"
        if value > exit_:
            return "clear"
        return "band"
    if direction == "above":
        if value > enter:
            return "enter"
        if value <= exit_:
            return "clear"
        return "band"
    return "unknown"


def annotate_live(payload: dict, now: float | None = None) -> dict:
    """Attach freshness + per-policy explain/band zones to a mirror payload.

    Mutates and returns ``payload`` so the handler can stream it as-is; the
    policy snapshot the sampler wrote stays the source of the numbers.
    """
    if not isinstance(payload, dict):
        return payload
    payload.update(live_freshness(payload, now=now))
    meta = payload.get("meta")
    if isinstance(meta, dict):
        policies = meta.get("policies")
        if isinstance(policies, list):
            for policy in policies:
                if isinstance(policy, dict):
                    policy["explain"] = explain_policy(policy)
                    policy["samma_zone"] = samma_zone(policy)
    return payload


def retention_summary(reply: dict) -> dict:
    """Compact retention view for the dashboard.

    `telemetry.retention` is v9.1.5+; on older fleets the tool answers an
    error and the dashboard simply hides the line. Pure function so the
    summary shape is unit-testable without a WM link.
    """
    if not isinstance(reply, dict) or reply.get("status") != "success":
        reason = reply.get("_error") if isinstance(reply, dict) else "unexpected reply"
        return {"available": False, "error": str(reason)}
    inventory = reply.get("inventory", {})
    windows = inventory.get("windows", {})
    rollups = inventory.get("rollups", {})
    observations = inventory.get("observations", {})
    eligible = int(windows.get("eligible", 0)) + int(rollups.get("eligible", 0))
    return {
        "available": True,
        "prune_due": bool(reply.get("prune_due")),
        "eligible": eligible,
        "next_eligible_since": windows.get("next_eligible_since"),
        "windows": {
            "count": windows.get("count", 0),
            "oldest": windows.get("oldest_created"),
            "eligible": windows.get("eligible", 0),
        },
        "rollups": {
            "count": rollups.get("count", 0),
            "oldest": rollups.get("oldest_created"),
            "eligible": rollups.get("eligible", 0),
        },
        "observations": {"count": observations.get("count", 0), "managed": False},
        "basis": reply.get("basis"),
    }


def events_feed(reply: dict, limit: int) -> dict:
    """Shape the bus feed response with an explicit ok/error/empty distinction.

    Stoic card / no silent zeros: "no events" and "feed unreachable" must look
    different on the page.
    """
    if not isinstance(reply, dict) or "_error" in reply:
        reason = reply.get("_error") if isinstance(reply, dict) else "unexpected reply"
        return {"feed_ok": False, "error": str(reason), "count": 0, "events": []}
    events = [
        {
            "event_type": e.get("event_type"),
            "source": e.get("source"),
            "timestamp": e.get("timestamp"),
            "payload": e.get("payload"),
        }
        for e in reply.get("events", [])[:limit]
        if isinstance(e, dict)
        and e.get("event_type") in ("os_telemetry_threshold", "sandbox_observation")
    ]
    return {"feed_ok": True, "error": None, "count": len(events), "events": events}


def bridge_snapshot(
    state_dir: str, base: str, galaxy: str, timeout: float
) -> dict:
    """Read-only Yama bridge strip (Gnosis Portals: introspect every layer).

    Counts come from the sampler's last emitted window (mirror); feed
    reachability and the newest raw records are read from WM live, so an
    unreachable feed is visible instead of silently zero.
    """
    counts: dict[str, int | None] = {key: None for key in BRIDGE_METRICS}
    counts_ts: str | None = None
    try:
        with open(os.path.join(state_dir, "latest.json"), encoding="utf-8") as fh:
            mirror = json.load(fh)
        record = mirror.get("record") if isinstance(mirror, dict) else None
        if isinstance(record, dict):
            counts_ts = record.get("ts")
            bridge = record.get("bridge")
            if isinstance(bridge, dict):
                counts = {key: bridge.get(key, 0) for key in BRIDGE_METRICS}
    except (OSError, ValueError):
        pass

    recent: list[dict] = []
    bus_error: str | None = None
    tetragon_error: str | None = None

    reply = wm_tool(base, "bus.recent", {"limit": 50, "category": "harmony"}, timeout)
    if isinstance(reply, dict) and "_error" not in reply:
        for event in reply.get("events", []):
            if not isinstance(event, dict) or event.get("event_type") != "sandbox_observation":
                continue
            payload = event.get("payload") or {}
            kind = payload.get("kind", "sandbox_observation")
            recent.append(
                {
                    "ts": event.get("timestamp"),
                    "source": "bus",
                    "kind": kind,
                    "policy_id": (
                        "spawn.undeclared.v1"
                        if kind == "unconfined_spawn"
                        else "sandbox.degraded.v1"
                    ),
                }
            )
    else:
        bus_error = reply.get("_error") if isinstance(reply, dict) else "unexpected reply"

    reply = wm_tool(
        base,
        "memory.search",
        {"query": "tetragon.shadow_access", "galaxy": galaxy, "limit": 20},
        timeout,
    )
    if (
        isinstance(reply, dict)
        and "_error" not in reply
        and reply.get("status") == "success"
    ):
        for hit in reply.get("results", []):
            content = hit.get("content") if isinstance(hit, dict) else None
            if not isinstance(content, str):
                continue
            try:
                rec = json.loads(content)
            except ValueError:
                continue
            if (
                isinstance(rec, dict)
                and rec.get("kind") == "telemetry.observation"
                and rec.get("metric") == "tetragon.shadow_access"
            ):
                recent.append(
                    {
                        "ts": rec.get("ts"),
                        "source": "tetragon",
                        "kind": rec.get("state", "observed"),
                        "policy_id": rec.get("policy_id", "shadow.access.v1"),
                    }
                )
    else:
        tetragon_error = (
            reply.get("_error") if isinstance(reply, dict) else "unexpected reply"
        )

    recent = [r for r in recent if isinstance(r.get("ts"), str)]
    recent.sort(key=lambda r: str(r["ts"]), reverse=True)
    return {
        "counts": counts,
        "counts_ts": counts_ts,
        "feeds": {
            "bus_ok": bus_error is None,
            "tetragon_ok": tetragon_error is None,
        },
        "errors": {"bus": bus_error, "tetragon": tetragon_error},
        "recent": recent[:10],
    }


def _read_json_file(path: str | None) -> tuple[dict | None, str | None]:
    if not path:
        return None, "unconfigured"
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError as exc:
        return None, exc.strerror or str(exc)
    except ValueError as exc:
        return None, f"invalid json: {exc}"
    if not isinstance(data, dict):
        return None, "expected JSON object"
    return data, None


def _probe_kekkai_organs(models_dir: str | None) -> list[dict]:
    if not models_dir or not os.path.isdir(models_dir):
        return []
    found = []
    for organ_id, filename in KEKKAI_KNOWN_ORGANS:
        full = os.path.join(models_dir, filename)
        try:
            st = os.stat(full)
        except OSError:
            continue
        found.append(
            {
                "id": organ_id,
                "filename": filename,
                "size_mb": round(st.st_size / (1024 * 1024), 1),
            }
        )
    return found


def gnosis_portal_snapshot(
    state_dir: str,
    gate_telemetry_path: str | None = None,
    kekkai_stats_path: str | None = None,
    models_dir: str | None = None,
    now: float | None = None,
) -> dict:
    """Assemble read-only `gnosis.portal.v1` snapshot across Lakshmi, gate-lite, and Kekkai.

    Missing or unreadable mirrors are disclosed explicitly (`feed_ok: false`);
    no metric is ever fabricated.
    """
    now_ts = time.time() if now is None else now
    generated_at = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Lakshmi mirror
    latest_path = os.path.join(state_dir, "latest.json")
    raw_lakshmi, lakshmi_err = _read_json_file(latest_path)
    if raw_lakshmi is not None:
        annotated = annotate_live(raw_lakshmi, now=now_ts)
        snap = annotated.get("snapshot") if isinstance(annotated.get("snapshot"), dict) else {}
        meta = annotated.get("meta") if isinstance(annotated.get("meta"), dict) else {}
        lakshmi_block = {
            "feed_ok": True,
            "error": None,
            "stale": bool(annotated.get("stale", True)),
            "age_seconds": annotated.get("age_seconds"),
            "harmony_score": snap.get("harmony_score"),
            "dims": snap.get("dims") or {},
            "policies": meta.get("policies") or [],
            "actuation": meta.get("actuation"),
        }
    else:
        lakshmi_block = {
            "feed_ok": False,
            "error": lakshmi_err,
            "stale": True,
            "age_seconds": None,
            "harmony_score": None,
            "dims": {},
            "policies": [],
            "actuation": None,
        }

    # 2. Gate-lite telemetry mirror
    gate_path = GATE_TELEMETRY_DEFAULT if gate_telemetry_path is None else gate_telemetry_path
    raw_gate, gate_err = _read_json_file(gate_path)
    if raw_gate is not None:
        g_fresh = live_freshness(raw_gate, now=now_ts)
        gate_block = {
            "feed_ok": True,
            "error": None,
            "stale": bool(g_fresh.get("stale", True)),
            "age_seconds": g_fresh.get("age_seconds"),
            "schema": raw_gate.get("schema"),
            "gate_id": raw_gate.get("gate_id"),
            "gate_did": raw_gate.get("gate_did"),
            "policy_version": raw_gate.get("policy_version"),
            "receipt_spec": raw_gate.get("receipt_spec"),
            "runner": raw_gate.get("runner") if isinstance(raw_gate.get("runner"), dict) else {},
            "slots": raw_gate.get("slots") if isinstance(raw_gate.get("slots"), dict) else {},
            "counters": raw_gate.get("counters") if isinstance(raw_gate.get("counters"), dict) else {},
            "last_execution": raw_gate.get("last_execution"),
            "recent_denials": raw_gate.get("recent_denials") if isinstance(raw_gate.get("recent_denials"), list) else [],
            "karmic_effects": raw_gate.get("karmic_effects") if isinstance(raw_gate.get("karmic_effects"), dict) else {
                "debt_total": "0.0000",
                "last_effect_check": None,
                "recent_events": [],
                "quarantined_keys": {},
            },
        }
    else:
        gate_block = {
            "feed_ok": False,
            "error": gate_err,
            "stale": True,
            "age_seconds": None,
            "schema": None,
            "gate_id": None,
            "gate_did": None,
            "policy_version": None,
            "receipt_spec": None,
            "runner": {},
            "slots": {},
            "counters": {},
            "last_execution": None,
            "recent_denials": [],
            "karmic_effects": {
                "debt_total": "0.0000",
                "last_effect_check": None,
                "recent_events": [],
                "quarantined_keys": {},
            },
        }

    # 3. Kekkai neural+deterministic stats & local Safe-Rust organ inventory
    k_path = KEKKAI_STATS_DEFAULT if kekkai_stats_path is None else kekkai_stats_path
    m_dir = MODELS_DIR_DEFAULT if models_dir is None else models_dir
    raw_kekkai, kekkai_err = _read_json_file(k_path)
    organs = _probe_kekkai_organs(m_dir)
    if raw_kekkai is not None:
        k_fresh = live_freshness(raw_kekkai, now=now_ts)
        kekkai_block = {
            "feed_ok": True,
            "error": None,
            "stale": bool(k_fresh.get("stale", True)),
            "age_seconds": k_fresh.get("age_seconds"),
            "allow_count": raw_kekkai.get("allow_count"),
            "veto_count": raw_kekkai.get("veto_count"),
            "p50_ms": raw_kekkai.get("p50_ms"),
            "organs_installed": organs,
        }
    else:
        kekkai_block = {
            "feed_ok": False,
            "error": kekkai_err,
            "stale": True,
            "age_seconds": None,
            "allow_count": None,
            "veto_count": None,
            "p50_ms": None,
            "organs_installed": organs,
        }

    # 4. Flat summary aligned with wm3-tui `SidecarBusSnapshot`
    runner_info = gate_block["runner"]
    counters = gate_block["counters"]
    denies_total = (
        int(counters.get("exec_denied_pre_command") or 0)
        + int(counters.get("exec_denied_covert_egress") or 0)
    )
    stale_feeds = [
        name
        for name, blk in (
            ("lakshmi", lakshmi_block),
            ("gate_lite", gate_block),
            ("kekkai", kekkai_block),
        )
        if not blk["feed_ok"] or blk["stale"]
    ]
    return {
        "schema": GNOSIS_PORTAL_SCHEMA,
        "generated_at": generated_at,
        "lakshmi": lakshmi_block,
        "gate_lite": gate_block,
        "kekkai": kekkai_block,
        "sidecar_summary": {
            "harmony_score": lakshmi_block["harmony_score"],
            "sandbox_class": runner_info.get("sandbox_class"),
            "runner_profile_id": runner_info.get("profile_id"),
            "runner_profile_status": runner_info.get("profile_status"),
            "runner_digest": runner_info.get("executable_digest"),
            "pre_command_denies": denies_total if gate_block["feed_ok"] else None,
            "kekkai_organs_installed": [o["id"] for o in organs],
            "stale_feeds": stale_feeds,
        },
    }


def _probe_sangha_board(board_dir: str | None) -> dict:
    if not board_dir or not os.path.isdir(board_dir):
        return {"feed_ok": False, "recent_posts": 0, "active_claim_files": 0, "error": "board dir absent"}
    try:
        names = [
            entry.name
            for entry in os.scandir(board_dir)
            if entry.name.endswith(".md") and entry.is_file(follow_symlinks=False)
        ]
    except OSError as exc:
        return {"feed_ok": False, "recent_posts": 0, "active_claim_files": 0, "error": str(exc)}
    names.sort(reverse=True)
    recent = names[:25]
    claim_count = sum(1 for name in recent if "-claim-" in name)
    return {
        "feed_ok": True,
        "recent_posts": len(names),
        "active_claim_files": claim_count,
        "latest_post": recent[0] if recent else None,
        "error": None,
    }


def mandala_shell_snapshot(
    state_dir: str,
    gate_telemetry_path: str | None = None,
    kekkai_stats_path: str | None = None,
    models_dir: str | None = None,
    huginn_sock_path: str | None = None,
    board_dir: str | None = None,
    now: float | None = None,
) -> dict:
    """Unified read-only Mandala Shell snapshot (`mandala.shell.v1`) for IDE/OS/Browser cockpit."""
    gnosis = gnosis_portal_snapshot(
        state_dir,
        gate_telemetry_path=gate_telemetry_path,
        kekkai_stats_path=kekkai_stats_path,
        models_dir=models_dir,
        now=now,
    )
    sock = HUGINN_SOCK_DEFAULT if huginn_sock_path is None else huginn_sock_path
    huginn_online = bool(sock and os.path.exists(sock))
    kvm_rw = os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK)
    sangha = _probe_sangha_board(SANGHA_BOARD_DEFAULT if board_dir is None else board_dir)

    gl = gnosis["gate_lite"]
    kk = gnosis["kekkai"]
    lk = gnosis["lakshmi"]
    runner = gl.get("runner") or {}
    counters = gl.get("counters") or {}
    denies = int(counters.get("exec_denied_pre_command") or 0) + int(counters.get("exec_denied_covert_egress") or 0)

    wedges = [
        {
            "id": "os_harmony",
            "label": "OS Harmony",
            "plane": "OS / Lakshmi",
            "status": "ok" if lk["feed_ok"] and not lk["stale"] else "stale",
            "metric": f"{lk['harmony_score']:.2f}" if isinstance(lk["harmony_score"], (int, float)) else "–",
            "why": "Read-only 7-dim Harmony Vector (Gini CPU fairness, PSI responsiveness/stability, energy, dharma, karma debt).",
            "rollback_hint": "Notify-only by default; set WM_ACTUATION=0 to force Observe globally within one window.",
            "command": "python3 LAKSHMI/lakshmi.py --once --json",
        },
        {
            "id": "ide_confinement",
            "label": "IDE Sandbox",
            "plane": "IDE / Gate-Lite",
            "status": "ok" if gl["feed_ok"] and not gl["stale"] else "idle",
            "metric": str(runner.get("sandbox_class") or "standby"),
            "why": "Enforces 4-tier kernel confinement (pre_command VFS -> Landlock ABI 8 -> bwrap+Landlock -> Firecracker KVM).",
            "rollback_hint": "Use mandala-ctl kill <slot> (SIGTERM->SIGKILL) or exec --auto-rollback for Vishnu git rebirth.",
            "command": "mandala-ctl --auto-runner status",
        },
        {
            "id": "local_kekkai",
            "label": "Kekkai $0",
            "plane": "Local Brain / CUA",
            "status": "ok" if huginn_online else "standby",
            "metric": f"{kk['p50_ms']}ms" if isinstance(kk.get("p50_ms"), (int, float)) else ("live" if huginn_online else "idle"),
            "why": "Local Safe-Rust Huginn-3 pre-triage organ (<120ms @ max_new=4) advising on shell/browser intents under Closure 1.",
            "rollback_hint": "Advisory-only unless kekkai_enforce_veto=true; deterministic pre_command + Landlock cannot be overridden.",
            "command": "wm-huginn kekkai \"<command>\"",
        },
        {
            "id": "dual_provenance",
            "label": "CPR Dual",
            "plane": "Provenance / Continuity Receipt",
            "status": "ok" if gl["feed_ok"] else "ready",
            "metric": f"{denies} denies" if gl["feed_ok"] else "0.5 dual",
            "why": "Offline-verifiable Ed25519 Continuity Receipts (Python continuity-receipt 0.5.0); independent Rust continuity-receipt-verify ELF required for dual_verified=true (local TRUSTED bundle != SCITT log).",
            "rollback_hint": "Any Python/Rust disagreement fails closed as DISAGREEMENT; bundles remain immutable forensic evidence.",
            "command": "continuity-receipt-verify <bundle.json>",
        },
        {
            "id": "sangha_mesh",
            "label": "IndraNet",
            "plane": "Mesh / Sangha",
            "status": "ok" if sangha["feed_ok"] else "offline",
            "metric": f"{sangha['recent_posts']} posts" if sangha["feed_ok"] else "offline",
            "why": "Cooperative Occupied-Sign leases compile into Landlock --ro/--rw sets; cross-node jobs require 3-hop DelegationProof.",
            "rollback_hint": "Release or preempt leases cleanly via sangha release; revoke root DIDs on dial-out workers immediately.",
            "command": "sangha_bridge.compile_sangha_leases(...)",
        },
        {
            "id": "microvm_hard",
            "label": "Gate-Hard",
            "plane": "KVM / Firecracker",
            "status": "ok" if kvm_rw else "unavailable",
            "metric": "KVM RW" if kvm_rw else "no KVM",
            "why": "Hardware-isolated Firecracker 1.15.1 microVMs (~7ms snapshot restore) with cpuset & SMT isolation for untrusted code.",
            "rollback_hint": "Ephemeral copy-on-write rootfs/mem snapshots are discarded on exit; host kernel never shares workload memory.",
            "command": "MANDALAOS_SOVEREIGN/scripts/verify-firecracker-host.sh --json",
        },
    ]

    return {
        "schema": MANDALA_SHELL_SCHEMA,
        "generated_at": gnosis["generated_at"],
        "planes": {
            "os_lakshmi": {
                "feed_ok": lk["feed_ok"],
                "stale": lk["stale"],
                "harmony_score": lk["harmony_score"],
            },
            "ide_gate_lite": {
                "feed_ok": gl["feed_ok"],
                "stale": gl["stale"],
                "sandbox_class": runner.get("sandbox_class"),
                "denies": denies if gl["feed_ok"] else None,
            },
            "brain_kekkai": {
                "daemon_online": huginn_online,
                "stats_feed_ok": kk["feed_ok"],
                "p50_ms": kk.get("p50_ms"),
                "organs_installed": [o["id"] for o in (kk.get("organs_installed") or [])],
            },
            "mesh_sangha": sangha,
            "kvm_gate_hard": {"kvm_rw": kvm_rw},
        },
        "wedges": wedges,
        "gnosis": gnosis,
    }


def _ro_sqlite_connect(db_path: str) -> sqlite3.Connection | None:
    if not os.path.isfile(db_path):
        return None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error:
        return None


def _safe_json_loads(raw: object, default: object) -> object:
    if not isinstance(raw, str) or not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def xp_agents_snapshot(state_dir: str) -> dict:
    """Read-only projection of lakshmi-agent-sheet/1.1 rows from agent_sheets.db."""
    db_path = os.path.join(state_dir, "agent_sheets.db")
    con = _ro_sqlite_connect(db_path)
    if con is None:
        return {"schema": "lakshmi.agents.v1", "feed_ok": False, "count": 0, "agents": []}
    try:
        rows = con.execute("SELECT * FROM agent_sheets ORDER BY xp_total DESC, agent_id ASC").fetchall()
        agents = []
        for r in rows:
            agents.append(
                {
                    "schema": r["schema_version"],
                    "agent_id": r["agent_id"],
                    "peer_tier": r["peer_tier"],
                    "level": int(r["level"]),
                    "xp_total": int(r["xp_total"]),
                    "xp_next_level": int(r["xp_next_level"]),
                    "sphere_tier": int(r["sphere_tier"]),
                    "unlocked_nodes": _safe_json_loads(r["unlocked_nodes_json"], []),
                    "equipped_ap_nodes": _safe_json_loads(r["equipped_ap_nodes_json"], []),
                    "posture": r["posture"],
                    "ap": {
                        "base_max": int(r["ap_base_max"]),
                        "lakshmi_multiplier": float(r["ap_lakshmi_multiplier"]),
                        "posture_modifier": float(r["ap_posture_modifier"]),
                        "effective_max": int(r["ap_effective_max"]),
                        "used_session": int(r["ap_used_session"]),
                        "host_regime": r["host_regime"],
                    },
                    "stats": _safe_json_loads(r["stats_json"], {}),
                    "alignment": _safe_json_loads(r["alignment_json"], {}),
                    "streak": _safe_json_loads(r["streak_json"], {}),
                    "key_spheres_held": _safe_json_loads(r["key_spheres_json"], []),
                    "last_cpr_sha256": r["last_cpr_sha256"],
                    "last_demotion": _safe_json_loads(r["last_demotion_json"], None),
                    "updated_at": r["updated_at"],
                }
            )
        return {"schema": "lakshmi.agents.v1", "feed_ok": True, "count": len(agents), "agents": agents}
    except sqlite3.Error as exc:
        return {"schema": "lakshmi.agents.v1", "feed_ok": False, "error": str(exc), "count": 0, "agents": []}
    finally:
        con.close()


def xp_sphere_grid_snapshot(state_dir: str) -> dict:
    """Read-only projection of sphere_grid_v1.json topology."""
    grid_path = os.path.join(state_dir, "sphere_grid_v1.json")
    try:
        with open(grid_path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("sphere_grid_v1.json root is not an object")
        data["feed_ok"] = True
        return data
    except (OSError, ValueError) as exc:
        return {
            "schema": "lakshmi-sphere-grid/1.0",
            "feed_ok": False,
            "error": str(exc),
            "tiers": [],
            "constellations": [],
            "nodes": [],
        }


def xp_novelty_queue_snapshot(state_dir: str, limit: int = 50, lane: str | None = None) -> dict:
    """Read-only projection of shadow observations and pattern priors from pattern_ledger.db."""
    db_path = os.path.join(state_dir, "pattern_ledger.db")
    con = _ro_sqlite_connect(db_path)
    if con is None:
        return {"schema": "lakshmi.novelty_queue.v1", "feed_ok": False, "count": 0, "pattern_count": 0, "items": []}
    try:
        pat_count = int(con.execute("SELECT COUNT(*) FROM patterns").fetchone()[0])
        if lane in ("green", "amber", "red"):
            rows = con.execute(
                "SELECT * FROM shadow_observations WHERE lane = ? ORDER BY id DESC LIMIT ?",
                (lane, limit),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM shadow_observations ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        items = [dict(r) for r in rows]
        return {
            "schema": "lakshmi.novelty_queue.v1",
            "feed_ok": True,
            "count": len(items),
            "pattern_count": pat_count,
            "items": items,
        }
    except sqlite3.Error as exc:
        return {
            "schema": "lakshmi.novelty_queue.v1",
            "feed_ok": False,
            "error": str(exc),
            "count": 0,
            "pattern_count": 0,
            "items": [],
        }
    finally:
        con.close()


def xp_key_spheres_snapshot(state_dir: str) -> dict:
    """Read-only projection of active/minted Key Spheres (MandalaPass) from agent_sheets.db."""
    db_path = os.path.join(state_dir, "agent_sheets.db")
    con = _ro_sqlite_connect(db_path)
    if con is None:
        return {"schema": "lakshmi.key_spheres.v1", "feed_ok": False, "count": 0, "key_spheres": []}
    try:
        rows = con.execute("SELECT * FROM key_spheres ORDER BY created_at DESC").fetchall()
        spheres = []
        for r in rows:
            d = dict(r)
            d["allowed_operations"] = _safe_json_loads(d.pop("allowed_operations_json", "[]"), [])
            d["net_allowlist"] = _safe_json_loads(d.pop("net_allowlist_json", "[]"), [])
            spheres.append(d)
        return {"schema": "lakshmi.key_spheres.v1", "feed_ok": True, "count": len(spheres), "key_spheres": spheres}
    except sqlite3.Error as exc:
        return {"schema": "lakshmi.key_spheres.v1", "feed_ok": False, "error": str(exc), "count": 0, "key_spheres": []}
    finally:
        con.close()


def _loom_unavailable(reason: str) -> dict:
    return {
        "schema": "wm-open-loops/1.0",
        "available": False,
        "read_only": True,
        "mirror": "lakshmi",
        "items": [],
        "aci": {"status": "uninit"},
        "error": str(reason)[:240],
    }


def _parse_bool_query(query: dict[str, list[str]], name: str) -> bool:
    if name not in query or not query[name]:
        return False
    raw = query[name][0].strip().lower()
    return raw in ("1", "true")


def _load_loom_reader(engine_path: str) -> Callable[..., dict]:
    spec = importlib.util.spec_from_file_location("_lakshmi_wm_xp_engine", engine_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load spec from {engine_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    reader = getattr(module, "read_open_loops", None)
    if not callable(reader):
        raise AttributeError("read_open_loops not found in engine.py")
    return reader


def _call_loom_reader(
    reader: Callable[..., dict],
    include_all: bool = False,
    include_stars: bool = False,
) -> dict:
    try:
        sig = inspect.signature(reader)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, object] = {}
        if accepts_var_kw or "include_all" in params:
            kwargs["include_all"] = bool(include_all)
        if accepts_var_kw or "include_stars" in params:
            kwargs["include_stars"] = bool(include_stars)
        snap = reader(**kwargs)
    except Exception as exc:  # noqa: BLE001 — fail-soft read-only mirror
        return _loom_unavailable(f"{type(exc).__name__}: {exc}")
    if not isinstance(snap, dict):
        return _loom_unavailable("read_open_loops returned non-dict")
    out = dict(snap)
    out["read_only"] = True
    out["mirror"] = "lakshmi"
    return out


def loom_mirror_snapshot(
    include_all: bool = False,
    include_stars: bool = False,
    xp_mcp_dir: str | None = None,
) -> dict:
    """Strictly read-only mirror of wm-xp-mcp read_open_loops().

    Loads engine.py via importlib.util.spec_from_file_location without mutating
    sys.path or polluting sys.modules['engine']. Degrades gracefully on any error.
    """
    if xp_mcp_dir is not None:
        target_dir = xp_mcp_dir
    else:
        target_dir = os.environ.get("WM_XP_MCP_DIR") or XP_MCP_DIR_DEFAULT
    if not target_dir:
        return _loom_unavailable("WM_XP_MCP_DIR is empty")
    engine_path = os.path.join(os.path.expanduser(target_dir), "engine.py")
    if not os.path.isfile(engine_path):
        return _loom_unavailable(f"engine.py not found in {target_dir}")
    try:
        reader = _load_loom_reader(engine_path)
    except Exception as exc:  # noqa: BLE001 — fail-soft read-only mirror
        return _loom_unavailable(f"{type(exc).__name__}: {exc}")
    return _call_loom_reader(reader, include_all=include_all, include_stars=include_stars)


def build_api(
    state_dir: str,
    wm: str,
    galaxy_wm: str,
    galaxy: str,
    wm_timeout: float,
    gate_telemetry: str | None = None,
    kekkai_stats: str | None = None,
    models_dir: str | None = None,
    huginn_sock: str | None = None,
    board_dir: str | None = None,
    loom_reader: Callable[..., dict] | None = None,
    xp_mcp_dir: str | None = None,
) -> dict:
    class Handler(BaseHTTPRequestHandler):
        server_version = "lakshmi-dashboard/0.1"

        def log_message(self, fmt: str, *args: object) -> None:  # quiet by default
            pass

        def _json(self, payload: object, code: int = 200) -> None:
            body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _file(self, path: str, content_type: str) -> None:
            try:
                with open(path, "rb") as fh:
                    body = fh.read()
            except OSError:
                self._json({"error": "not found"}, 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 — http.server API
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query, keep_blank_values=True)
            if parsed.path.startswith("/api/"):
                try:
                    for name in ("hours", "limit"):
                        if name not in query:
                            continue
                        if len(query[name]) != 1:
                            raise ValueError(f"{name} must occur once")
                        raw = query[name][0]
                        if name == "hours":
                            value = float(raw)
                            if not math.isfinite(value) or not 0 < value <= 8760:
                                raise ValueError("hours must be finite and in (0, 8760]")
                        else:
                            value = int(raw)
                            if not 1 <= value <= 1000:
                                raise ValueError("limit must be an integer in [1, 1000]")
                except (ValueError, OverflowError) as error:
                    self._json({"error": str(error)}, 400)
                    return
            if parsed.path in ("/", "/index.html"):
                page = os.path.join(os.path.dirname(os.path.abspath(__file__)), PAGE_NAME)
                self._file(page, "text/html; charset=utf-8")
                return
            if parsed.path in ("/mandala", "/mandala.html"):
                page = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mandala.html")
                self._file(page, "text/html; charset=utf-8")
                return
            if parsed.path in ("/shell", "/shell.html"):
                page = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shell.html")
                self._file(page, "text/html; charset=utf-8")
                return
            if parsed.path == "/api/live":
                latest = os.path.join(state_dir, "latest.json")
                try:
                    with open(latest, encoding="utf-8") as fh:
                        self._json(annotate_live(json.load(fh)))
                except (OSError, ValueError):
                    self._json({"error": "no mirror yet", "state_dir": state_dir}, 404)
                return
            if parsed.path == "/api/history":
                hours = float(query.get("hours", ["6"])[0])
                limit = int(query.get("limit", ["360"])[0])
                local = load_mirror_history(state_dir, hours, limit)
                remote, error = galaxy_history(
                    galaxy_wm, query.get("galaxy", [galaxy])[0], limit, wm_timeout
                )
                rows = merge_history(local, remote, limit)
                self._json(
                    {
                        "count": len(rows),
                        "source": {"mirror": len(local), "galaxy": len(remote)},
                        "galaxy_error": error,
                        "windows": rows,
                    }
                )
                return
            if parsed.path == "/api/rollups":
                hours = float(query.get("hours", ["168"])[0])
                limit = int(query.get("limit", ["200"])[0])
                rows, error = galaxy_rollups(
                    galaxy_wm, query.get("galaxy", [galaxy])[0], hours, limit, wm_timeout
                )
                self._json({"count": len(rows), "galaxy_error": error, "windows": rows})
                return
            if parsed.path == "/api/observations":
                limit = int(query.get("limit", ["100"])[0])
                local = load_mirror_observations(state_dir, limit)
                remote, error = galaxy_observations(
                    galaxy_wm, query.get("galaxy", [galaxy])[0], limit, wm_timeout
                )
                rows = merge_observations(local, remote, limit)
                self._json(
                    {
                        "count": len(rows),
                        "source": {"mirror": len(local), "galaxy": len(remote)},
                        "galaxy_error": error,
                        "observations": rows,
                    }
                )
                return
            if parsed.path == "/api/retention":
                reply = wm_tool(galaxy_wm, "telemetry.retention", {}, wm_timeout)
                self._json(retention_summary(reply))
                return
            if parsed.path == "/api/events":
                limit = int(query.get("limit", ["50"])[0])
                reply = wm_tool(
                    galaxy_wm, "bus.recent", {"limit": limit, "category": "harmony"}, wm_timeout
                )
                self._json(events_feed(reply, limit))
                return
            if parsed.path == "/api/bridge":
                self._json(
                    bridge_snapshot(
                        state_dir,
                        galaxy_wm,
                        query.get("galaxy", [galaxy])[0],
                        wm_timeout,
                    )
                )
                return
            if parsed.path == "/api/gnosis":
                self._json(
                    gnosis_portal_snapshot(
                        state_dir,
                        gate_telemetry_path=gate_telemetry,
                        kekkai_stats_path=kekkai_stats,
                        models_dir=models_dir,
                    )
                )
                return
            if parsed.path == "/api/shell":
                self._json(
                    mandala_shell_snapshot(
                        state_dir,
                        gate_telemetry_path=gate_telemetry,
                        kekkai_stats_path=kekkai_stats,
                        models_dir=models_dir,
                        huginn_sock_path=huginn_sock,
                        board_dir=board_dir,
                    )
                )
                return
            if parsed.path == "/api/agents":
                self._json(xp_agents_snapshot(state_dir))
                return
            if parsed.path == "/api/sphere-grid":
                self._json(xp_sphere_grid_snapshot(state_dir))
                return
            if parsed.path == "/api/novelty-queue":
                limit = int(query.get("limit", ["50"])[0])
                lane = query.get("lane", [None])[0]
                self._json(xp_novelty_queue_snapshot(state_dir, limit=limit, lane=lane))
                return
            if parsed.path == "/api/key-spheres":
                self._json(xp_key_spheres_snapshot(state_dir))
                return
            if parsed.path == "/api/loom":
                include_all = _parse_bool_query(query, "include_all")
                include_stars = _parse_bool_query(query, "include_stars")
                if loom_reader is not None:
                    self._json(
                        _call_loom_reader(
                            loom_reader,
                            include_all=include_all,
                            include_stars=include_stars,
                        )
                    )
                else:
                    self._json(
                        loom_mirror_snapshot(
                            include_all=include_all,
                            include_stars=include_stars,
                            xp_mcp_dir=xp_mcp_dir,
                        )
                    )
                return
            if parsed.path == "/api/healthz":
                self._json({"server": "ok", "wm": wm_alive(wm)})
                return
            self._json({"error": "not found"}, 404)

    return Handler


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Lakshmi dashboard (stdlib, read-only)")
    ap.add_argument("--bind", default="127.0.0.1", help="bind address (default loopback)")
    ap.add_argument("--port", type=int, default=3109, help="port (default 3109)")
    ap.add_argument("--state-dir", default=STATE_DEFAULT, help="mirror directory written by lakshmi.py --emit")
    ap.add_argument("--wm", default="http://127.0.0.1:18790", help="WM MCP endpoint for bus events")
    ap.add_argument(
        "--galaxy-wm",
        default=None,
        help="WM MCP endpoint hosting the telemetry galaxy + threshold events (default: --wm)",
    )
    ap.add_argument("--galaxy", default="telemetry", help="telemetry galaxy name")
    ap.add_argument("--wm-timeout", type=float, default=2.5, help="WM request timeout (seconds)")
    ap.add_argument(
        "--gate-telemetry",
        default=GATE_TELEMETRY_DEFAULT,
        help="read-only gate-lite gnosis telemetry JSON mirror",
    )
    ap.add_argument(
        "--kekkai-stats",
        default=KEKKAI_STATS_DEFAULT,
        help="optional read-only Kekkai neural gate stats JSON mirror",
    )
    ap.add_argument(
        "--models-dir",
        default=MODELS_DIR_DEFAULT,
        help="directory probed read-only for installed local Kekkai .tm7b organs",
    )
    return ap.parse_args(argv)



def main() -> int:
    args = parse_args(sys.argv[1:])
    galaxy_wm = args.galaxy_wm or args.wm
    server = ThreadingHTTPServer(
        (args.bind, args.port),
        build_api(
            args.state_dir,
            args.wm,
            galaxy_wm,
            args.galaxy,
            args.wm_timeout,
            gate_telemetry=args.gate_telemetry,
            kekkai_stats=args.kekkai_stats,
            models_dir=args.models_dir,
        ),
    )
    print(
        f"lakshmi-dashboard on http://{args.bind}:{args.port} "
        f"(state {args.state_dir}, wm {args.wm}, galaxy-wm {galaxy_wm}, galaxy {args.galaxy})",
        file=sys.stderr,
    )
    server.serve_forever()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
