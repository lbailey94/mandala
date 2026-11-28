#!/usr/bin/env python3
"""Live Firecracker 1.15.1 API-socket snapshot restore + framed ttyS0 guest & workspace executor.

Restores a pre-warmed microVM snapshot via `PUT /snapshot/load` (`mem_backend: File`,
`resume_vm: true`), optionally syncs a bounded host workspace into `/workspace` over
chunked hex-framed ttyS0 (zero host mount, zero shell interpolation), executes arbitrary
argv directly via static C `mandala-guest-init` `execvp` with cwd=`/workspace`, optionally
syncs modified regular files back to host when `rw=True`, tears down the ephemeral microVM
via SIGKILL, and exits with the guest's exact exit code.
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

MAX_WS_BYTES = 2 * 1024 * 1024
MAX_WS_FILES = 128
CHUNK_RAW_BYTES = 1024  # 2048 hex chars + prefix < 4096B Linux N_TTY ICANON limit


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


def _validate_relpath(rel: str) -> Path:
    if not rel or rel.startswith("/") or "\x00" in rel:
        raise ValueError(f"invalid workspace relpath: {rel!r}")
    p = Path(rel)
    if p.is_absolute() or any(part in ("", ".", "..") for part in p.parts):
        raise ValueError(f"workspace path traversal refused: {rel!r}")
    if p.parts[0] == ".git":
        raise ValueError(f"refusing to sync .git metadata: {rel!r}")
    return p


def _collect_host_workspace(ws_dir: Path) -> dict[str, bytes]:
    """Collect regular non-symlink files (excluding .git) within bounded KVM limits."""
    files: dict[str, bytes] = {}
    total_bytes = 0
    ws_resolved = ws_dir.resolve()
    for root, dirs, filenames in os.walk(ws_resolved, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != ".git" and not (Path(root) / d).is_symlink())
        for fname in sorted(filenames):
            fpath = Path(root) / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            rel = fpath.relative_to(ws_resolved).as_posix()
            _validate_relpath(rel)
            if len(files) >= MAX_WS_FILES:
                raise ValueError(f"workspace exceeds MAX_WS_FILES ({MAX_WS_FILES})")
            data = fpath.read_bytes()
            if total_bytes + len(data) > MAX_WS_BYTES:
                raise ValueError(f"workspace exceeds MAX_WS_BYTES ({MAX_WS_BYTES})")
            files[rel] = data
            total_bytes += len(data)
    return files


def _read_ws_ack(stdout) -> None:
    while True:
        raw = stdout.readline()
        if not raw:
            raise RuntimeError("microVM closed ttyS0 during workspace transfer")
        line = raw.decode("utf-8", errors="replace").strip()
        if line == "MANDALA_WS_OK":
            return
        if line == "MANDALA_WS_ERR":
            raise RuntimeError("microVM rejected workspace frame (MANDALA_WS_ERR)")


def _push_workspace(stdin, stdout, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        rel_hex = rel.encode("utf-8").hex()
        stdin.write(f"MANDALA_WS_BEGIN {rel_hex}\n".encode("ascii"))
        stdin.flush()
        _read_ws_ack(stdout)
        for off in range(0, len(data), CHUNK_RAW_BYTES):
            chunk_hex = data[off : off + CHUNK_RAW_BYTES].hex()
            stdin.write(f"MANDALA_WS_CHUNK {chunk_hex}\n".encode("ascii"))
            stdin.flush()
            _read_ws_ack(stdout)
        stdin.write(b"MANDALA_WS_END\n")
        stdin.flush()
        _read_ws_ack(stdout)


def _pull_and_apply_workspace(stdin, stdout, ws_dir: Path, initial_files: dict[str, bytes]) -> dict[str, int]:
    stdin.write(b"MANDALA_WS_SYNC\n")
    stdin.flush()
    returned: dict[str, bytes] = {}
    while True:
        raw = stdout.readline()
        if not raw:
            raise RuntimeError("microVM closed ttyS0 before MANDALA_WS_DONE")
        line = raw.decode("utf-8", errors="replace").strip()
        if line == "MANDALA_WS_DONE":
            break
        if line.startswith("MANDALA_WS_FILE "):
            rest = line[16:]
            rel_hex, _, data_hex = rest.partition(" ")
            rel = bytes.fromhex(rel_hex).decode("utf-8")
            _validate_relpath(rel)
            returned[rel] = bytes.fromhex(data_hex) if data_hex else b""

    ws_resolved = ws_dir.resolve()
    written = 0
    deleted = 0
    bytes_out = 0
    for rel, data in returned.items():
        rel_p = _validate_relpath(rel)
        target = (ws_resolved / rel_p).resolve()
        if ws_resolved not in target.parents:
            raise ValueError(f"resolved writeback target escapes workspace: {rel!r}")
        if initial_files.get(rel) != data or not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            written += 1
        bytes_out += len(data)

    for old_rel in initial_files:
        if old_rel not in returned:
            old_target = (ws_resolved / _validate_relpath(old_rel)).resolve()
            if ws_resolved in old_target.parents and old_target.is_file() and not old_target.is_symlink():
                old_target.unlink()
                deleted += 1

    return {"files_out": len(returned), "written": written, "deleted": deleted, "bytes_out": bytes_out}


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
    workspace: Path | None = None,
    rw: bool = False,
) -> tuple[int, bytes]:
    argv_bytes = ("\x00".join([program, *args]) + "\x00").encode("utf-8")
    cmd_line = f"MANDALA_EXEC {argv_bytes.hex()}\n".encode("ascii")

    ws_files: dict[str, bytes] | None = None
    if workspace is not None and workspace.is_dir():
        ws_files = _collect_host_workspace(workspace)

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
            if ws_files:
                _push_workspace(proc.stdin, proc.stdout, ws_files)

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

            if rw and workspace is not None and workspace.is_dir():
                _pull_and_apply_workspace(proc.stdin, proc.stdout, workspace, ws_files or {})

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
    ws_str = str(payload.get("workspace") or "").strip()
    rc, out_bytes = exec_in_snapshot(
        fc_bin=args.fc_bin,
        vmstate=Path(args.vmstate),
        mem_snap=Path(args.mem),
        program=str(payload["program"]),
        args=[str(a) for a in (payload.get("args") or [])],
        cpuset=args.cpuset or os.environ.get("MANDALA_FC_CPUSET") or None,
        timeout_s=args.timeout_s,
        workspace=Path(ws_str) if ws_str else None,
        rw=bool(payload.get("rw", False)),
    )
    if out_bytes:
        sys.stdout.buffer.write(out_bytes)
        sys.stdout.buffer.flush()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
