#!/usr/bin/env python3
"""Live Firecracker 1.15.1 API-socket snapshot restore + framed ttyS0 guest executor.

Restores a pre-warmed microVM snapshot via `PUT /snapshot/load` (`mem_backend: File`,
`resume_vm: true`), sends a hex-encoded NUL-separated argv payload over console ttyS0
to `mandala-guest-init` (zero shell interpolation), writes decoded guest output to
stdout, tears down the ephemeral microVM, and exits with the guest's exact exit code.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _fc_api(sock: Path, method: str, path: str, body: dict) -> tuple[int, str]:
    raw = json.dumps(body).encode("utf-8")
    req = (
        f"{method} {path} HTTP/1.1\r\n"
        f"Host: localhost\r\n"
        f"Content-Type: application/json\r\n"
        f"Accept: application/json\r\n"
        f"Content-Length: {len(raw)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii") + raw
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10.0)
    try:
        s.connect(str(sock))
        s.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        header, _, payload = buf.partition(b"\r\n\r\n")
        header_lines = header.decode("ascii", errors="replace").split("\r\n")
        parts = header_lines[0].split(" ", 2) if header_lines else []
        status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 500
        content_len = 0
        for line in header_lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip().lower() == "content-length" and v.strip().isdigit():
                    content_len = int(v.strip())
                    break
        while status != 204 and len(payload) < content_len:
            chunk = s.recv(4096)
            if not chunk:
                break
            payload += chunk
    finally:
        s.close()
    return status, payload.decode("utf-8", errors="replace")


def _wait_socket(sock: Path, timeout_s: float = 5.0) -> None:
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        if sock.exists():
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(str(sock))
                s.close()
                return
            except OSError:
                pass
        time.sleep(0.001)
    raise TimeoutError(f"firecracker api socket did not appear: {sock}")


def exec_in_snapshot(
    *,
    fc_bin: str,
    vmstate: Path,
    mem_snap: Path,
    program: str,
    args: list[str],
    cpuset: str | None = None,
    timeout_s: float = 15.0,
    on_spawn=None,
) -> tuple[int, bytes]:
    argv_bytes = ("\x00".join([program, *args]) + "\x00").encode("utf-8")
    cmd_line = f"MANDALA_EXEC {argv_bytes.hex()}\n".encode("ascii")

    with tempfile.TemporaryDirectory(prefix="mandala-fc-api-") as tmp:
        sock = Path(tmp) / "fc.sock"
        cmd = [fc_bin, "--api-sock", str(sock), "--id", f"mandala-{os.getpid()}"]
        if cpuset:
            taskset = shutil.which("taskset")
            if taskset:
                cmd = [taskset, "-c", cpuset, *cmd]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
        )
        if on_spawn:
            try:
                on_spawn(proc.pid, os.getpgid(proc.pid), None)
            except OSError:
                pass
        try:
            _wait_socket(sock, timeout_s=5.0)
            st, body = _fc_api(
                sock,
                "PUT",
                "/snapshot/load",
                {
                    "snapshot_path": str(vmstate),
                    "mem_backend": {"backend_path": str(mem_snap), "backend_type": "File"},
                    "enable_diff_snapshots": False,
                    "resume_vm": True,
                },
            )
            if st >= 300:
                raise RuntimeError(f"firecracker /snapshot/load failed ({st}): {body}")

            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(cmd_line)
            proc.stdin.flush()

            out_hex = ""
            exit_code = None
            deadline = time.perf_counter() + timeout_s
            while time.perf_counter() < deadline:
                raw_line = proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if line.startswith("MANDALA_OUT "):
                    out_hex = line[12:].strip()
                elif line.startswith("MANDALA_EXIT "):
                    exit_code = int(line[13:].strip())
                    break
            if exit_code is None:
                raise TimeoutError("microVM did not emit MANDALA_EXIT within timeout")
            return exit_code, bytes.fromhex(out_hex) if out_hex else b""
        finally:
            # Ephemeral read-only snapshot microVM is finished; SIGKILL avoids Firecracker's SIGTERM wait.
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fc-bin", required=True)
    ap.add_argument("--vmstate", required=True)
    ap.add_argument("--mem", required=True)
    ap.add_argument("--payload", required=True)
    ap.add_argument("--cpuset", default=None)
    ap.add_argument("--timeout-s", type=float, default=15.0)
    args = ap.parse_args(argv)

    payload = json.loads(Path(args.payload).read_text(encoding="utf-8"))
    rc, out_bytes = exec_in_snapshot(
        fc_bin=args.fc_bin,
        vmstate=Path(args.vmstate),
        mem_snap=Path(args.mem),
        program=str(payload["program"]),
        args=[str(a) for a in (payload.get("args") or [])],
        cpuset=args.cpuset or os.environ.get("MANDALA_FC_CPUSET") or None,
        timeout_s=args.timeout_s,
    )
    if out_bytes:
        sys.stdout.buffer.write(out_bytes)
        sys.stdout.buffer.flush()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
