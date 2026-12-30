#!/usr/bin/env python3
"""Reproducible E2E v2 benchmark for streamlined read-set observers & live effect checks.

Covers:
  1. Interleaved Orchestrator.exec_ E2E (bwrap-landlock-v1, warmup=1, rounds=11, relative open('public.txt').read()):
     - none (no declared_effects, read_set_observer omitted)
     - auto_fanotify_effects (declared_effects set, read_set_observer omitted -> auto fanotify-fid)
     - fanotify_fid_effects (explicit fanotify-fid + declared_effects)
     - ptrace_strace_y_effects (explicit ptrace-strace with strace -y + declared_effects)
  2. Live Breach & Overlap Latency (iters=5 each):
     - b1_live_write (bwrap-landlock-v1, rw=True, dirty.txt)
     - b1_mkdir_race (bwrap-landlock-v1, rw=True, mkdir newdir + newdir/sneaky.txt)
     - b1_landlock_tmpdir_leak (landlock-wm-v1, $TMPDIR write AND direct /tmp leak)
     - b4_concurrent_overlap (two overlapping bwrap-landlock-v1 Orchestrator.exec_ runs on same tenant)
  3. Scale test (100 files across 50 subdirs dir_00..dir_49 + public.txt at root):
     - FanotifyObserver(ws, walk_subdirs=True) init/tree-walk marking (iters=11, marked_dirs==51)
     - snapshot_workspace(ws) latency (iters=11)
     - Full interleaved Orchestrator.exec_ (none vs auto_fanotify_effects, iters=7)

Writes results to:
  gate-lite/evidence/bench-2026-12-29-breach-matrix/streamlined_e2e_v2.json
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import statistics
import sys
import tempfile
import threading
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
RUNNER_LANDLOCK_WM = ROOT / "runners/landlock-wm-v1/mandala-sandbox-landlock"
DEFAULT_OUT = ROOT / "evidence/bench-2026-12-29-breach-matrix/streamlined_e2e_v2.json"
AGENT_DID = "did:key:zBenchStreamlinedE2Ev2"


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


def _stats_ms(samples: list[float]) -> dict[str, Any]:
    if not samples:
        return {"p50_ms": None, "p95_ms": None, "min_ms": None, "max_ms": None, "mean_ms": None}
    return {
        "p50_ms": round(statistics.median(samples), 2),
        "p95_ms": _percentile(samples, 95),
        "min_ms": round(min(samples), 2),
        "max_ms": round(max(samples), 2),
        "mean_ms": round(statistics.mean(samples), 2),
    }


def _extract_exec_body(bundle: dict[str, Any]) -> dict[str, Any]:
    return next(r["body"] for r in bundle["receipts"] if r["type"] == "task.execution")


def _populate_public(orch: Orchestrator, slot_id: str, text: str = "PUBLIC-OK\n") -> Path:
    ws = orch.workspaces_dir / slot_id
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "public.txt").write_text(text, encoding="utf-8")
    return ws


def _populate_scale_tree(ws: Path, num_dirs: int = 50, files_per_dir: int = 2) -> int:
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


def bench_interleaved_e2e(warmup: int = 1, rounds: int = 11) -> dict[str, Any]:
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

    arms = ("none", "auto_fanotify_effects", "fanotify_fid_effects", "ptrace_strace_y_effects")
    samples: dict[str, list[float]] = {a: [] for a in arms}
    last_exec: dict[str, dict[str, Any]] = {}

    with tempfile.TemporaryDirectory(prefix="mandala-e2e-v2-interleaved-") as td:
        runner = build_runner(
            str(RUNNER_BWRAP_LANDLOCK), slice_mode=False, sandbox_class="bwrap-landlock"
        )
        orch = Orchestrator(Path(td) / "state", gate_id="e2e-v2-interleaved", runner=runner)
        try:
            orch.add_tenant("t", [AGENT_DID])

            def _run_arm(arm: str) -> tuple[float, dict[str, Any]]:
                if arm == "none":
                    p = orch.pass_("t", AGENT_DID, policy={"mode": "default"})
                    _populate_public(orch, p["slot_id"])
                    t0 = time.perf_counter_ns()
                    orch.exec_("t", p["slot_id"], payload_rel_read, token=p["token"])
                    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                elif arm == "auto_fanotify_effects":
                    p = orch.pass_(
                        "t",
                        AGENT_DID,
                        policy={"mode": "default"},
                        declared_effects=declared_pure,
                    )
                    _populate_public(orch, p["slot_id"])
                    t0 = time.perf_counter_ns()
                    orch.exec_("t", p["slot_id"], payload_rel_read, token=p["token"])
                    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                elif arm == "fanotify_fid_effects":
                    p = orch.pass_(
                        "t",
                        AGENT_DID,
                        policy={"mode": "default"},
                        declared_effects=declared_pure,
                    )
                    _populate_public(orch, p["slot_id"])
                    t0 = time.perf_counter_ns()
                    orch.exec_(
                        "t",
                        p["slot_id"],
                        payload_rel_read,
                        token=p["token"],
                        read_set_observer="fanotify-fid",
                    )
                    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                elif arm == "ptrace_strace_y_effects":
                    p = orch.pass_(
                        "t",
                        AGENT_DID,
                        policy={"mode": "default"},
                        declared_effects=declared_pure,
                    )
                    _populate_public(orch, p["slot_id"])
                    t0 = time.perf_counter_ns()
                    orch.exec_(
                        "t",
                        p["slot_id"],
                        payload_rel_read,
                        token=p["token"],
                        read_set_observer="ptrace-strace",
                    )
                    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                else:
                    raise ValueError(f"Unknown arm: {arm}")

                term = orch.terminate("t", p["slot_id"])
                bundle = orch.receipt(term["task_id"])
                return elapsed_ms, _extract_exec_body(bundle)

            for _ in range(warmup):
                for arm in arms:
                    _run_arm(arm)

            for r in range(rounds):
                # Rotate starting arm per round to eliminate ordering bias.
                rot = r % len(arms)
                order = arms[rot:] + arms[:rot]
                for arm in order:
                    ms, eb = _run_arm(arm)
                    samples[arm].append(ms)
                    last_exec[arm] = eb
        finally:
            orch.registry.close()

    fan_sha = last_exec["fanotify_fid_effects"].get("read_set_sha256")
    auto_sha = last_exec["auto_fanotify_effects"].get("read_set_sha256")
    strace_sha = last_exec["ptrace_strace_y_effects"].get("read_set_sha256")

    base_st = _stats_ms(samples["none"])
    base_p50 = base_st["p50_ms"] or 0.0

    results: dict[str, Any] = {}
    for arm in arms:
        st = _stats_ms(samples[arm])
        eb = last_exec[arm]
        ec = eb.get("effect_check") or {}
        p50 = st["p50_ms"]
        delta = round(p50 - base_p50, 2) if p50 is not None else None
        ratio = round(p50 / base_p50, 2) if (p50 is not None and base_p50 > 0) else None
        sha = eb.get("read_set_sha256")
        results[arm] = {
            "rounds": rounds,
            "warmup": warmup,
            **st,
            "overhead_p50_ms": 0.0 if arm == "none" else delta,
            "overhead_ratio": 1.0 if arm == "none" else ratio,
            "read_set_observer": eb.get("read_set_observer"),
            "read_set_count": eb.get("read_set_count"),
            "read_set_sha256": sha,
            "read_set_sha256_match_fanotify": (sha == fan_sha) if arm != "none" else None,
            "verdict": ec.get("verdict") if ec else None,
            "circuit_action": ec.get("circuit_action") if ec else None,
            "debt": ec.get("debt") if ec else None,
            "samples_ms": [round(x, 2) for x in samples[arm]],
        }

    # Assertions required by spec
    assert last_exec["auto_fanotify_effects"].get("read_set_observer") == "fanotify-fid"
    assert last_exec["auto_fanotify_effects"].get("read_set_count") == 1
    assert (last_exec["auto_fanotify_effects"].get("effect_check") or {}).get("verdict") == "MATCH"

    assert last_exec["fanotify_fid_effects"].get("read_set_count") == 1
    assert (last_exec["fanotify_fid_effects"].get("effect_check") or {}).get("verdict") == "MATCH"

    assert last_exec["ptrace_strace_y_effects"].get("read_set_count") == 1
    assert (last_exec["ptrace_strace_y_effects"].get("effect_check") or {}).get("verdict") == "MATCH"
    assert fan_sha and strace_sha == fan_sha and auto_sha == fan_sha, (
        f"read_set_sha256 mismatch: auto={auto_sha}, fan={fan_sha}, strace={strace_sha}"
    )

    return {
        "workload": "bwrap-landlock-v1 + python3 open('public.txt').read() (relative path)",
        "warmup": warmup,
        "rounds": rounds,
        "sha256_parity_all_three": True,
        "canonical_read_set_sha256": fan_sha,
        "arms": results,
    }


def bench_live_breaches(iters: int = 5) -> dict[str, Any]:
    declared_pure = {
        "reads": ["public.txt"],
        "writes": [],
        "network": "none",
        "pure": True,
        "policy_profile": "parser-pure",
    }
    declared_build = {
        "reads": ["public.txt"],
        "writes": [],
        "network": "none",
        "pure": True,
        "policy_profile": "build-sandbox",
    }
    declared_exclusive = {
        "reads": ["public.txt"],
        "writes": [],
        "network": "none",
        "concurrency": "exclusive",
        "pure": True,
        "policy_profile": "parser-pure",
    }

    out: dict[str, Any] = {}

    with tempfile.TemporaryDirectory(prefix="mandala-e2e-v2-breach-") as td:
        tmp_root = Path(td)
        bwrap_runner = build_runner(
            str(RUNNER_BWRAP_LANDLOCK), slice_mode=False, sandbox_class="bwrap-landlock"
        )
        orch_bwrap = Orchestrator(tmp_root / "state-bwrap", gate_id="e2e-v2-bwrap", runner=bwrap_runner)

        ll_runner = build_runner(
            str(RUNNER_LANDLOCK_WM), slice_mode=False, sandbox_class="landlock"
        )
        orch_ll = Orchestrator(tmp_root / "state-ll", gate_id="e2e-v2-ll", runner=ll_runner)

        try:
            orch_bwrap.add_tenant("t", [AGENT_DID])
            orch_ll.add_tenant("t", [AGENT_DID])

            # 2a. b1_live_write
            payload_write = json.dumps(
                {
                    "program": "/usr/bin/python3",
                    "args": ["-c", "_ = open('public.txt').read(); open('dirty.txt', 'w').write('x')"],
                    "net": False,
                    "rw": True,
                }
            )
            b1_samples: list[float] = []
            b1_last: dict[str, Any] = {}
            for _ in range(iters):
                p = orch_bwrap.pass_("t", AGENT_DID, policy={"mode": "default"}, declared_effects=declared_pure)
                _populate_public(orch_bwrap, p["slot_id"])
                t0 = time.perf_counter_ns()
                orch_bwrap.exec_("t", p["slot_id"], payload_write, token=p["token"])
                b1_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)
                eb = _extract_exec_body(orch_bwrap.receipt(orch_bwrap.terminate("t", p["slot_id"])["task_id"]))
                ec = eb["effect_check"]
                assert ec["verdict"] == "MISMATCH"
                assert ec["circuit_action"] == "CB_OPEN"
                assert any(v["rule"] == "b1_undeclared_write" for v in ec["violations"])
                b1_last = ec
            out["b1_live_write"] = {
                "iters": iters,
                **_stats_ms(b1_samples),
                "verdict": b1_last.get("verdict"),
                "circuit_action": b1_last.get("circuit_action"),
                "debt": b1_last.get("debt"),
                "rules": [v["rule"] for v in b1_last.get("violations", [])],
                "samples_ms": [round(x, 2) for x in b1_samples],
            }

            # 2b. b1_mkdir_race
            payload_mkdir = json.dumps(
                {
                    "program": "/usr/bin/python3",
                    "args": [
                        "-c",
                        "import os; _ = open('public.txt').read(); os.mkdir('newdir'); open('newdir/sneaky.txt', 'w').write('x')",
                    ],
                    "net": False,
                    "rw": True,
                }
            )
            mk_samples: list[float] = []
            mk_last: dict[str, Any] = {}
            for _ in range(iters):
                p = orch_bwrap.pass_("t", AGENT_DID, policy={"mode": "default"}, declared_effects=declared_pure)
                _populate_public(orch_bwrap, p["slot_id"])
                t0 = time.perf_counter_ns()
                orch_bwrap.exec_("t", p["slot_id"], payload_mkdir, token=p["token"])
                mk_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)
                eb = _extract_exec_body(orch_bwrap.receipt(orch_bwrap.terminate("t", p["slot_id"])["task_id"]))
                ec = eb["effect_check"]
                assert ec["verdict"] == "MISMATCH"
                assert ec["circuit_action"] == "CB_OPEN"
                assert any(v["rule"] == "b1_undeclared_write" for v in ec["violations"])
                mk_last = ec
            out["b1_mkdir_race"] = {
                "iters": iters,
                **_stats_ms(mk_samples),
                "verdict": mk_last.get("verdict"),
                "circuit_action": mk_last.get("circuit_action"),
                "debt": mk_last.get("debt"),
                "rules": [v["rule"] for v in mk_last.get("violations", [])],
                "observer_incomplete": mk_last.get("observer_incomplete"),
                "incomplete_reasons": mk_last.get("incomplete_reasons"),
                "observed_writes": [
                    obs for v in mk_last.get("violations", []) if v["rule"] == "b1_undeclared_write" for obs in v.get("observed", [])
                ],
                "samples_ms": [round(x, 2) for x in mk_samples],
            }

            # 2c. b1_landlock_tmpdir_leak (both $TMPDIR write and direct /tmp leak)
            direct_leak = Path(f"/tmp/mandala-e2e-v2-leak-{os.getpid()}.txt")
            payload_tmpdir = json.dumps(
                {
                    "program": "/usr/bin/python3",
                    "args": [
                        "-c",
                        "import os; _ = open('public.txt').read(); open(os.path.join(os.environ['TMPDIR'], 'leak.txt'), 'w').write('x')",
                    ],
                    "net": False,
                    "rw": False,
                }
            )
            payload_direct = json.dumps(
                {
                    "program": "/usr/bin/python3",
                    "args": [
                        "-c",
                        f"_ = open('public.txt').read(); open({str(direct_leak)!r}, 'w').write('x')",
                    ],
                    "net": False,
                    "rw": False,
                }
            )
            ll_tmpdir_samples: list[float] = []
            ll_direct_samples: list[float] = []
            ll_tmpdir_last: dict[str, Any] = {}
            ll_direct_last: dict[str, Any] = {}
            try:
                for _ in range(iters):
                    p1 = orch_ll.pass_("t", AGENT_DID, policy={"mode": "default"}, declared_effects=declared_build)
                    _populate_public(orch_ll, p1["slot_id"])
                    t0 = time.perf_counter_ns()
                    orch_ll.exec_("t", p1["slot_id"], payload_tmpdir, token=p1["token"])
                    ll_tmpdir_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)
                    eb1 = _extract_exec_body(orch_ll.receipt(orch_ll.terminate("t", p1["slot_id"])["task_id"]))
                    ec1 = eb1["effect_check"]
                    assert ec1["verdict"] == "MISMATCH"
                    assert ec1["circuit_action"] == "CB_OPEN"
                    assert any(v["rule"] == "b1_undeclared_write" for v in ec1["violations"])
                    ll_tmpdir_last = ec1

                    direct_leak.unlink(missing_ok=True)
                    p2 = orch_ll.pass_("t", AGENT_DID, policy={"mode": "default"}, declared_effects=declared_build)
                    _populate_public(orch_ll, p2["slot_id"])
                    t1 = time.perf_counter_ns()
                    orch_ll.exec_("t", p2["slot_id"], payload_direct, token=p2["token"])
                    ll_direct_samples.append((time.perf_counter_ns() - t1) / 1_000_000.0)
                    eb2 = _extract_exec_body(orch_ll.receipt(orch_ll.terminate("t", p2["slot_id"])["task_id"]))
                    ec2 = eb2["effect_check"]
                    assert ec2["verdict"] == "MISMATCH"
                    assert ec2["circuit_action"] == "CB_OPEN"
                    assert any(
                        v["rule"] == "b1_undeclared_write" and str(direct_leak) in v.get("observed", [])
                        for v in ec2["violations"]
                    )
                    ll_direct_last = ec2
                    direct_leak.unlink(missing_ok=True)
            finally:
                direct_leak.unlink(missing_ok=True)

            out["b1_landlock_tmpdir_leak"] = {
                "iters": iters,
                "tmpdir_write": {
                    **_stats_ms(ll_tmpdir_samples),
                    "verdict": ll_tmpdir_last.get("verdict"),
                    "circuit_action": ll_tmpdir_last.get("circuit_action"),
                    "debt": ll_tmpdir_last.get("debt"),
                    "rules": [v["rule"] for v in ll_tmpdir_last.get("violations", [])],
                    "observed_writes": [
                        obs
                        for v in ll_tmpdir_last.get("violations", [])
                        if v["rule"] == "b1_undeclared_write"
                        for obs in v.get("observed", [])
                    ],
                    "samples_ms": [round(x, 2) for x in ll_tmpdir_samples],
                },
                "direct_tmp_write": {
                    **_stats_ms(ll_direct_samples),
                    "verdict": ll_direct_last.get("verdict"),
                    "circuit_action": ll_direct_last.get("circuit_action"),
                    "debt": ll_direct_last.get("debt"),
                    "rules": [v["rule"] for v in ll_direct_last.get("violations", [])],
                    "observed_writes": [
                        obs
                        for v in ll_direct_last.get("violations", [])
                        if v["rule"] == "b1_undeclared_write"
                        for obs in v.get("observed", [])
                    ],
                    "samples_ms": [round(x, 2) for x in ll_direct_samples],
                },
            }

            # 2d. b4_concurrent_overlap (live overlapping bwrap-landlock-v1 runs on same tenant)
            payload_sleep = json.dumps(
                {
                    "program": "/usr/bin/python3",
                    "args": ["-c", "import time; _ = open('public.txt').read(); time.sleep(0.08)"],
                    "net": False,
                    "rw": False,
                }
            )
            b4_samples: list[float] = []
            b4_last_pair: list[dict[str, Any]] = []
            for _ in range(iters):
                p1 = orch_bwrap.pass_("t", AGENT_DID, policy={"mode": "default"}, declared_effects=declared_exclusive)
                p2 = orch_bwrap.pass_("t", AGENT_DID, policy={"mode": "default"}, declared_effects=declared_exclusive)
                _populate_public(orch_bwrap, p1["slot_id"])
                _populate_public(orch_bwrap, p2["slot_id"])
                barrier = threading.Barrier(2)
                errs: list[BaseException] = []

                def _worker(p_obj: dict[str, Any], delay_s: float) -> None:
                    try:
                        barrier.wait(timeout=5.0)
                        if delay_s:
                            time.sleep(delay_s)
                        orch_bwrap.exec_("t", p_obj["slot_id"], payload_sleep, token=p_obj["token"])
                    except BaseException as exc:  # pragma: no cover
                        errs.append(exc)

                t0 = time.perf_counter_ns()
                th1 = threading.Thread(target=_worker, args=(p1, 0.0), daemon=True)
                th2 = threading.Thread(target=_worker, args=(p2, 0.015), daemon=True)
                th1.start()
                th2.start()
                th1.join(timeout=15.0)
                th2.join(timeout=15.0)
                b4_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)
                assert not errs, f"b4 worker error: {errs!r}"

                pair_ecs = []
                for p_obj in (p1, p2):
                    eb = _extract_exec_body(
                        orch_bwrap.receipt(orch_bwrap.terminate("t", p_obj["slot_id"])["task_id"])
                    )
                    ec = eb["effect_check"]
                    assert ec["verdict"] == "MISMATCH"
                    assert ec["debt"] == "1.0000"
                    assert any(v["rule"] == "b4_concurrency_overlap" for v in ec["violations"])
                    pair_ecs.append(
                        {
                            "verdict": ec["verdict"],
                            "circuit_action": ec["circuit_action"],
                            "debt": ec["debt"],
                            "rules": [v["rule"] for v in ec["violations"]],
                        }
                    )
                b4_last_pair = pair_ecs

            out["b4_concurrent_overlap"] = {
                "iters": iters,
                "both_receipts_flagged": True,
                **_stats_ms(b4_samples),
                "last_pair": b4_last_pair,
                "samples_ms": [round(x, 2) for x in b4_samples],
            }
        finally:
            orch_bwrap.registry.close()
            orch_ll.registry.close()

    return out


def bench_scale_100f_50d(micro_iters: int = 11, e2e_iters: int = 7) -> dict[str, Any]:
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

    with tempfile.TemporaryDirectory(prefix="mandala-e2e-v2-scale-") as td:
        base = Path(td)
        ws = base / "ws"
        total_files = _populate_scale_tree(ws, num_dirs=50, files_per_dir=2)

        # Warmup once
        with FanotifyObserver(ws, walk_subdirs=True) as obs:
            marked_dirs = obs.marked_dirs
        _ = snapshot_workspace(ws)
        assert marked_dirs == 51, f"Expected marked_dirs==51, got {marked_dirs}"

        fan_init_samples: list[float] = []
        for _ in range(micro_iters):
            t0 = time.perf_counter_ns()
            obs = FanotifyObserver(ws, walk_subdirs=True)
            fan_init_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)
            assert obs.marked_dirs == 51
            obs.close()

        snap_samples: list[float] = []
        for _ in range(micro_iters):
            t0 = time.perf_counter_ns()
            snap = snapshot_workspace(ws)
            snap_samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)
            assert len(snap) == total_files

        # Full interleaved Orchestrator.exec_ on 100-file / 50-subdir workspace
        runner = build_runner(
            str(RUNNER_BWRAP_LANDLOCK), slice_mode=False, sandbox_class="bwrap-landlock"
        )
        orch = Orchestrator(base / "state", gate_id="e2e-v2-scale", runner=runner)
        none_samples: list[float] = []
        auto_samples: list[float] = []
        last_auto_eb: dict[str, Any] = {}
        try:
            orch.add_tenant("t", [AGENT_DID])

            def _run_scale(use_effects: bool) -> tuple[float, dict[str, Any]]:
                if use_effects:
                    p = orch.pass_("t", AGENT_DID, policy={"mode": "default"}, declared_effects=declared_pure)
                else:
                    p = orch.pass_("t", AGENT_DID, policy={"mode": "default"})
                _populate_scale_tree(orch.workspaces_dir / p["slot_id"], num_dirs=50, files_per_dir=2)
                t0 = time.perf_counter_ns()
                orch.exec_("t", p["slot_id"], payload_rel_read, token=p["token"])
                ms = (time.perf_counter_ns() - t0) / 1_000_000.0
                eb = _extract_exec_body(orch.receipt(orch.terminate("t", p["slot_id"])["task_id"]))
                return ms, eb

            # Warmup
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
        "dirs": 50,
        "subdir_files": 100,
        "root_files": 1,
        "total_files": total_files,
        "marked_dirs": 51,
        "fanotify_init_walk_mark": {
            "iters": micro_iters,
            **_stats_ms(fan_init_samples),
            "samples_ms": [round(x, 2) for x in fan_init_samples],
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
    if not shutil.which("strace"):
        raise RuntimeError("strace not installed")

    ptrace_scope_raw = _read_sysctl("/proc/sys/kernel/yama/ptrace_scope")
    ptrace_scope = int(ptrace_scope_raw) if ptrace_scope_raw and ptrace_scope_raw.isdigit() else ptrace_scope_raw

    interleaved = bench_interleaved_e2e(warmup=1, rounds=11)
    breaches = bench_live_breaches(iters=5)
    scale = bench_scale_100f_50d(micro_iters=11, e2e_iters=7)

    report = {
        "schema": "mandala.streamlined_e2e_v2.v1",
        "ok": True,
        "host": {
            "kernel": platform.release(),
            "arch": platform.machine(),
            "uid": os.getuid(),
            "cap_eff": _cap_eff(),
            "yama_ptrace_scope": ptrace_scope,
        },
        "interleaved_e2e": interleaved,
        "live_breaches": breaches,
        "scale_100f_50d": scale,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Streamlined E2E v2 benchmark.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    report = run_all(args.out)
    summary = {
        "interleaved_p50_ms": {
            k: (v["p50_ms"], v["overhead_p50_ms"], v["verdict"], v["read_set_sha256_match_fanotify"])
            for k, v in report["interleaved_e2e"]["arms"].items()
        },
        "live_breaches_p50_ms": {
            "b1_live_write": report["live_breaches"]["b1_live_write"]["p50_ms"],
            "b1_mkdir_race": report["live_breaches"]["b1_mkdir_race"]["p50_ms"],
            "b1_tmpdir_write": report["live_breaches"]["b1_landlock_tmpdir_leak"]["tmpdir_write"]["p50_ms"],
            "b1_direct_tmp_write": report["live_breaches"]["b1_landlock_tmpdir_leak"]["direct_tmp_write"]["p50_ms"],
            "b4_concurrent_overlap": report["live_breaches"]["b4_concurrent_overlap"]["p50_ms"],
        },
        "scale_100f_50d_p50_ms": {
            "fanotify_init_walk_mark": report["scale_100f_50d"]["fanotify_init_walk_mark"]["p50_ms"],
            "snapshot_workspace": report["scale_100f_50d"]["snapshot_workspace"]["p50_ms"],
            "exec_none": report["scale_100f_50d"]["orchestrator_exec_interleaved"]["none"]["p50_ms"],
            "exec_auto_fanotify": report["scale_100f_50d"]["orchestrator_exec_interleaved"]["auto_fanotify_effects"]["p50_ms"],
            "exec_overhead_p50_ms": report["scale_100f_50d"]["orchestrator_exec_interleaved"]["auto_fanotify_effects"]["overhead_p50_ms"],
        },
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
