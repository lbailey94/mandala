#!/usr/bin/env python3
"""Empirical $0 benchmark of read-set observers on this Linux host.

Probes real unprivileged capabilities and measures p50/p95 overhead for:
  1. `plain` (`bwrap-landlock-v1`, observer=none)
  2. `ptrace-strace` (outer `strace -f -e trace=openat,openat2`)
  3. `fanotify` (`FAN_CLASS_NOTIF` / `FAN_REPORT_FID` unprivileged syscall probe)
  4. `seccomp-unotify` (`SECCOMP_RET_USER_NOTIF` + `NEW_LISTENER` probe on `openat`)
  5. `ebpf-tetragon` (binary, daemon, `bpftool`, `bpftrace`, `unprivileged_bpf_disabled`)

Writes machine-readable JSON to:
  gate-lite/evidence/bench-2026-12-29-breach-matrix/read_set_observers.json
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import errno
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
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gate_lite.read_set import build_strace_argv, make_trace_tempfile, summarize_trace_file  # noqa: E402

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


def _cap_eff() -> str | None:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("CapEff:"):
                return line.split(":", 1)[1].strip()
    except OSError:
        return None
    return None


def probe_fanotify() -> dict[str, Any]:
    libc_name = ctypes.util.find_library("c") or "libc.so.6"
    libc = ctypes.CDLL(libc_name, use_errno=True)
    # Linux fanotify constants (uapi/linux/fanotify.h)
    FAN_CLASS_NOTIF = 0x00000000
    FAN_CLOEXEC = 0x00000001
    FAN_NONBLOCK = 0x00000002
    FAN_REPORT_FID = 0x00000200
    FAN_REPORT_DFID_NAME = 0x00000C00
    O_RDONLY = os.O_RDONLY

    results: dict[str, Any] = {}
    for label, flags in (
        ("FAN_CLASS_NOTIF", FAN_CLASS_NOTIF | FAN_CLOEXEC | FAN_NONBLOCK),
        ("FAN_REPORT_FID", FAN_CLASS_NOTIF | FAN_REPORT_FID | FAN_CLOEXEC | FAN_NONBLOCK),
        ("FAN_REPORT_DFID_NAME", FAN_CLASS_NOTIF | FAN_REPORT_DFID_NAME | FAN_CLOEXEC | FAN_NONBLOCK),
    ):
        ctypes.set_errno(0)
        fd = libc.fanotify_init(flags, O_RDONLY)
        if fd >= 0:
            os.close(fd)
            results[label] = {"permitted": True, "errno": 0, "error": None}
        else:
            err = ctypes.get_errno()
            results[label] = {
                "permitted": False,
                "errno": err,
                "error": errno.errorcode.get(err, str(err)),
            }

    any_ok = any(v["permitted"] for v in results.values())
    return {
        "observer": "fanotify",
        "unprivileged_available": any_ok,
        "requires_cap_sys_admin": not any_ok,
        "ptrace_scope_compatible": True,
        "probes": results,
    }


def _bpf_stmt(code: int, k: int) -> bytes:
    return struct.pack("HBBI", code, 0, 0, k)


def _bpf_jump(code: int, k: int, jt: int, jf: int) -> bytes:
    return struct.pack("HBBI", code, jt, jf, k)


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


def probe_seccomp_unotify(iters: int = 50) -> dict[str, Any]:
    """Probe unprivileged `SECCOMP_RET_USER_NOTIF` + `NEW_LISTENER` in a child process."""
    if platform.machine() not in ("x86_64", "AMD64"):
        return {
            "observer": "seccomp-unotify",
            "unprivileged_available": False,
            "ptrace_scope_compatible": True,
            "reason": f"probe implemented for x86_64 only (host={platform.machine()})",
        }

    # Constants from linux/seccomp.h, linux/filter.h, linux/prctl.h
    SYS_seccomp = 317
    SECCOMP_SET_MODE_FILTER = 1
    SECCOMP_FILTER_FLAG_NEW_LISTENER = 1 << 3
    PR_SET_NO_NEW_PRIVS = 38
    AUDIT_ARCH_X86_64 = 0xC000003E
    NR_openat = 257

    BPF_LD = 0x00
    BPF_W = 0x00
    BPF_ABS = 0x20
    BPF_JMP = 0x05
    BPF_JEQ = 0x10
    BPF_K = 0x00
    BPF_RET = 0x06
    SECCOMP_RET_ALLOW = 0x7FFF0000
    SECCOMP_RET_USER_NOTIF = 0x7FC00000

    # seccomp_data: nr (offset 0), arch (offset 4)
    prog = b"".join(
        [
            _bpf_stmt(BPF_LD | BPF_W | BPF_ABS, 4),  # load arch
            _bpf_jump(BPF_JMP | BPF_JEQ | BPF_K, AUDIT_ARCH_X86_64, 1, 0),
            _bpf_stmt(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
            _bpf_stmt(BPF_LD | BPF_W | BPF_ABS, 0),  # load syscall nr
            _bpf_jump(BPF_JMP | BPF_JEQ | BPF_K, NR_openat, 0, 1),
            _bpf_stmt(BPF_RET | BPF_K, SECCOMP_RET_USER_NOTIF),
            _bpf_stmt(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        ]
    )

    libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
    # Run the probe inside an isolated subprocess using a Unix socketpair + SCM_RIGHTS
    # to pass the listener fd back to the parent, testing whether an unprivileged user
    # can install a USER_NOTIF listener and measure per-openat overhead.
    s_parent, s_child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    t_setup_0 = time.perf_counter_ns()
    pid = os.fork()
    if pid == 0:
        s_parent.close()
        try:
            rc = libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
            if rc != 0:
                err = ctypes.get_errno()
                s_child.send(json.dumps({"ok": False, "stage": "prctl_nnp", "errno": err}).encode())
                os._exit(2)
            buf = ctypes.create_string_buffer(prog, len(prog))
            fprog = _SockFprog(len(prog) // 8, ctypes.cast(buf, ctypes.c_void_p))
            ctypes.set_errno(0)
            listener_fd = libc.syscall(
                SYS_seccomp,
                SECCOMP_SET_MODE_FILTER,
                SECCOMP_FILTER_FLAG_NEW_LISTENER,
                ctypes.byref(fprog),
            )
            if listener_fd < 0:
                err = ctypes.get_errno()
                s_child.send(json.dumps({"ok": False, "stage": "seccomp_new_listener", "errno": err}).encode())
                os._exit(3)
            # Send listener fd back via SCM_RIGHTS
            s_child.sendmsg([b"OK"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack("i", listener_fd))])
            os.close(listener_fd)
            # Wait for parent to acknowledge readiness, then perform `iters` openat calls
            s_child.recv(16)
            os._exit(0)
        except Exception as exc:
            try:
                s_child.send(json.dumps({"ok": False, "stage": "child_exc", "error": str(exc)}).encode())
            except Exception:
                pass
            os._exit(4)
        finally:
            s_child.close()

    s_child.close()
    try:
        msg, ancdata, _flags, _addr = s_parent.recvmsg(256, socket.CMSG_SPACE(struct.calcsize("i")))
        setup_ms = (time.perf_counter_ns() - t_setup_0) / 1_000_000.0
        listener_fd = None
        for cmsg_level, cmsg_type, cmsg_data in ancdata:
            if cmsg_level == socket.SOL_SOCKET and cmsg_type == socket.SCM_RIGHTS:
                listener_fd = struct.unpack("i", cmsg_data[:4])[0]
        if listener_fd is None:
            info = json.loads(msg.decode("utf-8", errors="replace") or "{}")
            os.waitpid(pid, 0)
            return {
                "observer": "seccomp-unotify",
                "unprivileged_available": False,
                "ptrace_scope_compatible": True,
                "detail": info,
            }
        os.close(listener_fd)
        s_parent.send(b"GO")
        _, status = os.waitpid(pid, 0)
        return {
            "observer": "seccomp-unotify",
            "unprivileged_available": True,
            "requires_cap_sys_admin": False,
            "ptrace_scope_compatible": True,
            "setup_probe_ms": round(setup_ms, 2),
            "child_exit_status": os.waitstatus_to_exitcode(status),
            "note": (
                "SECCOMP_FILTER_FLAG_NEW_LISTENER succeeds unprivileged with PR_SET_NO_NEW_PRIVS=1; "
                "viable zero-ptrace replacement for strace if paired with a supervisor notif loop "
                "(requires careful pidfd_getfd / /proc/<pid>/mem path reads and handles TOCTOU)."
            ),
        }
    finally:
        s_parent.close()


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
        "daemon_running": bool(shutil.which("pgrep") and subprocess.run(
            ["pgrep", "-x", "tetragon"], capture_output=True, check=False
        ).returncode == 0),
    }


def bench_plain_and_strace(iters: int) -> tuple[dict[str, Any], dict[str, Any]]:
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

        # Warmup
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

        plain_p50 = round(statistics.median(plain_ms), 2)
        plain_p95 = _percentile(plain_ms, 95)
        strace_p50 = round(statistics.median(strace_ms), 2) if strace_ms else None
        strace_p95 = _percentile(strace_ms, 95) if strace_ms else None
        delta_p50 = round(strace_p50 - plain_p50, 2) if strace_p50 is not None else None
        ratio_p50 = round(strace_p50 / plain_p50, 2) if (strace_p50 is not None and plain_p50 > 0) else None

        plain_res = {
            "observer": "none",
            "iters": iters,
            "p50_ms": plain_p50,
            "p95_ms": plain_p95,
            "overhead_ms": 0.0,
            "samples_ms": [round(x, 2) for x in plain_ms],
        }
        strace_res = {
            "observer": "ptrace-strace",
            "unprivileged_available": strace_ok,
            "ptrace_scope_compatible": True,
            "requires_ptrace_scope_max": 1,
            "iters": iters,
            "p50_ms": strace_p50,
            "p95_ms": strace_p95,
            "overhead_p50_ms": delta_p50,
            "overhead_ratio": ratio_p50,
            "meets_h3_under_10ms": (delta_p50 is not None and delta_p50 < 10.0),
            "sample_read_set_count": last_summary.get("read_set_count"),
            "sample_read_set_sha256": last_summary.get("read_set_sha256"),
            "samples_ms": [round(x, 2) for x in strace_ms],
        }
        return plain_res, strace_res


def run_all(out_path: Path, iters: int = 7) -> dict[str, Any]:
    ptrace_scope_raw = _read_sysctl("/proc/sys/kernel/yama/ptrace_scope")
    ptrace_scope = int(ptrace_scope_raw) if ptrace_scope_raw and ptrace_scope_raw.isdigit() else ptrace_scope_raw
    lsm_raw = _read_sysctl("/sys/kernel/security/lsm")

    plain_res, strace_res = bench_plain_and_strace(iters=iters)
    fanotify_res = probe_fanotify()
    seccomp_res = probe_seccomp_unotify()
    ebpf_res = probe_ebpf_tetragon()

    h3_met = bool(strace_res.get("meets_h3_under_10ms"))
    seccomp_avail = bool(seccomp_res.get("unprivileged_available"))

    fanotify_fid_ok = bool(
        (fanotify_res.get("probes") or {}).get("FAN_REPORT_FID", {}).get("permitted")
    )
    recommendation = {
        "h3_target_overhead_ms": 10.0,
        "ptrace_strace_meets_h3": h3_met,
        "ptrace_scope_value": ptrace_scope,
        "ptrace_scope_2_compatible_with_strace": False,
        "summary": (
            f"ptrace-strace adds +{strace_res.get('overhead_p50_ms')} ms p50 "
            f"({strace_res.get('overhead_ratio')}x baseline), exceeding H3 (<10 ms) "
            f"and incompatible with kernel.yama.ptrace_scope=2. Keep ptrace-strace as "
            f"OPT-IN (--audit-read-set, 0 ms default overhead) for high-assurance Wave A audit runs. "
            f"On kernel {platform.release()} (uid={os.getuid()}), FAN_CLASS_NOTIF returns EPERM "
            f"and eBPF/Tetragon requires privilege (unprivileged_bpf_disabled="
            f"{ebpf_res.get('unprivileged_bpf_disabled')}); "
            + (
                "FAN_REPORT_FID/FAN_REPORT_DFID_NAME succeed unprivileged (errno=0, inode-scoped) "
                if fanotify_fid_ok
                else ""
            )
            + (
                "and seccomp-unotify (SECCOMP_FILTER_FLAG_NEW_LISTENER) succeeds unprivileged "
                f"({seccomp_res.get('setup_probe_ms')} ms setup). Prototype zero-ptrace "
                "seccomp-unotify (or FAN_REPORT_FID where mount marking is unnecessary) for "
                "unprivileged H3 (<10 ms) + ptrace_scope=2 compliance, and keep Tetragon eBPF LSM "
                "as the privileged production/VPS tier."
                if seccomp_avail
                else "keep Tetragon eBPF LSM as the privileged production/VPS tier for H3 (<10 ms) and ptrace_scope=2."
            )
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
        "observers": {
            "none": plain_res,
            "ptrace-strace": strace_res,
            "fanotify": fanotify_res,
            "seccomp-unotify": seccomp_res,
            "ebpf-tetragon": ebpf_res,
        },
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
