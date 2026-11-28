"""CLI-first Lakshmi homeostatic automation gate (`mandala.homeostat.v1`).

Reads Lakshmi's local mirror (`~/.local/share/lakshmi/latest.json`) read-only
and derives deterministic execution budgets (recommended runner tier, worker
concurrency, background burst permission, and neural Kekkai mode) so AI agents
and CLI automation honor machine homeostasis without any GUI.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

HOMEOSTAT_SCHEMA = "mandala.homeostat.v1"
DEFAULT_LAKSHMI_DIR = Path(os.environ.get("MANDALA_LAKSHMI_DIR", str(Path.home() / ".local" / "share" / "lakshmi")))
LIVE_STALE_SECONDS = 90.0


def actuation_armed() -> bool:
    """Honor global `WM_ACTUATION=0` kill switch (ACTUATION_HYSTERESIS_2026-09-13.md)."""
    raw = (os.environ.get("WM_ACTUATION") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def evaluate_homeostat(
    lakshmi_dir: str | Path | None = None,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Compute a deterministic CLI execution budget from Lakshmi's Harmony Vector."""
    base = Path(lakshmi_dir).expanduser() if lakshmi_dir is not None else DEFAULT_LAKSHMI_DIR
    latest = base / "latest.json"
    armed = actuation_armed()
    now_ts = time.time() if now is None else float(now)

    if not latest.is_file():
        return {
            "schema": HOMEOSTAT_SCHEMA,
            "feed_ok": False,
            "stale": True,
            "age_seconds": None,
            "wm_actuation_armed": armed,
            "regime": "unknown",
            "harmony_score": None,
            "dims": {},
            "budget": {
                "recommended_runner": "landlock-wm-direct-v1",
                "recommended_concurrency": 2,
                "allow_background_burst": True,
                "kekkai_mode": "advisory",
                "shed_load": False,
            },
            "reason": "Lakshmi mirror absent; using safe neutral defaults",
        }

    try:
        payload = json.loads(latest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {
            "schema": HOMEOSTAT_SCHEMA,
            "feed_ok": False,
            "stale": True,
            "age_seconds": None,
            "wm_actuation_armed": armed,
            "regime": "unknown",
            "harmony_score": None,
            "dims": {},
            "budget": {
                "recommended_runner": "landlock-wm-direct-v1",
                "recommended_concurrency": 2,
                "allow_background_burst": True,
                "kekkai_mode": "advisory",
                "shed_load": False,
            },
            "reason": f"Lakshmi mirror unreadable: {exc}",
        }

    written_at = payload.get("written_at")
    age_s = round(max(0.0, now_ts - float(written_at)), 1) if isinstance(written_at, (int, float)) else None
    stale = True if age_s is None else age_s > LIVE_STALE_SECONDS
    snap = payload.get("snapshot") if isinstance(payload.get("snapshot"), dict) else {}
    harmony = snap.get("harmony_score")
    raw_dims = snap.get("dims") if isinstance(snap.get("dims"), dict) else {}
    dims = {
        k: (v.get("score") if isinstance(v, dict) else v)
        for k, v in raw_dims.items()
        if isinstance(v, (dict, int, float))
    }

    resp = dims.get("responsiveness")
    stab = dims.get("stability")
    energy = dims.get("energy")

    if stale or not isinstance(harmony, (int, float)):
        regime = "unknown"
        reason = "Lakshmi mirror is stale or missing harmony_score; falling back to neutral defaults"
        budget = {
            "recommended_runner": "landlock-wm-direct-v1",
            "recommended_concurrency": 2,
            "allow_background_burst": True,
            "kekkai_mode": "advisory",
            "shed_load": False,
        }
    elif harmony < 0.45 or (isinstance(stab, (int, float)) and stab < 0.60):
        regime = "critical"
        reason = f"critical homeostasis (harmony={harmony:.3f}, stability={stab}); shedding non-essential bursts"
        budget = {
            "recommended_runner": "landlock-wm-direct-v1",
            "recommended_concurrency": 1,
            "allow_background_burst": False,
            "kekkai_mode": "deterministic_only",
            "shed_load": armed,
        }
    elif (
        harmony < 0.70
        or (isinstance(resp, (int, float)) and resp < 0.40)
        or (isinstance(energy, (int, float)) and energy < 0.60)
    ):
        regime = "conserve"
        reason = f"conserve regime (harmony={harmony:.3f}, resp={resp}, energy={energy}); favoring low-energy Landlock tier"
        budget = {
            "recommended_runner": "landlock-wm-direct-v1",
            "recommended_concurrency": 2,
            "allow_background_burst": False,
            "kekkai_mode": "deterministic_only",
            "shed_load": False,
        }
    else:
        regime = "optimal"
        reason = f"optimal homeostasis (harmony={harmony:.3f}); full 4-tier execution + advisory Kekkai available"
        budget = {
            "recommended_runner": "bwrap-landlock-v1",
            "recommended_concurrency": 4,
            "allow_background_burst": True,
            "kekkai_mode": "advisory",
            "shed_load": False,
        }

    if not armed:
        budget["shed_load"] = False

    return {
        "schema": HOMEOSTAT_SCHEMA,
        "feed_ok": True,
        "stale": stale,
        "age_seconds": age_s,
        "wm_actuation_armed": armed,
        "regime": regime,
        "harmony_score": round(float(harmony), 4) if isinstance(harmony, (int, float)) else None,
        "dims": dims,
        "budget": budget,
        "reason": reason,
    }
