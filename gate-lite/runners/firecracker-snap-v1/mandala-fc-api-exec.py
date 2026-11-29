#!/usr/bin/env python3
"""Live Firecracker 1.15.1 API-socket snapshot restore + framed ttyS0 & virtio-blk workspace executor.

Restores a pre-warmed microVM snapshot via `PUT /snapshot/load` (`mem_backend: File`),
optionally attaches a per-run workspace via either:
  - `virtio-blk` ext4 overlay drive (`PATCH /drives/ws` + `MANDALA_WS_MOUNT_{RO,RW}` +
    `MANDALA_WS_UMOUNT` + `debugfs` extraction) for DMA-speed multi-MB workspaces, or
  - chunked hex-framed `ttyS0` (`MANDALA_WS_BEGIN`/`CHUNK`/`END`/`SYNC`) for tiny <=4 KiB
    workspaces or snapshots without a secondary `ws` drive,
executes arbitrary argv directly via static C `mandala-guest-init` `execvp` with cwd=`/workspace`,
tears down the ephemeral microVM via SIGKILL, and exits with the guest's exact exit code.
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

MAX_WS_BYTES_SERIAL = 2 * 1024 * 1024
MAX_WS_FILES_SERIAL = 128
MAX_WS_BYTES_BLK = 48 * 1024 * 1024
MAX_WS_FILES_BLK = 2048
VIRTIO_BLK_AUTO_THRESHOLD = 4096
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


def _collect_host_workspace(
    ws_dir: Path,
    *,
    max_files: int = MAX_WS_FILES_SERIAL,
    max_bytes: int = MAX_WS_BYTES_SERIAL,
) -> tuple[dict[str, bytes], int]:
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
            if len(files) >= max_files:
                raise ValueError(f"workspace exceeds max_files ({max_files})")
            data = fpath.read_bytes()
            if total_bytes + len(data) > max_bytes:
                raise ValueError(f"workspace exceeds max_bytes ({max_bytes})")
            files[rel] = data
            total_bytes += len(data)
    return files, total_bytes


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


def _push_workspace_serial(stdin, stdout, files: dict[str, bytes]) -> None:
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


def _apply_returned_files(ws_dir: Path, initial_files: dict[str, bytes], returned: dict[str, bytes]) -> dict[str, int]:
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


def _pull_and_apply_workspace_serial(stdin, stdout, ws_dir: Path, initial_files: dict[str, bytes]) -> dict[str, int]:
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
    return _apply_returned_files(ws_dir, initial_files, returned)


def _find_tool(name: str) -> str | None:
    return shutil.which(name) or (f"/usr/sbin/{name}" if Path(f"/usr/sbin/{name}").is_file() else None)


def _build_virtio_blk_image(files: dict[str, bytes], tmp_dir: Path, image_size_bytes: int) -> Path:
    mkfs = _find_tool("mkfs.ext4")
    if not mkfs:
        raise FileNotFoundError("mkfs.ext4 required for virtio-blk workspace transport")
    stage = tmp_dir / "stage"
    stage.mkdir(parents=True, exist_ok=True)
    for rel, data in files.items():
        dst = stage / _validate_relpath(rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
    img = tmp_dir / "ws.ext4"
    with img.open("wb") as fh:
        fh.truncate(image_size_bytes)
    subprocess.run(
        [mkfs, "-q", "-F", "-O", "^has_journal", "-d", str(stage), str(img)],
        check=True,
        capture_output=True,
        text=True,
    )
    return img


def _extract_virtio_blk_image(img: Path, tmp_dir: Path, ws_dir: Path, initial_files: dict[str, bytes]) -> dict[str, int]:
    debugfs = _find_tool("debugfs")
    if not debugfs:
        raise FileNotFoundError("debugfs required for virtio-blk rw workspace extraction")
    ext_dir = tmp_dir / "extracted"
    ext_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [debugfs, "-R", f"rdump / {ext_dir}", str(img)],
        check=True,
        capture_output=True,
        text=True,
    )
    returned: dict[str, bytes] = {}
    ext_resolved = ext_dir.resolve()
    total_bytes = 0
    for root, dirs, filenames in os.walk(ext_resolved, followlinks=False):
        dirs[:] = sorted(
            d for d in dirs if d not in ("lost+found", ".git") and not (Path(root) / d).is_symlink()
        )
        for fname in sorted(filenames):
            fpath = Path(root) / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            rel = fpath.relative_to(ext_resolved).as_posix()
            _validate_relpath(rel)
            if len(returned) >= MAX_WS_FILES_BLK:
                raise ValueError(f"extracted workspace exceeds MAX_WS_FILES_BLK ({MAX_WS_FILES_BLK})")
            data = fpath.read_bytes()
            if total_bytes + len(data) > MAX_WS_BYTES_BLK:
                raise ValueError(f"extracted workspace exceeds MAX_WS_BYTES_BLK ({MAX_WS_BYTES_BLK})")
            returned[rel] = data
            total_bytes += len(data)
    return _apply_returned_files(ws_dir, initial_files, returned)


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
    ws_transport: str = "auto",
) -> tuple[int, bytes]:
    argv_bytes = ("\x00".join([program, *args]) + "\x00").encode("utf-8")
    cmd_line = f"MANDALA_EXEC {argv_bytes.hex()}\n".encode("ascii")

    ws_tpl = vmstate.parent / "ws_template.ext4"
    blk_capable = ws_tpl.is_file() and _find_tool("mkfs.ext4") is not None and _find_tool("debugfs") is not None
    ws_files: dict[str, bytes] | None = None
    ws_total = 0
    if workspace is not None and workspace.is_dir():
        max_f = MAX_WS_FILES_BLK if (blk_capable and ws_transport != "ttyS0") else MAX_WS_FILES_SERIAL
        max_b = MAX_WS_BYTES_BLK if (blk_capable and ws_transport != "ttyS0") else MAX_WS_BYTES_SERIAL
        ws_files, ws_total = _collect_host_workspace(workspace, max_files=max_f, max_bytes=max_b)

    use_virtio_blk = False
    if workspace is not None and workspace.is_dir() and blk_capable:
        if ws_transport == "virtio-blk":
            use_virtio_blk = True
        elif ws_transport == "auto" and ws_total > VIRTIO_BLK_AUTO_THRESHOLD:
            use_virtio_blk = True

    tmp_base = "/dev/shm" if (use_virtio_blk and os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK)) else None
    with tempfile.TemporaryDirectory(prefix="mandala-fc-api-", dir=tmp_base) as tmp:
        tmp_path = Path(tmp)
        sock = tmp_path / "fc.sock"
        ws_img: Path | None = None
        if use_virtio_blk:
            ws_img = _build_virtio_blk_image(ws_files or {}, tmp_path, ws_tpl.stat().st_size)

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
                    "resume_vm": not use_virtio_blk,
                },
            )
            if st >= 300:
                raise RuntimeError(f"firecracker /snapshot/load failed ({st}): {body}")

            if use_virtio_blk and ws_img is not None:
                st, body = _fc_api(
                    sock,
                    "PATCH",
                    "/drives/ws",
                    {"drive_id": "ws", "path_on_host": str(ws_img)},
                )
                if st >= 300:
                    raise RuntimeError(f"firecracker PATCH /drives/ws failed ({st}): {body}")
                st, body = _fc_api(sock, "PATCH", "/vm", {"state": "Resumed"})
                if st >= 300:
                    raise RuntimeError(f"firecracker PATCH /vm Resumed failed ({st}): {body}")

            assert proc.stdin is not None and proc.stdout is not None
            if use_virtio_blk:
                proc.stdin.write(b"MANDALA_WS_MOUNT_RW\n" if rw else b"MANDALA_WS_MOUNT_RO\n")
                proc.stdin.flush()
                _read_ws_ack(proc.stdout)
            elif ws_files:
                _push_workspace_serial(proc.stdin, proc.stdout, ws_files)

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

            if use_virtio_blk:
                proc.stdin.write(b"MANDALA_WS_UMOUNT\n")
                proc.stdin.flush()
                _read_ws_ack(proc.stdout)
            elif rw and workspace is not None and workspace.is_dir():
                _pull_and_apply_workspace_serial(proc.stdin, proc.stdout, workspace, ws_files or {})

            # Terminate microVM cleanly BEFORE extracting ext4 image on host
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass

            if use_virtio_blk and rw and ws_img is not None and workspace is not None and workspace.is_dir():
                _extract_virtio_blk_image(ws_img, tmp_path, workspace, ws_files or {})

            return exit_code, bytes.fromhex(out_hex) if out_hex else b""
        finally:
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
    ap.add_argument("--ws-transport", default="auto", choices=("auto", "virtio-blk", "ttyS0"))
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
        ws_transport=args.ws_transport,
    )
    if out_bytes:
        sys.stdout.buffer.write(out_bytes)
        sys.stdout.buffer.flush()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
