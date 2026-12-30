"""Zero-ptrace read-set observer prototypes (stdlib + ctypes) for Linux x86_64.

Implements real syscall-level prototypes for:
  1. `seccomp-unotify` (`SECCOMP_SET_MODE_FILTER` + `SECCOMP_FILTER_FLAG_NEW_LISTENER`)
     intercepting `openat` / `openat2`, reading child pathname memory via
     `process_vm_readv` (with `/proc/<pid>/mem` fallback), validating notification IDs
     via `SECCOMP_IOCTL_NOTIF_ID_VALID`, and replying with either
     `SECCOMP_USER_NOTIF_FLAG_CONTINUE` or `SECCOMP_IOCTL_NOTIF_ADDFD`.
  2. `fanotify` (`FAN_REPORT_FID` / `FAN_REPORT_DFID_NAME`) unprivileged directory-inode
     marking (`FAN_MARK_INODE` + `FAN_EVENT_ON_CHILD`), `name_to_handle_at` directory
     handle mapping, and async event draining/decoding.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import errno
import fcntl
import os
import select
import struct
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Shared libc handle
# ---------------------------------------------------------------------------

_LIBC: ctypes.CDLL | None = None


def get_libc() -> ctypes.CDLL:
    global _LIBC
    if _LIBC is None:
        libc_name = ctypes.util.find_library("c") or "libc.so.6"
        _LIBC = ctypes.CDLL(libc_name, use_errno=True)
    return _LIBC


# ---------------------------------------------------------------------------
# seccomp-unotify constants & ctypes structures (x86_64 Linux UAPI)
# ---------------------------------------------------------------------------

SYS_seccomp = 317
SECCOMP_SET_MODE_FILTER = 1
SECCOMP_FILTER_FLAG_NEW_LISTENER = 1 << 3
PR_SET_NO_NEW_PRIVS = 38

AUDIT_ARCH_X86_64 = 0xC000003E
NR_openat = 257
NR_openat2 = 437

BPF_LD = 0x00
BPF_W = 0x00
BPF_ABS = 0x20
BPF_JMP = 0x05
BPF_JEQ = 0x10
BPF_K = 0x00
BPF_RET = 0x06

SECCOMP_RET_ALLOW = 0x7FFF0000
SECCOMP_RET_USER_NOTIF = 0x7FC00000

SECCOMP_IOCTL_NOTIF_RECV = 0xC0502100
SECCOMP_IOCTL_NOTIF_SEND = 0xC0182101
SECCOMP_IOCTL_NOTIF_ID_VALID = 0x40082102
SECCOMP_IOCTL_NOTIF_ADDFD = 0x40182103

SECCOMP_USER_NOTIF_FLAG_CONTINUE = 0x1
SECCOMP_ADDFD_FLAG_SETFD = 0x1
SECCOMP_ADDFD_FLAG_SEND = 0x2


class SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


class SeccompData(ctypes.Structure):
    _fields_ = [
        ("nr", ctypes.c_int),
        ("arch", ctypes.c_uint32),
        ("instruction_pointer", ctypes.c_uint64),
        ("args", ctypes.c_uint64 * 6),
    ]


class SeccompNotif(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint64),
        ("pid", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("data", SeccompData),
    ]


class SeccompNotifResp(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint64),
        ("val", ctypes.c_int64),
        ("error", ctypes.c_int32),
        ("flags", ctypes.c_uint32),
    ]


class SeccompNotifAddfd(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint64),
        ("flags", ctypes.c_uint32),
        ("srcfd", ctypes.c_uint32),
        ("newfd", ctypes.c_uint32),
        ("newfd_flags", ctypes.c_uint32),
    ]


class Iovec(ctypes.Structure):
    _fields_ = [("iov_base", ctypes.c_void_p), ("iov_len", ctypes.c_size_t)]


def _bpf_stmt(code: int, k: int) -> bytes:
    return struct.pack("HBBI", code, 0, 0, k)


def _bpf_jump(code: int, k: int, jt: int, jf: int) -> bytes:
    return struct.pack("HBBI", code, jt, jf, k)


def build_openat_unotify_bpf(trap_openat2: bool = True) -> bytes:
    """Build a cBPF seccomp filter trapping `openat` (and optionally `openat2`) on x86_64."""
    insns = [
        _bpf_stmt(BPF_LD | BPF_W | BPF_ABS, 4),  # arch
        _bpf_jump(BPF_JMP | BPF_JEQ | BPF_K, AUDIT_ARCH_X86_64, 1, 0),
        _bpf_stmt(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        _bpf_stmt(BPF_LD | BPF_W | BPF_ABS, 0),  # nr
    ]
    if trap_openat2:
        insns.extend(
            [
                _bpf_jump(BPF_JMP | BPF_JEQ | BPF_K, NR_openat, 1, 0),
                _bpf_jump(BPF_JMP | BPF_JEQ | BPF_K, NR_openat2, 0, 1),
                _bpf_stmt(BPF_RET | BPF_K, SECCOMP_RET_USER_NOTIF),
                _bpf_stmt(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
            ]
        )
    else:
        insns.extend(
            [
                _bpf_jump(BPF_JMP | BPF_JEQ | BPF_K, NR_openat, 0, 1),
                _bpf_stmt(BPF_RET | BPF_K, SECCOMP_RET_USER_NOTIF),
                _bpf_stmt(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
            ]
        )
    return b"".join(insns)


def install_seccomp_unotify(bpf_prog: bytes) -> int:
    """Install seccomp filter in current process and return `listener_fd`."""
    libc = get_libc()
    ctypes.set_errno(0)
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), "prctl(PR_SET_NO_NEW_PRIVS)")
    buf = ctypes.create_string_buffer(bpf_prog, len(bpf_prog))
    fprog = SockFprog(len(bpf_prog) // 8, ctypes.cast(buf, ctypes.c_void_p))
    ctypes.set_errno(0)
    fd = libc.syscall(
        SYS_seccomp,
        SECCOMP_SET_MODE_FILTER,
        SECCOMP_FILTER_FLAG_NEW_LISTENER,
        ctypes.byref(fprog),
    )
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), "seccomp(NEW_LISTENER)")
    return int(fd)


def notif_id_valid(listener_fd: int, notif_id: int) -> bool:
    """Check whether a seccomp notification ID is still live via `SECCOMP_IOCTL_NOTIF_ID_VALID`."""
    arg = ctypes.c_uint64(notif_id)
    try:
        fcntl.ioctl(listener_fd, SECCOMP_IOCTL_NOTIF_ID_VALID, arg)
        return True
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return False
        raise


def read_child_cstr(pid: int, addr: int, max_len: int = 4096) -> tuple[str | None, str | None]:
    """Read a NUL-terminated string from `pid` at `addr` via `process_vm_readv` (or `/proc/pid/mem`).

    Note: Both `process_vm_readv` and `/proc/<pid>/mem` require `PTRACE_MODE_ATTACH_REALCREDS`,
    which Yama `ptrace_scope=2` blocks for unprivileged processes without `CAP_SYS_PTRACE`.
    Returns `(decoded_str, error_name)`.
    """
    if addr == 0:
        return None, "NULL_PTR"
    libc = get_libc()
    buf = ctypes.create_string_buffer(max_len)
    local = Iovec(ctypes.cast(buf, ctypes.c_void_p), max_len)
    remote = Iovec(ctypes.c_void_p(addr), max_len)
    ctypes.set_errno(0)
    nread = libc.process_vm_readv(pid, ctypes.byref(local), 1, ctypes.byref(remote), 1, 0)
    if nread > 0:
        raw = buf.raw[:nread].split(b"\x00", 1)[0]
        return raw.decode("utf-8", errors="replace"), None
    err = ctypes.get_errno()
    # Partial page boundary may cause EFAULT if max_len crosses unmapped page; retry with 256B
    if err == errno.EFAULT and max_len > 256:
        buf2 = ctypes.create_string_buffer(256)
        local2 = Iovec(ctypes.cast(buf2, ctypes.c_void_p), 256)
        remote2 = Iovec(ctypes.c_void_p(addr), 256)
        ctypes.set_errno(0)
        nread2 = libc.process_vm_readv(pid, ctypes.byref(local2), 1, ctypes.byref(remote2), 1, 0)
        if nread2 > 0:
            raw = buf2.raw[:nread2].split(b"\x00", 1)[0]
            return raw.decode("utf-8", errors="replace"), None
        err = ctypes.get_errno()

    # Fallback: /proc/<pid>/mem
    try:
        fd = os.open(f"/proc/{pid}/mem", os.O_RDONLY)
        try:
            data = os.pread(fd, min(max_len, 512), addr)
            raw = data.split(b"\x00", 1)[0]
            return raw.decode("utf-8", errors="replace"), None
        finally:
            os.close(fd)
    except OSError as exc:
        return None, errno.errorcode.get(exc.errno or err, str(exc.errno or err))


def serve_seccomp_unotify(
    listener_fd: int,
    *,
    mode: str = "continue",
    host_workspace: Path | None = None,
    mount_prefix: str = "/workspace",
    poll_timeout_s: float = 0.05,
    should_stop: Any = None,
) -> dict[str, Any]:
    """Run a supervisor loop on `listener_fd` until EOF/HUP or `should_stop()`.

    `mode="continue"`: reads child path, validates notif ID, replies with `CONTINUE`.
    `mode="addfd"`: for files under `mount_prefix` (if `host_workspace` is provided and
      open is read-only), opens host-side with `O_RDONLY | O_NOFOLLOW | O_CLOEXEC` and
      injects fd via `SECCOMP_IOCTL_NOTIF_ADDFD | SECCOMP_ADDFD_FLAG_SEND`; otherwise
      replies with `CONTINUE`.
    """
    import time

    observed: list[dict[str, Any]] = []
    per_notif_us: list[float] = []
    mem_errors: dict[str, int] = {}
    id_invalid_count = 0
    addfd_count = 0
    continue_count = 0

    poller = select.poll()
    poller.register(listener_fd, select.POLLIN)

    prefix = mount_prefix.rstrip("/") + "/"
    ws_resolved = host_workspace.resolve() if host_workspace else None

    while True:
        if should_stop is not None and should_stop():
            break
        events = poller.poll(int(poll_timeout_s * 1000))
        if not events:
            continue
        _fd, revents = events[0]
        if revents & select.POLLHUP and not (revents & select.POLLIN):
            break

        req = SeccompNotif()
        t0 = time.perf_counter_ns()
        try:
            fcntl.ioctl(listener_fd, SECCOMP_IOCTL_NOTIF_RECV, req, True)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.EAGAIN, errno.EINTR):
                continue
            if exc.errno in (errno.EBADF, errno.ENODEV):
                break
            raise

        nr = req.data.nr
        # openat(dirfd, pathname, flags, mode) -> arg1 is pathname
        # openat2(dirfd, pathname, how, size) -> arg1 is pathname
        path_ptr = int(req.data.args[1])
        flags = int(req.data.args[2]) if nr == NR_openat else 0
        path_str, mem_err = read_child_cstr(int(req.pid), path_ptr)
        if mem_err:
            mem_errors[mem_err] = mem_errors.get(mem_err, 0) + 1

        # Re-validate ID after reading child memory to detect thread-swap / cancellation
        if not notif_id_valid(listener_fd, int(req.id)):
            id_invalid_count += 1
            continue

        is_write_only = bool(flags & os.O_WRONLY)
        observed.append({"nr": nr, "path": path_str, "write_only": is_write_only})

        injected = False
        if (
            mode == "addfd"
            and ws_resolved is not None
            and path_str is not None
            and path_str.startswith(prefix)
            and not is_write_only
        ):
            rel = os.path.normpath(path_str[len(prefix) :])
            if rel not in (".", "") and not rel.startswith(".."):
                candidate = (ws_resolved / rel).resolve()
                if ws_resolved in candidate.parents and candidate.is_file():
                    try:
                        srcfd = os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                        try:
                            addfd = SeccompNotifAddfd(
                                id=req.id,
                                flags=SECCOMP_ADDFD_FLAG_SEND,
                                srcfd=srcfd,
                                newfd=0,
                                newfd_flags=os.O_CLOEXEC,
                            )
                            fcntl.ioctl(listener_fd, SECCOMP_IOCTL_NOTIF_ADDFD, addfd, True)
                            injected = True
                            addfd_count += 1
                        finally:
                            os.close(srcfd)
                    except OSError:
                        injected = False

        if not injected:
            resp = SeccompNotifResp(
                id=req.id,
                val=0,
                error=0,
                flags=SECCOMP_USER_NOTIF_FLAG_CONTINUE,
            )
            try:
                fcntl.ioctl(listener_fd, SECCOMP_IOCTL_NOTIF_SEND, resp, True)
                continue_count += 1
            except OSError as exc:
                if exc.errno == errno.ENOENT:
                    id_invalid_count += 1
                    continue
                raise

        per_notif_us.append((time.perf_counter_ns() - t0) / 1000.0)

    return {
        "notif_count": len(observed),
        "addfd_count": addfd_count,
        "continue_count": continue_count,
        "id_invalid_count": id_invalid_count,
        "mem_errors": mem_errors,
        "per_notif_us": per_notif_us,
        "observed": observed,
    }


# ---------------------------------------------------------------------------
# fanotify FAN_REPORT_FID / FAN_REPORT_DFID_NAME helpers
# ---------------------------------------------------------------------------

FAN_CLASS_NOTIF = 0x00000000
FAN_CLOEXEC = 0x00000001
FAN_NONBLOCK = 0x00000002
FAN_REPORT_FID = 0x00000200
FAN_REPORT_DFID_NAME = 0x00000C00

FAN_MARK_ADD = 0x00000001
FAN_MARK_INODE = 0x00000000
FAN_MARK_MOUNT = 0x00000010
FAN_MARK_FILESYSTEM = 0x00000100

FAN_ACCESS = 0x00000001
FAN_OPEN = 0x00000020
FAN_EVENT_ON_CHILD = 0x08000000

FAN_EVENT_INFO_TYPE_FID = 1
FAN_EVENT_INFO_TYPE_DFID_NAME = 2
FAN_EVENT_INFO_TYPE_DFID = 3

AT_FDCWD = -100


def _err_dict(rc: int, err: int) -> dict[str, Any]:
    if rc >= 0:
        return {"permitted": True, "errno": 0, "error": None}
    return {
        "permitted": False,
        "errno": err,
        "error": errno.errorcode.get(err, str(err)),
    }


def name_to_handle_bytes(path: Path) -> bytes | None:
    """Resolve a path's kernel `file_handle` blob via `name_to_handle_at` (unprivileged)."""
    libc = get_libc()
    # struct file_handle { unsigned int handle_bytes; int handle_type; unsigned char f_handle[0]; }
    buf = ctypes.create_string_buffer(8 + 128)
    struct.pack_into("Ii", buf, 0, 128, 0)
    mount_id = ctypes.c_int(0)
    ctypes.set_errno(0)
    rc = libc.name_to_handle_at(
        AT_FDCWD,
        str(path).encode("utf-8"),
        buf,
        ctypes.byref(mount_id),
        0,
    )
    if rc != 0:
        return None
    hbytes, htype = struct.unpack_from("Ii", buf.raw, 0)
    return buf.raw[: 8 + hbytes]


def probe_fanotify_capabilities(sample_dir: Path | None = None) -> dict[str, Any]:
    """Probe unprivileged `fanotify_init` and `fanotify_mark` / `open_by_handle_at` flags."""
    libc = get_libc()
    init_probes: dict[str, Any] = {}
    mark_probes: dict[str, Any] = {}

    for label, flags in (
        ("FAN_CLASS_NOTIF", FAN_CLASS_NOTIF | FAN_CLOEXEC | FAN_NONBLOCK),
        ("FAN_REPORT_FID", FAN_CLASS_NOTIF | FAN_REPORT_FID | FAN_CLOEXEC | FAN_NONBLOCK),
        ("FAN_REPORT_DFID_NAME", FAN_CLASS_NOTIF | FAN_REPORT_DFID_NAME | FAN_CLOEXEC | FAN_NONBLOCK),
    ):
        ctypes.set_errno(0)
        fd = libc.fanotify_init(flags, os.O_RDONLY)
        err = ctypes.get_errno()
        init_probes[label] = _err_dict(fd, err)
        if fd >= 0:
            if sample_dir is not None and label == "FAN_REPORT_DFID_NAME":
                for mlabel, mflags in (
                    ("FAN_MARK_INODE", FAN_MARK_ADD | FAN_MARK_INODE),
                    ("FAN_MARK_MOUNT", FAN_MARK_ADD | FAN_MARK_MOUNT),
                    ("FAN_MARK_FILESYSTEM", FAN_MARK_ADD | FAN_MARK_FILESYSTEM),
                ):
                    ctypes.set_errno(0)
                    rc = libc.fanotify_mark(
                        fd,
                        mflags,
                        ctypes.c_uint64(FAN_OPEN | FAN_EVENT_ON_CHILD),
                        AT_FDCWD,
                        str(sample_dir).encode("utf-8"),
                    )
                    merr = ctypes.get_errno()
                    mark_probes[mlabel] = _err_dict(rc, merr)
            os.close(fd)

    open_by_handle_probe: dict[str, Any] | None = None
    if sample_dir is not None:
        fh = name_to_handle_bytes(sample_dir)
        if fh is not None:
            mount_fd = os.open(sample_dir, os.O_RDONLY)
            try:
                ctypes.set_errno(0)
                hfd = libc.open_by_handle_at(mount_fd, fh, os.O_RDONLY)
                herr = ctypes.get_errno()
                open_by_handle_probe = _err_dict(hfd, herr)
                if hfd >= 0:
                    os.close(hfd)
            finally:
                os.close(mount_fd)

    any_ok = any(v["permitted"] for v in init_probes.values())
    return {
        "observer": "fanotify",
        "unprivileged_available": any_ok,
        "requires_cap_sys_admin": not any_ok,
        "ptrace_scope_compatible": True,
        "probes": init_probes,
        "mark_probes": mark_probes,
        "open_by_handle_at": open_by_handle_probe,
    }


class FanotifyDfidObserver:
    """Unprivileged `FAN_REPORT_DFID_NAME` + `FAN_MARK_INODE` directory tree watcher."""

    def __init__(self, root_dir: Path, *, walk_subdirs: bool = True) -> None:
        self.root_dir = root_dir.resolve()
        self.libc = get_libc()
        ctypes.set_errno(0)
        fd = self.libc.fanotify_init(
            FAN_CLASS_NOTIF | FAN_REPORT_DFID_NAME | FAN_CLOEXEC | FAN_NONBLOCK,
            os.O_RDONLY,
        )
        if fd < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), "fanotify_init(FAN_REPORT_DFID_NAME)")
        self.fd = int(fd)
        self.dir_handles: dict[bytes, Path] = {}
        self.marked_dirs: int = 0
        self._mark_tree(walk_subdirs=walk_subdirs)

    def _mark_dir(self, dpath: Path) -> None:
        ctypes.set_errno(0)
        rc = self.libc.fanotify_mark(
            self.fd,
            FAN_MARK_ADD | FAN_MARK_INODE,
            ctypes.c_uint64(FAN_OPEN | FAN_EVENT_ON_CHILD),
            AT_FDCWD,
            str(dpath).encode("utf-8"),
        )
        if rc != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), f"fanotify_mark({dpath})")
        self.marked_dirs += 1
        fh = name_to_handle_bytes(dpath)
        if fh is not None:
            self.dir_handles[fh] = dpath

    def _mark_tree(self, *, walk_subdirs: bool) -> None:
        self._mark_dir(self.root_dir)
        if walk_subdirs:
            for dirpath, _dirnames, _filenames in os.walk(self.root_dir):
                p = Path(dirpath).resolve()
                if p != self.root_dir:
                    self._mark_dir(p)

    def drain_events(self) -> list[dict[str, Any]]:
        """Read all pending fanotify DFID_NAME events without blocking."""
        events: list[dict[str, Any]] = []
        while True:
            try:
                buf = os.read(self.fd, 65536)
            except BlockingIOError:
                break
            if not buf:
                break
            off = 0
            while off + 24 <= len(buf):
                event_len, _vers, _res, metadata_len, mask, _ev_fd, pid = struct.unpack_from(
                    "IBBHQii", buf, off
                )
                if event_len < metadata_len or off + event_len > len(buf):
                    break
                info_off = off + metadata_len
                while info_off + 4 <= off + event_len:
                    info_type, _pad, info_len = struct.unpack_from("BBH", buf, info_off)
                    if info_len < 4 or info_off + info_len > off + event_len:
                        break
                    if info_type == FAN_EVENT_INFO_TYPE_DFID_NAME and info_off + 20 <= off + event_len:
                        hbytes, htype = struct.unpack_from("Ii", buf, info_off + 12)
                        fh_blob = struct.pack("Ii", hbytes, htype) + buf[info_off + 20 : info_off + 20 + hbytes]
                        raw_name = buf[info_off + 20 + hbytes : info_off + info_len]
                        name = raw_name.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
                        parent_dir = self.dir_handles.get(fh_blob)
                        relpath = None
                        if parent_dir is not None and name:
                            try:
                                relpath = str((parent_dir / name).relative_to(self.root_dir))
                            except ValueError:
                                relpath = name
                        events.append(
                            {
                                "pid": pid,
                                "mask": mask,
                                "name": name,
                                "relpath": relpath,
                                "dir_resolved": parent_dir is not None,
                            }
                        )
                    info_off += info_len
                off += event_len
        return events

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
