"""CLI-first Lakshmi homeostatic automation gate (`mandala.homeostat.v1`).

Reads Lakshmi's local mirror (`~/.local/share/lakshmi/latest.json`) read-only
and derives deterministic execution budgets (recommended runner tier, worker
concurrency, background burst permission, and neural Kekkai mode) so AI agents
and CLI automation honor machine homeostasis without any GUI.
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

HOMEOSTAT_SCHEMA = "mandala.homeostat.v1"
DEFAULT_LAKSHMI_DIR = Path(os.environ.get("MANDALA_LAKSHMI_DIR", str(Path.home() / ".local" / "share" / "lakshmi")))
LIVE_STALE_SECONDS = 90.0
AP_MULTIPLIERS: dict[str, float] = {
    "optimal": 1.0,
    "conserve": 0.6,
    "critical": 0.3,
    "unknown": 0.5,
}

RUNNER_REL_MAP: dict[str, str] = {
    "bwrap-landlock-v1": "runners/bwrap-landlock-v1/mandala-sandbox-bwrap-landlock",
    "landlock-wm-v1": "runners/landlock-wm-v1/mandala-sandbox-landlock",
    "bwrap-v1": "runners/bwrap-v1/mandala-sandbox",
    "firecracker-snap-v1": "runners/firecracker-snap-v1/mandala-sandbox-firecracker",
    "podman-v1": "runners/podman-v1/mandala-sandbox-podman",
}


def resolve_runner_executable(runner_id: str, gate_lite_root: Path) -> str | None:
    """Resolve a Mandala runner profile ID to an existing executable path on disk."""
    if runner_id == "landlock-wm-direct-v1":
        sb = shutil.which("wm-sandbox") or str(Path.home() / ".local" / "bin" / "wm-sandbox")
        return sb if Path(sb).is_file() and os.access(sb, os.X_OK) else None
    rel = RUNNER_REL_MAP.get(runner_id)
    if not rel:
        return None
    cand = (gate_lite_root / rel).resolve()
    if not (cand.is_file() and os.access(cand, os.X_OK)):
        return None
    if runner_id == "bwrap-landlock-v1":
        if not (shutil.which("bwrap") and resolve_runner_executable("landlock-wm-direct-v1", gate_lite_root)):
            return None
    elif runner_id == "bwrap-v1":
        if not shutil.which("bwrap"):
            return None
    elif runner_id == "firecracker-snap-v1":
        snap_dir = Path(
            os.environ.get("MANDALA_FC_SNAPSHOT_DIR")
            or (Path.home() / ".local" / "share" / "mandala" / "fc-snapshots" / "minimal-v1")
        )
        if not (
            shutil.which("firecracker")
            and os.access("/dev/kvm", os.R_OK | os.W_OK)
            and all((snap_dir / n).is_file() for n in ("kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap"))
        ):
            return None
    return str(cand)


def kvm_readiness(gate_lite_root: Path) -> dict[str, Any]:
    """Inspect bare-metal Firecracker KVM + snapshot + optional drive readiness."""
    snap_dir = Path(
        os.environ.get("MANDALA_FC_SNAPSHOT_DIR")
        or (Path.home() / ".local" / "share" / "mandala" / "fc-snapshots" / "minimal-v1")
    )
    wrapper = (gate_lite_root / RUNNER_REL_MAP["firecracker-snap-v1"]).resolve()
    missing: list[str] = []
    fc_bin = os.environ.get("MANDALA_FC_BIN") or shutil.which("firecracker")
    if not (fc_bin and Path(fc_bin).is_file() and os.access(fc_bin, os.X_OK)):
        missing.append("firecracker_binary")
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        missing.append("/dev/kvm_rw")
    if not (wrapper.is_file() and os.access(wrapper, os.X_OK)):
        missing.append("mandala-sandbox-firecracker")
    for art in ("kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap"):
        if not (snap_dir / art).is_file():
            missing.append(f"snapshot:{art}")
    return {
        "ready": len(missing) == 0,
        "missing": missing,
        "snapshot_dir": str(snap_dir),
        "virtio_blk_ready": (snap_dir / "ws_template.ext4").is_file(),
        "toolchain_ro_ready": (snap_dir / "toolchain.ext4").is_file(),
    }


def select_homeostatic_route(
    homeostat: dict[str, Any],
    *,
    gate_lite_root: Path,
    prefer_kvm: bool = False,
    require_kvm: bool = False,
    fallback_runner_path: str | None = None,
    fallback_runner_id: str | None = None,
) -> dict[str, Any]:
    """Select the concrete runner path and Kekkai policy from a Lakshmi homeostat snapshot."""
    regime = str(homeostat.get("regime") or "unknown")
    budget = homeostat.get("budget") or {}
    rec_id = str(budget.get("recommended_runner") or "landlock-wm-direct-v1")
    kekkai_mode = str(budget.get("kekkai_mode") or "advisory")
    shed_load = bool(budget.get("shed_load"))

    if require_kvm:
        kr = kvm_readiness(gate_lite_root)
        fc_path = resolve_runner_executable("firecracker-snap-v1", gate_lite_root) if kr["ready"] else None
        if fc_path:
            return {
                "regime": regime,
                "selected_runner": "firecracker-snap-v1",
                "runner_path": fc_path,
                "kekkai_mode": kekkai_mode,
                "shed_load": shed_load,
                "recommended_concurrency": int(budget.get("recommended_concurrency") or 2),
                "routed_by": "require_kvm",
                "kvm_readiness": kr,
                "reason": "hard KVM isolation enforced (--require-kvm)",
            }
        return {
            "regime": regime,
            "selected_runner": None,
            "runner_path": None,
            "kekkai_mode": kekkai_mode,
            "shed_load": shed_load,
            "recommended_concurrency": 0,
            "routed_by": "require_kvm_failed",
            "kvm_readiness": kr,
            "reason": f"KVM required (--require-kvm) but unavailable: {', '.join(kr['missing'])}",
        }

    candidates: list[str] = []
    if prefer_kvm and regime == "optimal":
        candidates.append("firecracker-snap-v1")
    if homeostat.get("feed_ok") and not homeostat.get("stale"):
        candidates.append(rec_id)
    for default_tier in ("landlock-wm-direct-v1", "bwrap-landlock-v1", "bwrap-v1"):
        if default_tier not in candidates:
            candidates.append(default_tier)

    for idx, cid in enumerate(candidates):
        path = resolve_runner_executable(cid, gate_lite_root)
        if path:
            routed_by = "homeostat" if (idx == 0 and homeostat.get("feed_ok") and not homeostat.get("stale")) else "fallback"
            return {
                "regime": regime,
                "selected_runner": cid,
                "runner_path": path,
                "kekkai_mode": kekkai_mode,
                "shed_load": shed_load,
                "recommended_concurrency": int(budget.get("recommended_concurrency") or 2),
                "routed_by": routed_by,
                "reason": homeostat.get("reason"),
            }

    return {
        "regime": regime,
        "selected_runner": fallback_runner_id,
        "runner_path": fallback_runner_path,
        "kekkai_mode": kekkai_mode,
        "shed_load": shed_load,
        "recommended_concurrency": int(budget.get("recommended_concurrency") or 2),
        "routed_by": "fallback",
        "reason": "no homeostatic candidate executable available; using fallback",
    }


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
                "ap_multiplier": AP_MULTIPLIERS["unknown"],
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
                "ap_multiplier": AP_MULTIPLIERS["unknown"],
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
    budget["ap_multiplier"] = AP_MULTIPLIERS.get(regime, AP_MULTIPLIERS["unknown"])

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
