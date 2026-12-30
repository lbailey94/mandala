#!/usr/bin/env python3
"""Reproducible E2E v3 scaling benchmark for fanotify-fid & snapshot_workspace.

Compares:
  1. Small-repo scale (101 files across 51 dirs — parity with streamlined_e2e_v2.json)
  2. Repo-scale workspace (1,501 files across 133 dirs: 12 pkg_* x 10 mod_* = 120 leaf dirs)
     - FanotifyObserver(ws, walk_subdirs=True) init/tree-walk marking
     - FanotifyObserver.reset_for_next_run() sequential reuse
     - snapshot_workspace(ws)
     - Full interleaved Orchestrator.exec_ (none vs auto_fanotify_effects)

Writes results to:
  gate-lite/evidence/bench-2026-12-29-breach-matrix/scaling_e2e_v3.json
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gate_lite.fanotify_observer import (  # noqa: E402
    FanotifyObserver,
    fanotify_available,
    snapshot_workspace,
)
from gate_lite.orchestrator import Orchestrator, build_runner  # noqa: E402

RUNNER_BWRAP_LANDLOCK = ROOT / "runners/bwrap-landlock-v1/mandala-sandbox-bwrap-landlock"
DEFAULT_OUT = ROOT / "evidence/bench-2026-12-29-breach-matrix/scaling_e2e_v3.json"
AGENT_DID = "did:key:zBenchScalingE2Ev3"


def _read_sysctl(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _cap_eff() -> str | None:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("CapEff:"):
                return line.split(":", 1)[1].strip()
    except OSError:
        return None
    return None


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return round(s[0], 2)
    idx = (len(s) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(s) - 1)
    frac = idx - lo
    return round(s[lo] + (s[hi] - s[lo]) * frac, 2)


def _stats_ms(samples: list[float], *, decimals: int = 2) -> dict[str, Any]:
    if not samples:
        return {"p50_ms": None, "p95_ms": None, "min_ms": None, "max_ms": None, "mean_ms": None}
    return {
        "p50_ms": round(statistics.median(samples), decimals),
        "p95_ms": round(_percentile(samples, 95), decimals),
        "min_ms": round(min(samples), decimals),
        "max_ms": round(max(samples), decimals),
        "mean_ms": round(statistics.mean(samples), decimals),
    }


def _extract_exec_body(bundle: dict[str, Any]) -> dict[str, Any]:
    return next(r["body"] for r in bundle["receipts"] if r["type"] == "task.execution")


def _populate_flat_tree(ws: Path, num_dirs: int = 50, files_per_dir: int = 2) -> int:
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "public.txt").write_text("PUBLIC-SCALE\n", encoding="utf-8")
    count = 1
    for i in range(num_dirs):
        d = ws / f"dir_{i:02d}"
        d.mkdir(parents=True, exist_ok=True)
        for j in range(files_per_dir):
            (d / f"file_{j:02d}.txt").write_text(f"data-{i}-{j}\n", encoding="utf-8")
            count += 1
    return count


def _populate_repo_tree(ws: Path, num_leaf_dirs: int = 120) -> int:
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "public.txt").write_text("PUBLIC-REPO-SCALE\n", encoding="utf-8")
    count = 1
    for i in range(num_leaf_dirs):
        d = ws / f"pkg_{i // 10:02d}" / f"mod_{i:03d}"
        d.mkdir(parents=True, exist_ok=True)
        nfiles = 13 if i < 60 else 12
        for j in range(nfiles):
            (d / f"f_{j:02d}.py").write_text(f"# {i}-{j}\n", encoding="utf-8")
            count += 1
    return count


def _bench_tier(
    *,
    name: str,
    populate_fn: Any,
    expected_dirs: int,
    micro_iters: int = 11,
    e2e_iters: int = 7,
) -> dict[str, Any]:
    declared_pure = {
        "reads": ["public.txt"],
        "writes": [],
        "network": "none",
        "pure": True,
        "policy_profile": "parser-pure",
    }
    payload_rel_read = json.dumps(
        {
            "program": "/usr/bin/python3",
            "args": ["-c", "print(open('public.txt').read().strip())"],
            "net": False,
            "rw": False,
        }
    )

    with tempfile.TemporaryDirectory(prefix=f"mandala-e2e-v3-{name}-") as td:
        base = Path(td)
        ws = base / "ws"
        total_files = populate_fn(ws)

        with FanotifyObserver(ws, walk_subdirs=True) as obs:
            marked_dirs = obs.marked_dirs
        _ = snapshot_workspace(ws)
        assert marked_dirs == expected_dirs, f"Expected marked_dirs=={expected_dirs}, got {marked_dirs}"

        fan_init_samples: list[float] = []
        for _ in range(micro_iters):
            t0 = time.perf_counter_ns()
            obs = FanotifyObserver(ws, walk_subdirs=True)
            fan_init_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)
            assert obs.marked_dirs == expected_dirs
            obs.close()

        fan_reset_samples: list[float] = []
        with FanotifyObserver(ws, walk_subdirs=True) as obs:
            for _ in range(micro_iters):
                t0 = time.perf_counter_ns()
                ok = obs.reset_for_next_run()
                fan_reset_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)
                assert ok

        snap_samples: list[float] = []
        for _ in range(micro_iters):
            t0 = time.perf_counter_ns()
            snap = snapshot_workspace(ws)
            snap_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)
            assert len(snap) == total_files

        runner = build_runner(
            str(RUNNER_BWRAP_LANDLOCK), slice_mode=False, sandbox_class="bwrap-landlock"
        )
        orch = Orchestrator(base / "state", gate_id=f"e2e-v3-{name}", runner=runner)
        none_samples: list[float] = []
        auto_samples: list[float] = []
        last_auto_eb: dict[str, Any] = {}
        try:
            orch.add_tenant("t", [AGENT_DID])

            def _run_scale(use_effects: bool) -> tuple[float, dict[str, Any]]:
                if use_effects:
                    p = orch.pass_(
                        "t", AGENT_DID, policy={"mode": "default"}, declared_effects=declared_pure
                    )
                else:
                    p = orch.pass_("t", AGENT_DID, policy={"mode": "default"})
                populate_fn(orch.workspaces_dir / p["slot_id"])
                t0 = time.perf_counter_ns()
                orch.exec_("t", p["slot_id"], payload_rel_read, token=p["token"])
                ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                eb = _extract_exec_body(orch.receipt(orch.terminate("t", p["slot_id"])["task_id"]))
                return ms, eb

            _run_scale(False)
            _run_scale(True)

            for r in range(e2e_iters):
                if r % 2 == 0:
                    m0, _ = _run_scale(False)
                    m1, eb1 = _run_scale(True)
                else:
                    m1, eb1 = _run_scale(True)
                    m0, _ = _run_scale(False)
                none_samples.append(m0)
                auto_samples.append(m1)
                last_auto_eb = eb1
        finally:
            orch.registry.close()

    none_st = _stats_ms(none_samples)
    auto_st = _stats_ms(auto_samples)
    overhead_p50 = round((auto_st["p50_ms"] or 0.0) - (none_st["p50_ms"] or 0.0), 2)
    overhead_ratio = (
        round((auto_st["p50_ms"] or 0.0) / (none_st["p50_ms"] or 1.0), 2)
        if none_st["p50_ms"]
        else None
    )

    assert last_auto_eb.get("read_set_observer") == "fanotify-fid"
    assert last_auto_eb.get("read_set_count") == 1
    assert (last_auto_eb.get("effect_check") or {}).get("verdict") == "MATCH"

    return {
        "total_files": total_files,
        "marked_dirs": expected_dirs,
        "fanotify_init_walk_mark": {
            "iters": micro_iters,
            **_stats_ms(fan_init_samples),
            "samples_ms": [round(x, 2) for x in fan_init_samples],
        },
        "fanotify_reset_for_next_run": {
            "iters": micro_iters,
            **_stats_ms(fan_reset_samples, decimals=4),
            "samples_ms": [round(x, 4) for x in fan_reset_samples],
        },
        "snapshot_workspace": {
            "iters": micro_iters,
            **_stats_ms(snap_samples),
            "samples_ms": [round(x, 2) for x in snap_samples],
        },
        "orchestrator_exec_interleaved": {
            "iters": e2e_iters,
            "none": {
                **none_st,
                "samples_ms": [round(x, 2) for x in none_samples],
            },
            "auto_fanotify_effects": {
                **auto_st,
                "overhead_p50_ms": overhead_p50,
                "overhead_ratio": overhead_ratio,
                "read_set_observer": last_auto_eb.get("read_set_observer"),
                "read_set_count": last_auto_eb.get("read_set_count"),
                "verdict": (last_auto_eb.get("effect_check") or {}).get("verdict"),
                "samples_ms": [round(x, 2) for x in auto_samples],
            },
        },
    }


def run_all(out_path: Path) -> dict[str, Any]:
    if not fanotify_available(Path("/tmp")):
        raise RuntimeError("fanotify FAN_REPORT_DFID_NAME unavailable on this host")

    ptrace_scope_raw = _read_sysctl("/proc/sys/kernel/yama/ptrace_scope")
    ptrace_scope = (
        int(ptrace_scope_raw)
        if ptrace_scope_raw and ptrace_scope_raw.isdigit()
        else ptrace_scope_raw
    )

    scale_101f_51d = _bench_tier(
        name="101f-51d",
        populate_fn=lambda ws: _populate_flat_tree(ws, num_dirs=50, files_per_dir=2),
        expected_dirs=51,
        micro_iters=11,
        e2e_iters=7,
    )
    scale_1501f_133d = _bench_tier(
        name="1501f-133d",
        populate_fn=lambda ws: _populate_repo_tree(ws, num_leaf_dirs=120),
        expected_dirs=133,
        micro_iters=11,
        e2e_iters=7,
    )

    report = {
        "schema": "mandala.scaling_e2e_v3.v1",
        "ok": True,
        "host": {
            "kernel": platform.release(),
            "arch": platform.machine(),
            "uid": os.getuid(),
            "cap_eff": _cap_eff(),
            "yama_ptrace_scope": ptrace_scope,
        },
        "baseline_before_optimizations": {
            "scale_101f_51d_v2": {
                "fanotify_init_walk_mark_p50_ms": 7.16,
                "snapshot_workspace_p50_ms": 8.68,
                "exec_none_p50_ms": 62.89,
                "exec_auto_fanotify_p50_ms": 98.95,
                "exec_overhead_p50_ms": 36.06,
                "exec_overhead_ratio": 1.57,
            },
            "scale_1501f_133d_pre_opt": {
                "fanotify_init_walk_mark_p50_ms": 19.31,
                "snapshot_workspace_p50_ms": 110.64,
                "exec_none_p50_ms": 73.75,
                "exec_auto_fanotify_p50_ms": 388.96,
                "exec_overhead_p50_ms": 315.22,
                "exec_overhead_ratio": 5.27,
            },
        },
        "scale_101f_51d": scale_101f_51d,
        "scale_1501f_133d": scale_1501f_133d,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Scaling E2E v3 benchmark.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    report = run_all(args.out)
    summary = {
        tier: {
            "fanotify_init_p50_ms": report[tier]["fanotify_init_walk_mark"]["p50_ms"],
            "fanotify_reset_p50_ms": report[tier]["fanotify_reset_for_next_run"]["p50_ms"],
            "snapshot_p50_ms": report[tier]["snapshot_workspace"]["p50_ms"],
            "exec_none_p50_ms": report[tier]["orchestrator_exec_interleaved"]["none"]["p50_ms"],
            "exec_auto_p50_ms": report[tier]["orchestrator_exec_interleaved"]["auto_fanotify_effects"]["p50_ms"],
            "exec_overhead_p50_ms": report[tier]["orchestrator_exec_interleaved"]["auto_fanotify_effects"]["overhead_p50_ms"],
            "exec_overhead_ratio": report[tier]["orchestrator_exec_interleaved"]["auto_fanotify_effects"]["overhead_ratio"],
        }
        for tier in ("scale_101f_51d", "scale_1501f_133d")
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
