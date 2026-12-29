#!/usr/bin/env python3
"""Live Firecracker 1.15.1 API-socket snapshot restore + AF_VSOCK / ttyS0 & virtio-blk executor.

Restores a pre-warmed microVM snapshot via `PUT /snapshot/load` (`mem_backend: File`),
connects to the guest PID 1 agent (`mandala-guest-init`) via:
  - Native Firecracker hybrid `AF_VSOCK` (`tmp_path/vsock.sock`, `CONNECT 5252`, binary
    length-prefixed frames — zero 16550 UART bottleneck, zero hex overhead), or
  - Automatic `ttyS0` hex-framed fallback when `vsock.sock` is absent or `--control-transport ttyS0`,
optionally attaches a per-run workspace via either:
  - `virtio-blk` ext4 overlay drive (`PATCH /drives/ws` + `MS_RDONLY`/`RW` + `debugfs`)
    for DMA-speed multi-MB workspaces, or
  - binary `OP_WS_PUT`/`OP_WS_SYNC` over `AF_VSOCK` (or chunked hex over `ttyS0`) for tiny
    `<=4 KiB` workspaces or snapshots without a secondary `ws` drive,
executes arbitrary argv directly via static C `mandala-guest-init` `execvp` with cwd=`/workspace`,
tears down the ephemeral microVM via SIGKILL, and exits with the guest's exact exit code.
"""
from __future__ import annotations

import argparse
import json
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MAX_WS_BYTES_SERIAL = 2 * 1024 * 1024
MAX_WS_FILES_SERIAL = 128
MAX_WS_BYTES_VSOCK = 8 * 1024 * 1024
MAX_WS_FILES_VSOCK = 1024
MAX_WS_BYTES_BLK = 48 * 1024 * 1024
MAX_WS_FILES_BLK = 2048
VIRTIO_BLK_AUTO_THRESHOLD = 4096
CHUNK_RAW_BYTES = 1024  # 2048 hex chars + prefix < 4096B Linux N_TTY ICANON limit

MANDALA_VSOCK_PORT = 5252
MANDALA_VSOCK_EGRESS_PORT = 5253
MANDALA_EGRESS_HTTP_PORT = 8080
OP_EXEC = 0x01
OP_WS_MOUNT_RO = 0x02
OP_WS_MOUNT_RW = 0x03
OP_WS_UMOUNT = 0x04
OP_WS_PUT = 0x05
OP_WS_SYNC = 0x06
OP_PING = 0x07
OP_SEED_RNG = 0x08
OP_EGRESS_PROXY_ON = 0x09
OP_SET_TIME = 0x0a

RESP_OK = 0x80
RESP_EXEC = 0x81
RESP_WS_FILE = 0x82
RESP_WS_DONE = 0x83
RESP_ERR = 0xFF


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
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.connect(str(sock))
                return
            except OSError:
                pass
            finally:
                s.close()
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
            if fname == ".git":
                continue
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


# ==================== AF_VSOCK binary transport ====================

def _recv_exact(sock: socket.socket, n: int) -> bytes:
    chunks: list[bytes] = []
    got = 0
    while got < n:
        part = sock.recv(n - got)
        if not part:
            raise EOFError("vsock peer closed stream")
        chunks.append(part)
        got += len(part)
    return b"".join(chunks)


def _connect_vsock(vsock_uds: Path, port: int = MANDALA_VSOCK_PORT, timeout_s: float = 2.0) -> socket.socket:
    deadline = time.perf_counter() + timeout_s
    last_err: Exception | None = None
    while time.perf_counter() < deadline:
        if vsock_uds.exists():
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(min(1.0, max(0.05, deadline - time.perf_counter())))
            try:
                s.connect(str(vsock_uds))
                s.sendall(f"CONNECT {port}\n".encode("ascii"))
                line = b""
                while not line.endswith(b"\n") and len(line) < 128:
                    ch = s.recv(1)
                    if not ch:
                        break
                    line += ch
                if line.startswith(b"OK "):
                    return s
                last_err = RuntimeError(f"vsock handshake rejected: {line!r}")
                s.close()
            except OSError as exc:
                last_err = exc
                s.close()
        time.sleep(0.001)
    raise RuntimeError(f"failed to connect Firecracker vsock ({vsock_uds} port {port}): {last_err}")


def _vsock_send_frame(sock: socket.socket, op: int, payload: bytes = b"") -> None:
    sock.sendall(struct.pack("!BI", op, len(payload)) + payload)


def _vsock_recv_frame(sock: socket.socket) -> tuple[int, bytes]:
    hdr = _recv_exact(sock, 5)
    op, length = struct.unpack("!BI", hdr)
    payload = _recv_exact(sock, length) if length > 0 else b""
    return op, payload


def _vsock_expect_ok(sock: socket.socket, context: str) -> bytes:
    op, payload = _vsock_recv_frame(sock)
    if op != RESP_OK:
        raise RuntimeError(f"microVM vsock rejected {context} (op=0x{op:02x})")
    return payload


def _push_workspace_vsock(sock: socket.socket, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        rel_b = rel.encode("utf-8")
        frame = struct.pack("!H", len(rel_b)) + rel_b + data
        _vsock_send_frame(sock, OP_WS_PUT, frame)
        _vsock_expect_ok(sock, f"WS_PUT {rel}")


def _pull_and_apply_workspace_vsock(
    sock: socket.socket,
    ws_dir: Path,
    initial_files: dict[str, bytes],
) -> dict[str, int]:
    _vsock_send_frame(sock, OP_WS_SYNC)
    returned: dict[str, bytes] = {}
    while True:
        op, payload = _vsock_recv_frame(sock)
        if op == RESP_WS_DONE:
            break
        if op != RESP_WS_FILE or len(payload) < 2:
            raise RuntimeError(f"unexpected vsock WS_SYNC frame: op=0x{op:02x}")
        (rlen,) = struct.unpack("!H", payload[:2])
        rel = payload[2 : 2 + rlen].decode("utf-8")
        _validate_relpath(rel)
        returned[rel] = payload[2 + rlen :]
    return _apply_returned_files(ws_dir, initial_files, returned)


# ==================== Serial (ttyS0) fallback transport ====================

class _TimedLineReader:
    """Chunk-buffered deadline-enforcing line reader for ttyS0 pipes."""

    def __init__(self, stream):
        self._fd = stream.fileno()
        self._buf = bytearray()

    def readline(self, deadline: float) -> bytes:
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1:
                line = bytes(self._buf[: nl + 1])
                del self._buf[: nl + 1]
                return line
            rem = deadline - time.perf_counter()
            if rem <= 0:
                raise TimeoutError("microVM ttyS0 read timed out")
            rlist, _, _ = select.select([self._fd], [], [], rem)
            if not rlist:
                raise TimeoutError("microVM ttyS0 read timed out")
            chunk = os.read(self._fd, 65536)
            if not chunk:
                line = bytes(self._buf)
                self._buf.clear()
                return line
            self._buf.extend(chunk)


def _read_ws_ack(reader: _TimedLineReader, deadline: float) -> None:
    while True:
        raw = reader.readline(deadline)
        if not raw:
            raise RuntimeError("microVM closed ttyS0 during workspace transfer")
        line = raw.decode("utf-8", errors="replace").strip()
        if line == "MANDALA_WS_OK":
            return
        if line == "MANDALA_WS_ERR":
            raise RuntimeError("microVM rejected workspace frame (MANDALA_WS_ERR)")


def _push_workspace_serial(stdin, reader: _TimedLineReader, files: dict[str, bytes], deadline: float) -> None:
    for rel, data in files.items():
        rel_hex = rel.encode("utf-8").hex()
        stdin.write(f"MANDALA_WS_BEGIN {rel_hex}\n".encode("ascii"))
        stdin.flush()
        _read_ws_ack(reader, deadline)
        for off in range(0, len(data), CHUNK_RAW_BYTES):
            chunk_hex = data[off : off + CHUNK_RAW_BYTES].hex()
            stdin.write(f"MANDALA_WS_CHUNK {chunk_hex}\n".encode("ascii"))
            stdin.flush()
            _read_ws_ack(reader, deadline)
        stdin.write(b"MANDALA_WS_END\n")
        stdin.flush()
        _read_ws_ack(reader, deadline)


def _pull_and_apply_workspace_serial(
    stdin,
    reader: _TimedLineReader,
    ws_dir: Path,
    initial_files: dict[str, bytes],
    deadline: float,
) -> dict[str, int]:
    stdin.write(b"MANDALA_WS_SYNC\n")
    stdin.flush()
    returned: dict[str, bytes] = {}
    while True:
        raw = reader.readline(deadline)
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


# ==================== virtio-blk ext4 workspace helpers ====================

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


def _load_vsock_egress_proxy_cls():
    import importlib.util  # noqa: PLC0415

    proxy_path = Path(__file__).resolve().parents[2] / "tools" / "mandala-vsock-egress-proxy.py"
    if not proxy_path.is_file():
        raise FileNotFoundError(f"vsock egress proxy missing: {proxy_path}")
    spec = importlib.util.spec_from_file_location("_mandala_vsock_egress_proxy", str(proxy_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import {proxy_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.VsockEgressProxy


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
    control_transport: str | None = None,
    egress_allow: list[str] | None = None,
    egress_log: Path | None = None,
    egress_port: int = MANDALA_VSOCK_EGRESS_PORT,
    stats_out: dict | None = None,
) -> tuple[int, bytes]:
    t_total = time.perf_counter()
    ctrl_req = (control_transport or os.environ.get("MANDALA_FC_CONTROL_TRANSPORT") or "auto").strip()
    if ctrl_req not in ("auto", "vsock", "ttyS0"):
        raise ValueError(f"invalid control_transport: {ctrl_req!r}")

    argv_bytes = ("\x00".join([program, *args]) + "\x00").encode("utf-8")

    ws_tpl = vmstate.parent / "ws_template.ext4"
    blk_capable = ws_tpl.is_file() and _find_tool("mkfs.ext4") is not None and _find_tool("debugfs") is not None
    ws_files: dict[str, bytes] | None = None
    ws_total = 0
    if workspace is not None and workspace.is_dir():
        if blk_capable and ws_transport not in ("ttyS0", "vsock"):
            max_f, max_b = MAX_WS_FILES_BLK, MAX_WS_BYTES_BLK
        elif ws_transport == "vsock" or ctrl_req == "vsock":
            max_f, max_b = MAX_WS_FILES_VSOCK, MAX_WS_BYTES_VSOCK
        else:
            max_f, max_b = MAX_WS_FILES_SERIAL, MAX_WS_BYTES_SERIAL
        ws_files, ws_total = _collect_host_workspace(workspace, max_files=max_f, max_bytes=max_b)

    use_virtio_blk = False
    if workspace is not None and workspace.is_dir() and blk_capable:
        if ws_transport == "virtio-blk":
            use_virtio_blk = True
        elif ws_transport == "auto" and (not rw or ws_total > VIRTIO_BLK_AUTO_THRESHOLD):
            # Enforce kernel-level MS_RDONLY (/workspace EROFS) whenever rw=False.
            use_virtio_blk = True

    tmp_base = "/dev/shm" if (os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK)) else None
    with tempfile.TemporaryDirectory(prefix="mandala-fc-api-", dir=tmp_base) as tmp:
        tmp_path = Path(tmp)
        sock = tmp_path / "fc.sock"
        vsock_uds = tmp_path / "vsock.sock"
        ws_img: Path | None = None
        if use_virtio_blk:
            ws_img = _build_virtio_blk_image(ws_files or {}, tmp_path, ws_tpl.stat().st_size)

        cmd = [fc_bin, "--api-sock", str(sock), "--id", f"mandala-{os.getpid()}-{time.monotonic_ns() & 0xFFFF}"]
        if cpuset:
            taskset = shutil.which("taskset")
            if taskset:
                cmd = [taskset, "-c", cpuset, *cmd]
        proc = subprocess.Popen(
            cmd,
            cwd=str(tmp_path),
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
        egress_proxy = None
        if egress_allow is not None:
            if egress_log is None:
                raise ValueError("egress_log is required when egress_allow is provided")
            proxy_cls = _load_vsock_egress_proxy_cls()
            egress_proxy = proxy_cls(
                vsock_uds=vsock_uds,
                port=egress_port,
                allow=list(egress_allow),
                log_path=egress_log,
            )
            egress_proxy.start()
        vsock_conn: socket.socket | None = None
        try:
            _wait_socket(sock, timeout_s=5.0)
            t_load = time.perf_counter()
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
            load_ms = (time.perf_counter() - t_load) * 1000.0

            used_control = "ttyS0"
            if ctrl_req in ("auto", "vsock") and vsock_uds.exists():
                try:
                    vsock_conn = _connect_vsock(vsock_uds, MANDALA_VSOCK_PORT, timeout_s=2.0)
                    used_control = "vsock"
                except Exception:
                    if ctrl_req == "vsock":
                        raise
                    vsock_conn = None
            elif ctrl_req == "vsock":
                raise RuntimeError(f"vsock requested but {vsock_uds} was not created by snapshot")

            t_exec = time.perf_counter()
            egress_bridge_active = bool(egress_proxy is not None and egress_allow)
            if vsock_conn is not None:
                vsock_conn.settimeout(timeout_s)
                try:
                    # X-Synthesis #066: inject 64B fresh host CSPRNG entropy before guest workload
                    _vsock_send_frame(vsock_conn, OP_SEED_RNG, os.urandom(64))
                    _vsock_expect_ok(vsock_conn, "SEED_RNG")

                    # Sync guest CLOCK_REALTIME to host UTC so TLS cert validity uses live time
                    now_ns = time.time_ns()
                    _vsock_send_frame(
                        vsock_conn,
                        OP_SET_TIME,
                        struct.pack("!QI", now_ns // 1_000_000_000, now_ns % 1_000_000_000),
                    )
                    _vsock_expect_ok(vsock_conn, "SET_TIME")

                    if egress_bridge_active:
                        _vsock_send_frame(
                            vsock_conn,
                            OP_EGRESS_PROXY_ON,
                            struct.pack("!HI", MANDALA_EGRESS_HTTP_PORT, int(egress_port)),
                        )
                        _vsock_expect_ok(vsock_conn, "EGRESS_PROXY_ON")

                    if use_virtio_blk:
                        _vsock_send_frame(vsock_conn, OP_WS_MOUNT_RW if rw else OP_WS_MOUNT_RO)
                        _vsock_expect_ok(vsock_conn, "WS_MOUNT")
                    elif ws_files:
                        _push_workspace_vsock(vsock_conn, ws_files)

                    _vsock_send_frame(vsock_conn, OP_EXEC, argv_bytes)
                    op, resp_payload = _vsock_recv_frame(vsock_conn)
                    if op != RESP_EXEC or len(resp_payload) < 4:
                        raise RuntimeError(f"unexpected vsock EXEC response (op=0x{op:02x}, len={len(resp_payload)})")
                    (exit_code,) = struct.unpack("!i", resp_payload[:4])
                    out_bytes = resp_payload[4:]

                    if use_virtio_blk:
                        _vsock_send_frame(vsock_conn, OP_WS_UMOUNT)
                        _vsock_expect_ok(vsock_conn, "WS_UMOUNT")
                    elif rw and workspace is not None and workspace.is_dir():
                        _pull_and_apply_workspace_vsock(vsock_conn, workspace, ws_files or {})
                except socket.timeout as exc:
                    raise TimeoutError("microVM vsock exec timed out") from exc
                finally:
                    try:
                        vsock_conn.close()
                    except OSError:
                        pass
                    vsock_conn = None
            else:
                assert proc.stdin is not None and proc.stdout is not None
                reader = _TimedLineReader(proc.stdout)
                deadline = time.perf_counter() + timeout_s
                proc.stdin.write(f"MANDALA_SEED_RNG {os.urandom(64).hex()}\n".encode("ascii"))
                proc.stdin.flush()
                _read_ws_ack(reader, deadline)

                if egress_bridge_active:
                    proc.stdin.write(
                        f"MANDALA_EGRESS_PROXY_ON {MANDALA_EGRESS_HTTP_PORT} {int(egress_port)}\n".encode("ascii")
                    )
                    proc.stdin.flush()
                    _read_ws_ack(reader, deadline)

                if use_virtio_blk:
                    proc.stdin.write(b"MANDALA_WS_MOUNT_RW\n" if rw else b"MANDALA_WS_MOUNT_RO\n")
                    proc.stdin.flush()
                    _read_ws_ack(reader, deadline)
                elif ws_files:
                    _push_workspace_serial(proc.stdin, reader, ws_files, deadline)

                cmd_line = f"MANDALA_EXEC {argv_bytes.hex()}\n".encode("ascii")
                proc.stdin.write(cmd_line)
                proc.stdin.flush()

                out_hex = ""
                exit_code = None
                while time.perf_counter() < deadline:
                    raw_line = reader.readline(deadline)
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
                out_bytes = bytes.fromhex(out_hex) if out_hex else b""

                if use_virtio_blk:
                    proc.stdin.write(b"MANDALA_WS_UMOUNT\n")
                    proc.stdin.flush()
                    _read_ws_ack(reader, deadline)
                elif rw and workspace is not None and workspace.is_dir():
                    _pull_and_apply_workspace_serial(proc.stdin, reader, workspace, ws_files or {}, deadline)

            exec_ms = (time.perf_counter() - t_exec) * 1000.0

            # Terminate microVM cleanly BEFORE extracting ext4 image on host
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass

            if use_virtio_blk and rw and ws_img is not None and workspace is not None and workspace.is_dir():
                _extract_virtio_blk_image(ws_img, tmp_path, workspace, ws_files or {})

            if stats_out is not None:
                stats_out.update(
                    {
                        "control_transport": used_control,
                        "ws_transport": (
                            "virtio-blk"
                            if use_virtio_blk
                            else (used_control if ws_files else "none")
                        ),
                        "rng_reseeded": True,
                        "egress_http_proxy": (
                            f"http://127.0.0.1:{MANDALA_EGRESS_HTTP_PORT}" if egress_bridge_active else None
                        ),
                        "load_ms": round(load_ms, 2),
                        "exec_ms": round(exec_ms, 2),
                        "total_ms": round((time.perf_counter() - t_total) * 1000.0, 2),
                    }
                )
            return exit_code, out_bytes
        finally:
            if vsock_conn is not None:
                try:
                    vsock_conn.close()
                except OSError:
                    pass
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
            if egress_proxy is not None:
                egress_proxy.stop()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fc-bin", required=True)
    ap.add_argument("--vmstate", required=True)
    ap.add_argument("--mem", required=True)
    ap.add_argument("--payload", required=True)
    ap.add_argument("--cpuset", default=None)
    ap.add_argument("--timeout-s", type=float, default=15.0)
    ap.add_argument("--ws-transport", default="auto", choices=("auto", "virtio-blk", "vsock", "ttyS0"))
    ap.add_argument("--control-transport", default=None, choices=("auto", "vsock", "ttyS0"))
    ap.add_argument("--egress-allow", action="append", default=None)
    ap.add_argument("--egress-log", default=None)
    args = ap.parse_args(argv)

    payload = json.loads(Path(args.payload).read_text(encoding="utf-8"))
    ws_str = str(payload.get("workspace") or "").strip()
    egress_allow = args.egress_allow if args.egress_allow is not None else (
        list(payload.get("egress") or []) if payload.get("net") else None
    )
    egress_log_raw = args.egress_log or os.environ.get("MANDALA_EGRESS_LOG")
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
        control_transport=args.control_transport,
        egress_allow=egress_allow,
        egress_log=Path(egress_log_raw) if egress_log_raw else None,
    )
    if out_bytes:
        sys.stdout.buffer.write(out_bytes)
        sys.stdout.buffer.flush()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
