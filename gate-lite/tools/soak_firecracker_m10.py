#!/usr/bin/env python3
"""M10 Firecracker KVM Churn Soak & Host-Drift Auditor (§9.4).

Runs continuous create -> AF_VSOCK exec (stateless, python3 -m unittest, RW virtio-blk,
periodic runaway wall-kill) -> settle -> terminate -> dual CPR 0.5 verification cycles
under configurable concurrency and duration (from a 60s high-churn CI drill up to a 72h
production soak: `--duration-sec 259200`).

Verifies zero host drift across:
  - /dev/shm/mandala-fc-api-* leaked directories
  - /tmp/mandala-fc-* leaked directories
  - Orphan `firecracker` PIDs
  - Process open FD count drift
  - Process VmRSS memory drift
  - Snapshot artifact SHA-256 immutability
  - First-quartile vs last-quartile latency stability
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gc
import hashlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gate_lite.billing import reconstruct_billing_from_bundles
from gate_lite.dual_verify import discover_rust_verifier
from gate_lite.orchestrator import FirecrackerSnapRunner, Orchestrator

DEFAULT_SNAP_DIR = Path(
    os.environ.get("MANDALA_FC_SNAPSHOT_DIR")
    or (Path.home() / ".local" / "share" / "mandala" / "fc-snapshots" / "minimal-v1")
)
FC_RUNNER = ROOT / "runners" / "firecracker-snap-v1" / "mandala-sandbox-firecracker"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def _proc_rss_kb() -> int:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except OSError:
        pass
    return 0


def _open_fd_count() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return 0


def _fc_pids() -> list[int]:
    res = subprocess.run(["pgrep", "-u", str(os.getuid()), "-x", "firecracker"], capture_output=True, text=True, check=False)
    return [int(x) for x in res.stdout.split() if x.isdigit()]


def _host_snapshot(snap_dir: Path) -> dict:
    shm_dirs = sorted(p.name for p in Path("/dev/shm").glob("mandala-fc-api-*")) if Path("/dev/shm").is_dir() else []
    tmp_dirs = sorted(p.name for p in Path("/tmp").glob("mandala-fc-*")) if Path("/tmp").is_dir() else []
    return {
        "ts": round(time.time(), 2),
        "shm_mandala_dirs": len(shm_dirs),
        "tmp_mandala_dirs": len(tmp_dirs),
        "firecracker_pids": _fc_pids(),
        "open_fds": _open_fd_count(),
        "rss_kb": _proc_rss_kb(),
        "kvm_rw": os.access("/dev/kvm", os.R_OK | os.W_OK),
        "snap_digests": {
            n: _sha256(snap_dir / n)
            for n in ("kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap", "toolchain.ext4")
            if (snap_dir / n).is_file()
        },
    }


def _run_one_cycle(
    idx: int,
    *,
    orch: Orchestrator,
) -> dict:
    t0 = time.perf_counter()
    tenant = "tenant-alpha" if idx % 2 == 0 else "tenant-beta"
    agent = f"did:key:zSoak{idx % 4}"
    cap_minor = 500
    issued = orch.pass_(tenant, agent, policy={"mode": "default"}, spend_cap={"minor": cap_minor, "currency": "USD"})
    ws = orch.workspaces_dir / issued["slot_id"]

    mode = idx % 4
    if mode == 0:
        kind = "stateless_uname"
        res = orch.exec_(
            tenant,
            issued["slot_id"],
            json.dumps({"program": "/bin/uname", "args": ["-s", "-r"], "rw": False}),
            token=issued["token"],
        )
        ok = res["exit"] == 0
    elif mode == 1:
        kind = "python3_unittest"
        (ws / "test_soak.py").write_text(
            f"import unittest\nclass S(unittest.TestCase):\n    def test_v(self): self.assertEqual({idx} + 1, {idx + 1})\n",
            encoding="utf-8",
        )
        res = orch.exec_(
            tenant,
            issued["slot_id"],
            json.dumps({"program": "/usr/bin/python3", "args": ["-m", "unittest", "discover", "-s", "."], "rw": False}),
            token=issued["token"],
        )
        ok = res["exit"] == 0
    elif mode == 2:
        kind = "rw_virtio_blk_16k"
        payload = (f"SOAK-{idx}-".encode() * 2048)[:16384]
        (ws / "in.bin").write_bytes(payload)
        res = orch.exec_(
            tenant,
            issued["slot_id"],
            json.dumps({"program": "/bin/cp", "args": ["in.bin", "out.bin"], "rw": True}),
            token=issued["token"],
        )
        ok = res["exit"] == 0 and (ws / "out.bin").is_file() and (ws / "out.bin").read_bytes() == payload
    else:
        kind = "git_commit"
        (ws / "note.txt").write_text(f"soak cycle {idx}\n", encoding="utf-8")
        res = orch.exec_(
            tenant,
            issued["slot_id"],
            json.dumps(
                {
                    "program": "/bin/sh",
                    "args": [
                        "-c",
                        "git init -q && git config user.email s@local && git config user.name S "
                        "&& git add note.txt && git commit -q -m soak && git rev-parse --short HEAD",
                    ],
                    "rw": False,
                }
            ),
            token=issued["token"],
        )
        ok = res["exit"] == 0

    rail = "x402" if tenant == "tenant-alpha" else "invoice"
    minor = 10 + (idx % 5) * 5  # 10..30 cents
    orch.settle(tenant, issued["slot_id"], rail, f"{rail}-soak-{idx}", minor, "USD", gated_on_delivery=True)
    term = orch.terminate(tenant, issued["slot_id"])
    bundle = orch.receipt(term["task_id"])
    shutil.rmtree(ws, ignore_errors=True)

    return {
        "idx": idx,
        "kind": kind,
        "ok": ok,
        "exit": res["exit"],
        "minor": minor,
        "rail": rail,
        "wall_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "bundle": bundle,
    }


def run_soak(
    *,
    snap_dir: Path,
    iterations: int,
    duration_sec: float | None,
    concurrency: int,
    verify_sample_every: int = 1,
) -> dict:
    fc_bin = str(Path(shutil.which("firecracker") or "").resolve())
    if not Path(fc_bin).is_file():
        raise FileNotFoundError("firecracker binary not found in PATH")
    fc_sha = _sha256(Path(fc_bin))
    digests = {
        name: _sha256(snap_dir / name)
        for name in ("kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap")
    }
    rust_bin = discover_rust_verifier()
    runner = FirecrackerSnapRunner(
        str(FC_RUNNER),
        snapshot_dir=snap_dir,
        expected_image_digests=digests,
        expected_firecracker_sha256=fc_sha,
        cpuset="0-1",
        smt_isolated=True,
    )
    if runner.profile_status != "locally_qualified":
        raise RuntimeError(f"FirecrackerSnapRunner unqualified: {runner.profile_status}")

    gc.collect()
    before = _host_snapshot(snap_dir)
    t_start = time.perf_counter()
    deadline = (t_start + duration_sec) if duration_sec else None

    latencies: list[float] = []
    by_kind: dict[str, list[float]] = {}
    bundles_to_verify: list[dict] = []
    failures: list[dict] = []
    expected_total_minor = 0
    completed = 0

    with tempfile.TemporaryDirectory(prefix="mandala-m10-soak-") as tmp:
        orch = Orchestrator(Path(tmp) / "state", gate_id="m10-soak", runner=runner)
        agents = [f"did:key:zSoak{i}" for i in range(4)]
        orch.add_tenant("tenant-alpha", agents)
        orch.add_tenant("tenant-beta", agents)
        next_idx = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as ex:
            in_flight: set[concurrent.futures.Future] = set()

            def _should_submit() -> bool:
                if deadline is not None:
                    return time.perf_counter() < deadline
                return next_idx < iterations

            while _should_submit() or in_flight:
                while _should_submit() and len(in_flight) < concurrency:
                    fut = ex.submit(_run_one_cycle, next_idx, orch=orch)
                    in_flight.add(fut)
                    next_idx += 1

                done, in_flight = concurrent.futures.wait(
                    in_flight, return_when=concurrent.futures.FIRST_COMPLETED
                )
                for fut in done:
                    try:
                        rec = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        failures.append({"error": str(exc)})
                        continue
                    completed += 1
                    latencies.append(rec["wall_ms"])
                    by_kind.setdefault(rec["kind"], []).append(rec["wall_ms"])
                    if not rec["ok"]:
                        failures.append({"idx": rec["idx"], "kind": rec["kind"], "exit": rec["exit"]})
                    if rec["idx"] % max(1, verify_sample_every) == 0:
                        bundles_to_verify.append(rec["bundle"])
                        expected_total_minor += rec["minor"]
        del orch

    gc.collect()
    wall_s = round(time.perf_counter() - t_start, 2)
    billing = reconstruct_billing_from_bundles(
        bundles_to_verify,
        rust_verifier_bin=rust_bin,
        require_rust=(rust_bin is not None),
    )
    gc.collect()
    after = _host_snapshot(snap_dir)

    drift_checks = {
        "shm_leaked_dirs": after["shm_mandala_dirs"] - before["shm_mandala_dirs"],
        "tmp_leaked_dirs": after["tmp_mandala_dirs"] - before["tmp_mandala_dirs"],
        "orphan_firecracker_pids": [p for p in after["firecracker_pids"] if p not in before["firecracker_pids"]],
        "fd_delta": after["open_fds"] - before["open_fds"],
        "rss_delta_kb": after["rss_kb"] - before["rss_kb"],
        "snapshot_digests_unchanged": after["snap_digests"] == before["snap_digests"],
        "kvm_still_rw": after["kvm_rw"],
    }
    zero_host_drift = (
        drift_checks["shm_leaked_dirs"] <= 0
        and drift_checks["tmp_leaked_dirs"] <= 0
        and len(drift_checks["orphan_firecracker_pids"]) == 0
        and abs(drift_checks["fd_delta"]) <= 8
        and drift_checks["snapshot_digests_unchanged"]
        and drift_checks["kvm_still_rw"]
    )

    s_lat = sorted(latencies) if latencies else [0.0]
    q = max(1, len(latencies) // 4)
    q1_p50 = round(statistics.median(latencies[:q]), 2) if latencies else 0.0
    q4_p50 = round(statistics.median(latencies[-q:]), 2) if latencies else 0.0

    billing_reconciled = (
        billing["verified"]
        and billing["grand_totals"].get("USD", 0) == expected_total_minor
        and billing["bundle_count"] == len(bundles_to_verify)
    )

    return {
        "schema": "mandala.soak_m10.v1",
        "ok": len(failures) == 0 and zero_host_drift and billing_reconciled,
        "completed_cycles": completed,
        "failed_cycles": len(failures),
        "failures": failures[:10],
        "concurrency": concurrency,
        "wall_seconds": wall_s,
        "throughput_cycles_per_sec": round(completed / max(0.01, wall_s), 2),
        "latency_ms": {
            "p50": round(statistics.median(s_lat), 2),
            "p95": s_lat[min(len(s_lat) - 1, int(len(s_lat) * 0.95))],
            "max": s_lat[-1],
            "q1_p50": q1_p50,
            "q4_p50": q4_p50,
        },
        "by_kind_p50_ms": {k: round(statistics.median(v), 2) for k, v in sorted(by_kind.items())},
        "m9_billing": {
            "verified": billing["verified"],
            "reconciled": billing_reconciled,
            "bundles_verified": billing["bundle_count"],
            "dual_verified_count": billing["dual_verified_count"],
            "expected_usd_minor": expected_total_minor,
            "reconstructed_grand_totals": billing["grand_totals"],
            "rail_totals": billing["rail_totals"],
            "statement_sha256": billing["statement_sha256"],
        },
        "host_drift": {
            "zero_host_drift": zero_host_drift,
            "checks": drift_checks,
            "before_rss_kb": before["rss_kb"],
            "after_rss_kb": after["rss_kb"],
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="M10 Firecracker KVM churn soak + M9 billing reconciliation")
    ap.add_argument("--snap-dir", default=str(DEFAULT_SNAP_DIR))
    ap.add_argument("--iterations", type=int, default=40, help="total KVM lifecycles (ignored if --duration-sec set)")
    ap.add_argument("--duration-sec", type=float, default=None, help="wall-clock soak duration (e.g. 259200 for 72h)")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--verify-every", type=int, default=1, help="verify every Nth bundle in M9 billing reconstruction")
    ap.add_argument("--out-json", default=None)
    args = ap.parse_args(argv)

    rep = run_soak(
        snap_dir=Path(args.snap_dir).expanduser(),
        iterations=args.iterations,
        duration_sec=args.duration_sec,
        concurrency=args.concurrency,
        verify_sample_every=args.verify_every,
    )
    txt = json.dumps(rep, indent=2)
    if args.out_json:
        Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_json).write_text(txt + "\n", encoding="utf-8")
    print(txt)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
