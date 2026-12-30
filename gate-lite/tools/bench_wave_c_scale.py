#!/usr/bin/env python3
"""Wave C workspace-scale benchmark (100 / 500 / 1000 files) for fanotify-fid + snapshot_workspace.

Compares:
  - `snapshot_workspace` (fast os.scandir with (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns))
  - `snapshot_workspace_verified` (metadata fast-path before SHA-256: cold vs warm)
  - `FanotifyObserver(ws, walk_subdirs=True)` (cold init vs `FanotifyObserverCache` RO hit)
  - Interleaved `Orchestrator.exec_` (`bwrap-landlock-v1`, `rw=False`):
      * `none` (baseline)
      * `auto_fanotify_effects` (fresh slot / cold mark cache)
      * `auto_fanotify_effects` (reused RO slot / warm mark cache)
"""
from __future__ import annotations

import json
import os
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gate_lite.fanotify_observer import (  # noqa: E402
    FanotifyObserver,
    FanotifyObserverCache,
    fanotify_available,
    snapshot_workspace,
    snapshot_workspace_verified,
)
from gate_lite.orchestrator import Orchestrator, build_runner  # noqa: E402

RUNNER_BWRAP_LANDLOCK = ROOT / "runners/bwrap-landlock-v1/mandala-sandbox-bwrap-landlock"
AGENT_DID = "did:key:zWaveCScaleBench"


def _stats_ms(samples: list[float]) -> dict[str, float | None]:
    if not samples:
        return {"p50_ms": None, "p95_ms": None, "min_ms": None, "max_ms": None}
    ordered = sorted(samples)
    p95_idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return {
        "p50_ms": round(statistics.median(ordered), 2),
        "p95_ms": round(ordered[p95_idx], 2),
        "min_ms": round(ordered[0], 2),
        "max_ms": round(ordered[-1], 2),
    }


def _populate_tree(root: Path, n_files: int, files_per_dir: int = 2) -> tuple[int, int]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "public.txt").write_text("hello-wave-c\n", encoding="utf-8")
    n_dirs = max(1, (n_files + files_per_dir - 1) // files_per_dir)
    created = 1
    for i in range(n_dirs):
        d = root / f"dir_{i:04d}"
        d.mkdir(exist_ok=True)
        for j in range(files_per_dir):
            if created - 1 >= n_files:
                break
            (d / f"f_{j}.txt").write_text(f"payload-{i}-{j}\n", encoding="utf-8")
            created += 1
    return created, n_dirs + 1


def _extract_exec_body(bundle: dict[str, Any]) -> dict[str, Any]:
    for r in bundle.get("receipts", []):
        if r.get("type") == "task.execution":
            return r.get("body") or {}
    return {}


def bench_tier(n_files: int, *, micro_iters: int = 11, e2e_iters: int = 7) -> dict[str, Any]:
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

    with tempfile.TemporaryDirectory(prefix=f"mandala-wc-scale-{n_files}-") as td:
        base = Path(td)
        ws = base / "ws"
        total_files, total_dirs = _populate_tree(ws, n_files, files_per_dir=2)

        # Warmup
        with FanotifyObserver(ws, walk_subdirs=True) as obs:
            marked_dirs = obs.marked_dirs
        _ = snapshot_workspace(ws)
        prev_meta, prev_hashes, cold_counts = snapshot_workspace_verified(ws)
        assert marked_dirs == total_dirs, f"{marked_dirs} != {total_dirs}"

        snap_samples: list[float] = []
        snap_ver_cold: list[float] = []
        snap_ver_warm: list[float] = []
        fan_cold: list[float] = []
        fan_cached: list[float] = []

        cache = FanotifyObserverCache(max_entries=4)
        warm_obs = cache.checkout(ws, walk_subdirs=True)
        cache.release(warm_obs, reusable=True)

        for _ in range(micro_iters):
            t0 = time.perf_counter_ns()
            snap = snapshot_workspace(ws)
            snap_samples.append((time.perf_counter_ns() - t0) / 1e6)
            assert len(snap) == total_files

            t0 = time.perf_counter_ns()
            _m, _h, c_warm = snapshot_workspace_verified(
                ws, prev_meta=prev_meta, prev_hashes=prev_hashes
            )
            snap_ver_warm.append((time.perf_counter_ns() - t0) / 1e6)
            assert c_warm["hashed"] == 0 and c_warm["reused"] == total_files

            t0 = time.perf_counter_ns()
            obs = FanotifyObserver(ws, walk_subdirs=True)
            fan_cold.append((time.perf_counter_ns() - t0) / 1e6)
            assert obs.marked_dirs == total_dirs
            obs.close()

            t0 = time.perf_counter_ns()
            obs_c = cache.checkout(ws, walk_subdirs=True)
            fan_cached.append((time.perf_counter_ns() - t0) / 1e6)
            assert obs_c.cache_hit is True
            cache.release(obs_c, reusable=True)

        # Single cold verified hash timing (3 iters to keep benchmark snappy)
        for _ in range(3):
            t0 = time.perf_counter_ns()
            _m, _h, c_cold = snapshot_workspace_verified(ws, hash_all=True)
            snap_ver_cold.append((time.perf_counter_ns() - t0) / 1e6)
            assert c_cold["hashed"] == total_files and c_cold["reused"] == 0

        cache.clear()

        # Full interleaved Orchestrator.exec_ (fresh slot / cold mark cache)
        # + reused RO mount arm (runner.run + pre/post snapshot_workspace).
        runner = build_runner(
            str(RUNNER_BWRAP_LANDLOCK), slice_mode=False, sandbox_class="bwrap-landlock"
        )
        orch = Orchestrator(base / "state", gate_id=f"wc-scale-{n_files}", runner=runner)
        none_samples: list[float] = []
        cold_e2e: list[float] = []
        reused_none_samples: list[float] = []
        reused_warm_samples: list[float] = []
        try:
            orch.add_tenant("t", [AGENT_DID])
            # Warmup baseline & cold Orchestrator.exec_
            p_n0 = orch.pass_("t", AGENT_DID, policy={"mode": "default"})
            _populate_tree(orch.workspaces_dir / p_n0["slot_id"], n_files, files_per_dir=2)
            orch.exec_("t", p_n0["slot_id"], payload_rel_read, token=p_n0["token"])
            orch.terminate("t", p_n0["slot_id"])

            p_c0 = orch.pass_("t", AGENT_DID, policy={"mode": "default"}, declared_effects=declared_pure)
            _populate_tree(orch.workspaces_dir / p_c0["slot_id"], n_files, files_per_dir=2)
            orch.exec_("t", p_c0["slot_id"], payload_rel_read, token=p_c0["token"])
            last_eb = _extract_exec_body(orch.receipt(orch.terminate("t", p_c0["slot_id"])["task_id"]))

            # Warmup reused RO mount directly on runner + snapshot_workspace
            reused_slot = {"slot_id": f"reused-ro-{n_files}", "workspace": str(ws)}
            runner.run(reused_slot, payload_rel_read, read_set_observer="none", track_tmpdir_writes=False)
            runner.run(reused_slot, payload_rel_read, read_set_observer="fanotify-fid", track_tmpdir_writes=False)
            runner._fanotify_ro_cache.hits = 0
            runner._fanotify_ro_cache.misses = 0
            runner._fanotify_ro_cache.invalidations = 0

            for r in range(e2e_iters):
                p_n = orch.pass_("t", AGENT_DID, policy={"mode": "default"})
                _populate_tree(orch.workspaces_dir / p_n["slot_id"], n_files, files_per_dir=2)

                p_c = orch.pass_("t", AGENT_DID, policy={"mode": "default"}, declared_effects=declared_pure)
                _populate_tree(orch.workspaces_dir / p_c["slot_id"], n_files, files_per_dir=2)

                def _run_none() -> float:
                    t0 = time.perf_counter_ns()
                    orch.exec_("t", p_n["slot_id"], payload_rel_read, token=p_n["token"])
                    return (time.perf_counter_ns() - t0) / 1e6

                def _run_cold() -> float:
                    t0 = time.perf_counter_ns()
                    orch.exec_("t", p_c["slot_id"], payload_rel_read, token=p_c["token"])
                    return (time.perf_counter_ns() - t0) / 1e6

                def _run_reused_none() -> float:
                    t0 = time.perf_counter_ns()
                    runner.run(reused_slot, payload_rel_read, read_set_observer="none", track_tmpdir_writes=False)
                    return (time.perf_counter_ns() - t0) / 1e6

                def _run_reused_warm() -> float:
                    t0 = time.perf_counter_ns()
                    _b = snapshot_workspace(ws)
                    res_w = runner.run(
                        reused_slot,
                        payload_rel_read,
                        read_set_observer="fanotify-fid",
                        track_tmpdir_writes=False,
                    )
                    _a = snapshot_workspace(ws)
                    assert _b == _a and res_w.read_set_count == 1
                    return (time.perf_counter_ns() - t0) / 1e6

                if r % 2 == 0:
                    none_samples.append(_run_none())
                    cold_e2e.append(_run_cold())
                    reused_none_samples.append(_run_reused_none())
                    reused_warm_samples.append(_run_reused_warm())
                else:
                    reused_warm_samples.append(_run_reused_warm())
                    reused_none_samples.append(_run_reused_none())
                    cold_e2e.append(_run_cold())
                    none_samples.append(_run_none())

                orch.terminate("t", p_n["slot_id"])
                orch.terminate("t", p_c["slot_id"])

            cache_stats = {
                "hits": runner._fanotify_ro_cache.hits,
                "misses": runner._fanotify_ro_cache.misses,
                "invalidations": runner._fanotify_ro_cache.invalidations,
            }
            runner._fanotify_ro_cache.clear()
        finally:
            orch.registry.close()

    none_st = _stats_ms(none_samples)
    cold_st = _stats_ms(cold_e2e)
    r_none_st = _stats_ms(reused_none_samples)
    r_warm_st = _stats_ms(reused_warm_samples)
    cold_ov = round((cold_st["p50_ms"] or 0.0) - (none_st["p50_ms"] or 0.0), 2)
    warm_ov = round((r_warm_st["p50_ms"] or 0.0) - (r_none_st["p50_ms"] or 0.0), 2)

    assert last_eb.get("read_set_observer") == "fanotify-fid"
    assert last_eb.get("read_set_count") == 1
    assert (last_eb.get("effect_check") or {}).get("verdict") == "MATCH"

    return {
        "subdir_files": n_files,
        "total_files": total_files,
        "marked_dirs": total_dirs,
        "micro": {
            "snapshot_workspace": _stats_ms(snap_samples),
            "snapshot_workspace_verified_cold_sha256": _stats_ms(snap_ver_cold),
            "snapshot_workspace_verified_warm_meta": _stats_ms(snap_ver_warm),
            "fanotify_init_cold": _stats_ms(fan_cold),
            "fanotify_checkout_cached_ro": _stats_ms(fan_cached),
        },
        "e2e_interleaved": {
            "iters": e2e_iters,
            "none": {**none_st, "samples_ms": [round(x, 2) for x in none_samples]},
            "auto_fanotify_cold": {
                **cold_st,
                "overhead_p50_ms": cold_ov,
                "h3_pass_lt_10ms": cold_ov < 10.0,
                "samples_ms": [round(x, 2) for x in cold_e2e],
            },
            "reused_ro_none": {**r_none_st, "samples_ms": [round(x, 2) for x in reused_none_samples]},
            "auto_fanotify_cached_ro": {
                **r_warm_st,
                "overhead_p50_ms": warm_ov,
                "h3_pass_lt_10ms": warm_ov < 10.0,
                "samples_ms": [round(x, 2) for x in reused_warm_samples],
            },
            "cache_stats": cache_stats,
        },
    }


def main() -> int:
    if not fanotify_available(Path("/tmp")):
        print("fanotify unavailable", file=sys.stderr)
        return 2
    out_path = ROOT / "evidence/bench-2026-12-30-wave-c/scale_opt_100_500_1000.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "kernel": os.uname().release,
        "runner": "bwrap-landlock-v1",
        "baseline_ref": "MANDALA_OS@7b95528 (101f/51d auto_fanotify_effects +36.06ms p50)",
        "h3_threshold_ms": 10.0,
        "tiers": {},
    }
    for n_files in (100, 500, 1000):
        print(f"Benchmarking {n_files} subdir files...", flush=True)
        tier = bench_tier(n_files, micro_iters=11, e2e_iters=7)
        report["tiers"][str(n_files)] = tier
        e2e = tier["e2e_interleaved"]
        m = tier["micro"]
        print(
            f"  [{tier['total_files']}f/{tier['marked_dirs']}d] "
            f"snap={m['snapshot_workspace']['p50_ms']}ms "
            f"ver_warm={m['snapshot_workspace_verified_warm_meta']['p50_ms']}ms "
            f"ver_cold={m['snapshot_workspace_verified_cold_sha256']['p50_ms']}ms | "
            f"fan_cold={m['fanotify_init_cold']['p50_ms']}ms "
            f"fan_cached={m['fanotify_checkout_cached_ro']['p50_ms']}ms | "
            f"e2e_none={e2e['none']['p50_ms']}ms "
            f"cold_ov={e2e['auto_fanotify_cold']['overhead_p50_ms']:+.2f}ms "
            f"cached_ov={e2e['auto_fanotify_cached_ro']['overhead_p50_ms']:+.2f}ms "
            f"cache={e2e['cache_stats']}",
            flush=True,
        )
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
