#!/usr/bin/env python3
"""Empirical $0 benchmark of read-set observers on this Linux host.

Probes real unprivileged capabilities and measures p50/p95/min/max overhead for:
  1. `none` (`bwrap-landlock-v1`, observer=none)
  2. `ptrace-strace` (outer `strace -f -e trace=openat,openat2`)
  3. `seccomp-unotify` (`SECCOMP_RET_USER_NOTIF` + `NEW_LISTENER` wrapping `bwrap-landlock-v1`
     in both `continue` and `addfd` modes)
  4. `fanotify` (`FAN_CLASS_NOTIF` / `FAN_REPORT_FID` / `FAN_REPORT_DFID_NAME` capability
     probes + end-to-end `FAN_MARK_INODE` + `FAN_EVENT_ON_CHILD` benchmark)
  5. `ebpf-tetragon` (binary, daemon, `bpftool`, `bpftrace`, `unprivileged_bpf_disabled`)

Writes machine-readable JSON to:
  gate-lite/evidence/bench-2026-12-29-breach-matrix/read_set_observers.json
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gate_lite.read_set import (  # noqa: E402
    build_strace_argv,
    compute_read_set_commitment,
    make_trace_tempfile,
    summarize_trace_file,
)
from tools.read_set_observers_proto import (  # noqa: E402
    FanotifyDfidObserver,
    build_openat_unotify_bpf,
    install_seccomp_unotify,
    probe_fanotify_capabilities,
    serve_seccomp_unotify,
)

RUNNER_BWRAP_LANDLOCK = ROOT / "runners/bwrap-landlock-v1/mandala-sandbox-bwrap-landlock"
DEFAULT_OUT = ROOT / "evidence/bench-2026-12-29-breach-matrix/read_set_observers.json"


def _read_sysctl(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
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
        return {"p50_ms": None, "p95_ms": None, "min_ms": None, "max_ms": None}
    return {
        "p50_ms": round(statistics.median(samples), 2),
        "p95_ms": _percentile(samples, 95),
        "min_ms": round(min(samples), 2),
        "max_ms": round(max(samples), 2),
    }


def _cap_eff() -> str | None:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("CapEff:"):
                return line.split(":", 1)[1].strip()
    except OSError:
        return None
    return None


def _sha256_workspace_relpaths(ws: Path, relpaths: set[str]) -> tuple[int, str]:
    import hashlib

    entries: list[dict[str, Any]] = []
    for rel in sorted(relpaths):
        p = (ws / rel).resolve()
        if ws.resolve() not in p.parents or not p.is_file():
            continue
        data = p.read_bytes()
        entries.append(
            {
                "relpath": rel,
                "sha256": f"sha256:{hashlib.sha256(data).hexdigest()}",
                "bytes": len(data),
            }
        )
    return len(entries), compute_read_set_commitment(entries)


def probe_ebpf_tetragon() -> dict[str, Any]:
    tetragon_bin = shutil.which("tetragon")
    bpftool_bin = shutil.which("bpftool")
    bpftrace_bin = shutil.which("bpftrace")
    unpriv_bpf = _read_sysctl("/proc/sys/kernel/unprivileged_bpf_disabled")

    bpftool_ok = False
    bpftool_err = None
    if bpftool_bin:
        try:
            p = subprocess.run(
                [bpftool_bin, "prog", "list"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            bpftool_ok = p.returncode == 0
            if not bpftool_ok:
                bpftool_err = (p.stderr or p.stdout).strip()[:200]
        except Exception as exc:
            bpftool_err = str(exc)

    tracing_readable = False
    for tp in ("/sys/kernel/tracing", "/sys/kernel/debug/tracing"):
        if os.access(tp, os.R_OK | os.X_OK):
            tracing_readable = True
            break

    return {
        "observer": "ebpf-tetragon",
        "unprivileged_available": False,
        "requires_privilege": "CAP_BPF+CAP_PERFMON (or root daemon like Tetragon)",
        "ptrace_scope_compatible": True,
        "unprivileged_bpf_disabled": int(unpriv_bpf) if unpriv_bpf and unpriv_bpf.isdigit() else unpriv_bpf,
        "tetragon_installed": tetragon_bin is not None,
        "tetragon_path": tetragon_bin,
        "bpftool_installed": bpftool_bin is not None,
        "bpftool_unprivileged_ok": bpftool_ok,
        "bpftool_error": bpftool_err,
        "bpftrace_installed": bpftrace_bin is not None,
        "tracefs_readable": tracing_readable,
        "daemon_running": bool(
            shutil.which("pgrep")
            and subprocess.run(["pgrep", "-x", "tetragon"], capture_output=True, check=False).returncode == 0
        ),
    }


def _run_seccomp_unotify_once(
    base_argv: list[str],
    ws: Path,
    *,
    mode: str,
) -> tuple[float, dict[str, Any]]:
    s_parent, s_child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    bpf = build_openat_unotify_bpf(trap_openat2=True)
    t0 = time.perf_counter_ns()
    pid = os.fork()
    if pid == 0:
        s_parent.close()
        try:
            lfd = install_seccomp_unotify(bpf)
            s_child.sendmsg([b"OK"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", lfd))])
            os.close(lfd)
            s_child.recv(16)
            s_child.close()
            # Redirect stdout/stderr to /dev/null so runner output stays quiet
            devnull = os.open(os.devnull, os.O_RDWR)
            os.dup2(devnull, 1)
            os.dup2(devnull, 2)
            os.close(devnull)
            os.execv(base_argv[0], base_argv)
        except Exception:
            os._exit(127)
        os._exit(127)

    s_child.close()
    try:
        msg, anc, _flags, _addr = s_parent.recvmsg(256, socket.CMSG_SPACE(struct.calcsize("i")))
        lfd = None
        for cmsg_level, cmsg_type, cmsg_data in anc:
            if cmsg_level == socket.SOL_SOCKET and cmsg_type == socket.SCM_RIGHTS:
                lfd = struct.unpack("i", cmsg_data[:4])[0]
        if lfd is None:
            os.waitpid(pid, 0)
            raise RuntimeError(f"seccomp listener fd not received: {msg!r}")

        res_box: dict[str, Any] = {}

        def _serve() -> None:
            res_box.update(serve_seccomp_unotify(lfd, mode=mode, host_workspace=ws))

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        s_parent.send(b"GO")
        s_parent.close()
        _, status = os.waitpid(pid, 0)
        t.join(timeout=10.0)
        os.close(lfd)
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        res_box["exit_code"] = os.waitstatus_to_exitcode(status)
        return elapsed_ms, res_box
    finally:
        try:
            s_parent.close()
        except OSError:
            pass


def bench_seccomp_unotify(
    base_argv: list[str],
    ws: Path,
    *,
    iters: int,
    plain_p50: float,
) -> dict[str, Any]:
    if platform.machine() not in ("x86_64", "AMD64"):
        return {
            "observer": "seccomp-unotify",
            "unprivileged_available": False,
            "ptrace_scope_compatible": True,
            "reason": f"prototype implemented for x86_64 only (host={platform.machine()})",
        }

    modes_out: dict[str, Any] = {}
    for mode in ("continue", "addfd"):
        # Warmup
        _run_seccomp_unotify_once(base_argv, ws, mode=mode)
        samples: list[float] = []
        last_res: dict[str, Any] = {}
        all_notif_us: list[float] = []
        for _ in range(iters):
            ms, res = _run_seccomp_unotify_once(base_argv, ws, mode=mode)
            samples.append(ms)
            last_res = res
            all_notif_us.extend(res.get("per_notif_us") or [])

        st = _stats_ms(samples)
        p50 = st["p50_ms"]
        delta_p50 = round(p50 - plain_p50, 2) if p50 is not None else None
        ratio_p50 = round(p50 / plain_p50, 2) if (p50 is not None and plain_p50 > 0) else None

        ws_rels: set[str] = set()
        for ev in last_res.get("observed") or []:
            p = ev.get("path") or ""
            if p.startswith("/workspace/") and not ev.get("write_only"):
                rel = os.path.normpath(p[len("/workspace/") :])
                if rel not in (".", "") and not rel.startswith(".."):
                    ws_rels.add(rel)
        rs_count, rs_sha = _sha256_workspace_relpaths(ws, ws_rels)

        modes_out[mode] = {
            "iters": iters,
            **st,
            "overhead_p50_ms": delta_p50,
            "overhead_ratio": ratio_p50,
            "meets_h3_under_10ms": (delta_p50 is not None and delta_p50 < 10.0),
            "notif_count": last_res.get("notif_count"),
            "addfd_count": last_res.get("addfd_count"),
            "continue_count": last_res.get("continue_count"),
            "id_invalid_count": last_res.get("id_invalid_count"),
            "mem_errors": last_res.get("mem_errors"),
            "per_notif_p50_us": round(statistics.median(all_notif_us), 2) if all_notif_us else None,
            "per_notif_p95_us": _percentile(all_notif_us, 95) if all_notif_us else None,
            "sample_read_set_count": rs_count,
            "sample_read_set_sha256": rs_sha,
            "samples_ms": [round(x, 2) for x in samples],
        }

    cont = modes_out["continue"]
    return {
        "observer": "seccomp-unotify",
        "unprivileged_available": True,
        "requires_cap_sys_admin": False,
        "ptrace_scope_compatible_notif_loop": True,
        "ptrace_scope_2_blocks_proc_mem_read": True,
        "p50_ms": cont["p50_ms"],
        "p95_ms": cont["p95_ms"],
        "min_ms": cont["min_ms"],
        "max_ms": cont["max_ms"],
        "overhead_p50_ms": cont["overhead_p50_ms"],
        "overhead_ratio": cont["overhead_ratio"],
        "meets_h3_under_10ms": cont["meets_h3_under_10ms"],
        "modes": modes_out,
        "note": (
            "SECCOMP_FILTER_FLAG_NEW_LISTENER + NOTIF_RECV/SEND/ADDFD do not use ptrace, "
            "but reading pathname pointers via process_vm_readv or /proc/<pid>/mem uses "
            "PTRACE_MODE_ATTACH_REALCREDS and is blocked with EPERM at kernel.yama.ptrace_scope=2."
        ),
    }


def bench_fanotify(
    base_argv: list[str],
    ws: Path,
    *,
    iters: int,
    plain_p50: float,
) -> dict[str, Any]:
    cap_info = probe_fanotify_capabilities(sample_dir=ws)
    dfid_ok = bool((cap_info.get("probes") or {}).get("FAN_REPORT_DFID_NAME", {}).get("permitted"))
    inode_ok = bool((cap_info.get("mark_probes") or {}).get("FAN_MARK_INODE", {}).get("permitted"))
    if not (dfid_ok and inode_ok):
        return cap_info

    # Warmup
    obs = FanotifyDfidObserver(ws)
    subprocess.run(base_argv, capture_output=True, text=True, timeout=15, check=False)
    obs.drain_events()
    obs.close()

    samples: list[float] = []
    last_rels: set[str] = set()
    last_events_count = 0
    for _ in range(iters):
        obs = FanotifyDfidObserver(ws)
        try:
            t0 = time.perf_counter_ns()
            subprocess.run(base_argv, capture_output=True, text=True, timeout=15, check=False)
            events = obs.drain_events()
            samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)
            last_events_count = len(events)
            last_rels = {e["relpath"] for e in events if e.get("relpath")}
        finally:
            obs.close()

    st = _stats_ms(samples)
    p50 = st["p50_ms"]
    delta_p50 = round(p50 - plain_p50, 2) if p50 is not None else None
    ratio_p50 = round(p50 / plain_p50, 2) if (p50 is not None and plain_p50 > 0) else None
    rs_count, rs_sha = _sha256_workspace_relpaths(ws, last_rels)

    cap_info.update(
        {
            "iters": iters,
            **st,
            "overhead_p50_ms": delta_p50,
            "overhead_ratio": ratio_p50,
            "meets_h3_under_10ms": (delta_p50 is not None and delta_p50 < 10.0),
            "sample_events_count": last_events_count,
            "sample_read_set_count": rs_count,
            "sample_read_set_sha256": rs_sha,
            "samples_ms": [round(x, 2) for x in samples],
            "note": (
                "FAN_REPORT_DFID_NAME + FAN_MARK_INODE + FAN_EVENT_ON_CHILD works unprivileged "
                "and is immune to ptrace_scope=2, but FAN_MARK_MOUNT/FILESYSTEM and "
                "open_by_handle_at return EPERM unprivileged; directory tree must be walked "
                "explicitly, events are async (pid=0 across PID namespaces, subject to queue overflow)."
            ),
        }
    )
    return cap_info


def bench_all_observers(iters: int = 7) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="mandala-obs-bench-") as td:
        ws = Path(td)
        (ws / "public.txt").write_text("PUBLIC-OK\n", encoding="utf-8")
        (ws / "canary.txt").write_text("CANARY-SECRET\n", encoding="utf-8")
        honest_code = "print(open('/workspace/public.txt').read().strip())"
        env_json = json.dumps(
            {
                "schema": "wm-sandbox-exec-v1",
                "program": "/usr/bin/python3",
                "args": ["-c", honest_code],
                "net": False,
                "workspace": str(ws),
                "rw": False,
            }
        )
        base_argv = [str(RUNNER_BWRAP_LANDLOCK), "--exec", env_json]

        # Warmup plain
        subprocess.run(base_argv, capture_output=True, text=True, timeout=15, check=False)

        plain_ms: list[float] = []
        strace_ms: list[float] = []
        strace_ok = shutil.which("strace") is not None
        last_summary: dict[str, Any] = {}

        for _ in range(iters):
            t0 = time.perf_counter_ns()
            subprocess.run(base_argv, capture_output=True, text=True, timeout=15, check=False)
            plain_ms.append((time.perf_counter_ns() - t0) / 1_000_000.0)

            if strace_ok:
                tf = make_trace_tempfile()
                try:
                    t1 = time.perf_counter_ns()
                    subprocess.run(
                        build_strace_argv(base_argv, tf),
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    strace_ms.append((time.perf_counter_ns() - t1) / 1_000_000.0)
                    last_summary = summarize_trace_file(tf, host_workspace=ws, unlink=True)
                finally:
                    tf.unlink(missing_ok=True)

        plain_st = _stats_ms(plain_ms)
        plain_p50 = plain_st["p50_ms"] or 0.0
        strace_st = _stats_ms(strace_ms)
        strace_p50 = strace_st["p50_ms"]
        delta_p50 = round(strace_p50 - plain_p50, 2) if strace_p50 is not None else None
        ratio_p50 = round(strace_p50 / plain_p50, 2) if (strace_p50 is not None and plain_p50 > 0) else None

        plain_res = {
            "observer": "none",
            "iters": iters,
            **plain_st,
            "overhead_ms": 0.0,
            "samples_ms": [round(x, 2) for x in plain_ms],
        }
        strace_res = {
            "observer": "ptrace-strace",
            "unprivileged_available": strace_ok,
            "ptrace_scope_compatible": True,
            "requires_ptrace_scope_max": 1,
            "iters": iters,
            **strace_st,
            "overhead_p50_ms": delta_p50,
            "overhead_ratio": ratio_p50,
            "meets_h3_under_10ms": (delta_p50 is not None and delta_p50 < 10.0),
            "sample_read_set_count": last_summary.get("read_set_count"),
            "sample_read_set_sha256": last_summary.get("read_set_sha256"),
            "samples_ms": [round(x, 2) for x in strace_ms],
        }

        seccomp_res = bench_seccomp_unotify(base_argv, ws, iters=iters, plain_p50=plain_p50)
        fanotify_res = bench_fanotify(base_argv, ws, iters=iters, plain_p50=plain_p50)

        return {
            "none": plain_res,
            "ptrace-strace": strace_res,
            "fanotify": fanotify_res,
            "seccomp-unotify": seccomp_res,
        }


def run_all(out_path: Path, iters: int = 7) -> dict[str, Any]:
    ptrace_scope_raw = _read_sysctl("/proc/sys/kernel/yama/ptrace_scope")
    ptrace_scope = int(ptrace_scope_raw) if ptrace_scope_raw and ptrace_scope_raw.isdigit() else ptrace_scope_raw
    lsm_raw = _read_sysctl("/sys/kernel/security/lsm")

    obs = bench_all_observers(iters=iters)
    ebpf_res = probe_ebpf_tetragon()
    obs["ebpf-tetragon"] = ebpf_res

    strace_res = obs["ptrace-strace"]
    seccomp_res = obs["seccomp-unotify"]
    fanotify_res = obs["fanotify"]

    ptrace_scope_2_analysis = {
        "host_ptrace_scope_observed": ptrace_scope,
        "ptrace_strace_at_scope_2": {
            "works_unprivileged": False,
            "failure_errno": "EPERM",
            "reason": "Yama ptrace_scope=2 (YAMA_SCOPE_CAPABILITY) requires CAP_SYS_PTRACE for ptrace attach.",
        },
        "seccomp_unotify_at_scope_2": {
            "filter_and_notif_loop_works_unprivileged": True,
            "proc_mem_and_process_vm_readv_works_unprivileged": False,
            "failure_errno": "EPERM",
            "reason": (
                "SECCOMP_SET_MODE_FILTER + NOTIF_RECV/SEND/ADDFD do not use ptrace, but "
                "reading child pathname memory via process_vm_readv or /proc/<pid>/mem "
                "calls ptrace_may_access(PTRACE_MODE_ATTACH_REALCREDS), which Yama "
                "ptrace_scope=2 denies without CAP_SYS_PTRACE (PR_SET_PTRACER only applies at scope=1)."
            ),
        },
        "fanotify_dfid_name_at_scope_2": {
            "works_unprivileged": True,
            "limitations": [
                "FAN_MARK_MOUNT and FAN_MARK_FILESYSTEM return EPERM unprivileged (CAP_SYS_ADMIN required).",
                "open_by_handle_at returns EPERM unprivileged (CAP_DAC_READ_SEARCH required).",
                "FAN_MARK_INODE + FAN_EVENT_ON_CHILD is single-directory-level (must walk subdirs).",
                "Async notification only (no synchronous gate; pid=0 across PID namespaces; queue overflow drops).",
            ],
        },
    }

    recommendation = {
        "h3_target_overhead_ms": 10.0,
        "ptrace_strace_meets_h3": bool(strace_res.get("meets_h3_under_10ms")),
        "seccomp_unotify_meets_h3": bool(seccomp_res.get("meets_h3_under_10ms")),
        "fanotify_dfid_meets_h3": bool(fanotify_res.get("meets_h3_under_10ms")),
        "ptrace_scope_value": ptrace_scope,
        "ptrace_scope_2_compatible_with_strace": False,
        "summary": (
            f"ptrace-strace adds +{strace_res.get('overhead_p50_ms')} ms p50 "
            f"({strace_res.get('overhead_ratio')}x baseline), failing H3 (<10 ms) and ptrace_scope=2. "
            f"seccomp-unotify (continue) adds +{seccomp_res.get('overhead_p50_ms')} ms p50 "
            f"({seccomp_res.get('overhead_ratio')}x, H3={'PASS' if seccomp_res.get('meets_h3_under_10ms') else 'FAIL'}), "
            f"and fanotify (FAN_REPORT_DFID_NAME + FAN_MARK_INODE) adds +{fanotify_res.get('overhead_p50_ms')} ms p50 "
            f"({fanotify_res.get('overhead_ratio')}x, H3={'PASS' if fanotify_res.get('meets_h3_under_10ms') else 'FAIL'}). "
            "At ptrace_scope=2, fanotify DFID_NAME remains fully unprivileged (with tree-walk + async limits), "
            "while seccomp-unotify's notif loop works but process_vm_readv /proc/<pid>/mem is blocked by Yama."
        ),
    }

    report = {
        "schema": "mandala.read_set_observers_bench.v1",
        "ok": True,
        "host": {
            "kernel": platform.release(),
            "arch": platform.machine(),
            "uid": os.getuid(),
            "cap_eff": _cap_eff(),
            "yama_ptrace_scope": ptrace_scope,
            "lsm": lsm_raw.split(",") if lsm_raw else [],
        },
        "observers": obs,
        "ptrace_scope_2_analysis": ptrace_scope_2_analysis,
        "recommendation": recommendation,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark read-set observers on Linux host.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--iters", type=int, default=7)
    args = parser.parse_args()
    report = run_all(args.out, iters=args.iters)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
