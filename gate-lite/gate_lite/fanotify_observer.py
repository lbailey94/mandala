"""Pure-stdlib + ctypes unprivileged fanotify (`FAN_REPORT_DFID_NAME`) observer and workspace snapshot diff.

Factored cleanly from `tools/read_set_observers_proto.py` for production wiring
into `gate_lite.orchestrator`. Captures host-side workspace read and write
events outside the child trust boundary without `ptrace` (`yama.ptrace_scope`
compatible), detects queue overflow (`FAN_Q_OVERFLOW`) and newly created
directory race windows (`FAN_CREATE | FAN_ONDIR`), and provides a lightweight
`snapshot_workspace` / `diff_workspace_snapshots` helper for write-set deltas.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import errno
import os
import struct
from pathlib import Path
from typing import Any

from .read_set import _sha256_file, compute_read_set_commitment

# ---------------------------------------------------------------------------
# Linux UAPI fanotify constants
# ---------------------------------------------------------------------------

FAN_CLASS_NOTIF = 0x00000000
FAN_CLOEXEC = 0x00000001
FAN_NONBLOCK = 0x00000002
FAN_REPORT_FID = 0x00000200
FAN_REPORT_DFID_NAME = 0x00000C00

FAN_MARK_ADD = 0x00000001
FAN_MARK_INODE = 0x00000000

FAN_ACCESS = 0x00000001
FAN_MODIFY = 0x00000002
FAN_CLOSE_WRITE = 0x00000008
FAN_OPEN = 0x00000020
FAN_MOVED_TO = 0x00000080
FAN_CREATE = 0x00000100
FAN_DELETE = 0x00000200
FAN_Q_OVERFLOW = 0x00004000
FAN_EVENT_ON_CHILD = 0x08000000
FAN_ONDIR = 0x40000000

FAN_WRITE_MASK = FAN_CREATE | FAN_MODIFY | FAN_CLOSE_WRITE | FAN_MOVED_TO | FAN_DELETE
FAN_WATCH_MASK = FAN_OPEN | FAN_WRITE_MASK | FAN_ONDIR | FAN_EVENT_ON_CHILD

FAN_EVENT_INFO_TYPE_DFID_NAME = 2
AT_FDCWD = -100

_LIBC: ctypes.CDLL | None = None


def _get_libc() -> ctypes.CDLL:
    global _LIBC
    if _LIBC is None:
        libc_name = ctypes.util.find_library("c") or "libc.so.6"
        _LIBC = ctypes.CDLL(libc_name, use_errno=True)
    return _LIBC


def name_to_handle_bytes(path: Path | str | bytes) -> bytes | None:
    """Resolve a path's kernel `file_handle` blob via `name_to_handle_at`."""
    libc = _get_libc()
    buf = ctypes.create_string_buffer(8 + 128)
    struct.pack_into("Ii", buf, 0, 128, 0)
    mount_id = ctypes.c_int(0)
    path_bytes = path if isinstance(path, bytes) else os.fsencode(path)
    ctypes.set_errno(0)
    rc = libc.name_to_handle_at(
        AT_FDCWD,
        path_bytes,
        buf,
        ctypes.byref(mount_id),
        0,
    )
    if rc != 0:
        return None
    hbytes, _htype = struct.unpack_from("Ii", buf.raw, 0)
    return buf.raw[: 8 + hbytes]


def fanotify_available(sample_dir: Path | None = None) -> bool:
    """Return True if unprivileged `FAN_REPORT_DFID_NAME` + `FAN_MARK_INODE` works."""
    try:
        libc = _get_libc()
        ctypes.set_errno(0)
        fd = libc.fanotify_init(
            FAN_CLASS_NOTIF | FAN_REPORT_DFID_NAME | FAN_CLOEXEC | FAN_NONBLOCK,
            os.O_RDONLY,
        )
        if fd < 0:
            return False
        try:
            if sample_dir is not None and sample_dir.is_dir():
                ctypes.set_errno(0)
                rc = libc.fanotify_mark(
                    fd,
                    FAN_MARK_ADD | FAN_MARK_INODE,
                    ctypes.c_uint64(FAN_WATCH_MASK),
                    AT_FDCWD,
                    os.fsencode(str(sample_dir)),
                )
                return rc == 0
            return True
        finally:
            os.close(fd)
    except Exception:
        return False


class FanotifyObserver:
    """Unprivileged `FAN_REPORT_DFID_NAME` + `FAN_MARK_INODE` workspace observer."""

    def __init__(self, root_dir: Path | str, *, walk_subdirs: bool = True) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.libc = _get_libc()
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
        self._marked_set: set[Path] = set()
        self.marked_dirs: int = 0
        self.events_count: int = 0
        self.overflow: bool = False
        self.new_dir_race: bool = False
        self._read_rels: set[str] = set()
        self._write_rels: set[str] = set()
        try:
            self._mark_tree(walk_subdirs=walk_subdirs)
        except Exception:
            self.close()
            raise

    def _mark_dir(
        self,
        dpath: Path,
        *,
        ignore_missing: bool = False,
        already_resolved: bool = False,
    ) -> None:
        resolved = dpath if already_resolved else dpath.resolve()
        if resolved in self._marked_set:
            return
        path_bytes = os.fsencode(resolved)
        ctypes.set_errno(0)
        rc = self.libc.fanotify_mark(
            self.fd,
            FAN_MARK_ADD | FAN_MARK_INODE,
            ctypes.c_uint64(FAN_WATCH_MASK),
            AT_FDCWD,
            path_bytes,
        )
        if rc != 0:
            err = ctypes.get_errno()
            if ignore_missing and err in (errno.ENOENT, errno.ENOTDIR):
                return
            raise OSError(err, os.strerror(err), f"fanotify_mark({resolved})")
        self._marked_set.add(resolved)
        self.marked_dirs += 1
        fh = name_to_handle_bytes(path_bytes)
        if fh is not None:
            self.dir_handles[fh] = resolved

    def _mark_tree(self, *, walk_subdirs: bool) -> None:
        self._mark_dir(self.root_dir, already_resolved=True)
        if not walk_subdirs:
            return
        stack: list[Path] = [self.root_dir]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                sub = Path(entry.path)
                                self._mark_dir(
                                    sub,
                                    ignore_missing=True,
                                    already_resolved=True,
                                )
                                stack.append(sub)
                        except OSError:
                            continue
            except OSError:
                continue

    def drain_events(self) -> list[dict[str, Any]]:
        """Drain all pending fanotify events without blocking and update state."""
        if self.fd < 0:
            return []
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
                self.events_count += 1
                if mask & FAN_Q_OVERFLOW:
                    self.overflow = True

                info_off = off + metadata_len
                while info_off + 4 <= off + event_len:
                    info_type, _pad, info_len = struct.unpack_from("BBH", buf, info_off)
                    if info_len < 4 or info_off + info_len > off + event_len:
                        break
                    if info_type == FAN_EVENT_INFO_TYPE_DFID_NAME and info_off + 20 <= off + event_len:
                        hbytes, htype = struct.unpack_from("Ii", buf, info_off + 12)
                        fh_blob = (
                            struct.pack("Ii", hbytes, htype)
                            + buf[info_off + 20 : info_off + 20 + hbytes]
                        )
                        raw_name = buf[info_off + 20 + hbytes : info_off + info_len]
                        name = raw_name.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
                        parent_dir = self.dir_handles.get(fh_blob)
                        relpath: str | None = None
                        if parent_dir is not None and name and name not in (".", ".."):
                            target = parent_dir / name
                            try:
                                relpath = target.relative_to(self.root_dir).as_posix()
                            except ValueError:
                                relpath = None
                            if mask & FAN_ONDIR:
                                if mask & (FAN_CREATE | FAN_MOVED_TO):
                                    self.new_dir_race = True
                                    if not target.is_symlink() and target.is_dir():
                                        self._mark_dir(target, ignore_missing=True)
                            elif relpath is not None:
                                if mask & FAN_WRITE_MASK:
                                    self._write_rels.add(relpath)
                                elif mask & FAN_OPEN:
                                    self._read_rels.add(relpath)
                        events.append(
                            {
                                "pid": pid,
                                "mask": mask,
                                "name": name,
                                "relpath": relpath,
                                "dir_resolved": parent_dir is not None,
                                "ondir": bool(mask & FAN_ONDIR),
                            }
                        )
                    info_off += info_len
                off += event_len
        return events

    def summarize(self) -> dict[str, Any]:
        """Drain pending events and return read/write sets + commitment summary."""
        self.drain_events()
        entries: list[dict[str, Any]] = []
        for rel in sorted(self._read_rels):
            host_file = (self.root_dir / rel).resolve()
            if self.root_dir not in host_file.parents or not host_file.is_file():
                continue
            digest, size = _sha256_file(host_file)
            entries.append({"relpath": rel, "sha256": digest, "bytes": size})
        read_paths = tuple(e["relpath"] for e in entries)
        write_paths = tuple(sorted(self._write_rels))
        return {
            "observer": "fanotify-fid",
            "read_paths": read_paths,
            "write_paths": write_paths,
            "read_set": entries,
            "read_set_count": len(entries),
            "read_set_sha256": compute_read_set_commitment(entries),
            "overflow": self.overflow,
            "new_dir_race": self.new_dir_race,
            "marked_dirs": self.marked_dirs,
            "events_count": self.events_count,
        }

    def reset_for_next_run(self) -> bool:
        """Drain any inter-run events and reset per-run state for sequential reuse.

        Returns False if the observer is closed or experienced `FAN_Q_OVERFLOW`
        (either previously or while draining inter-run events), in which case
        the caller must discard this instance and create a fresh observer.
        """
        if self.fd < 0 or self.overflow:
            return False
        self.drain_events()
        if self.overflow:
            return False
        self.events_count = 0
        self.new_dir_race = False
        self._read_rels.clear()
        self._write_rels.clear()
        return True

    def close(self) -> None:
        if self.fd >= 0:
            try:
                os.close(self.fd)
            finally:
                self.fd = -1

    def __enter__(self) -> "FanotifyObserver":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Lightweight workspace snapshot diff (observer-independent write detection)
# ---------------------------------------------------------------------------

SnapshotMap = dict[str, tuple[int, int, int]]


def snapshot_workspace(root_dir: Path | str | None) -> SnapshotMap:
    """Capture a lightweight `(ino, mtime_ns, size)` map of regular files under `root_dir`."""
    if not root_dir:
        return {}
    root = Path(root_dir)
    if not root.is_dir():
        return {}
    root_resolved = str(root.resolve())
    snap: SnapshotMap = {}
    stack: list[tuple[str, str]] = [(root_resolved, "")]
    while stack:
        cur_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append((entry.path, f"{rel_prefix}{entry.name}/"))
                        else:
                            st = entry.stat(follow_symlinks=False)
                            snap[f"{rel_prefix}{entry.name}"] = (
                                int(st.st_ino),
                                int(st.st_mtime_ns),
                                int(st.st_size),
                            )
                    except OSError:
                        continue
        except OSError:
            continue
    return snap


def diff_workspace_snapshots(
    before: SnapshotMap,
    after: SnapshotMap,
    *,
    prefix: str = "",
) -> tuple[str, ...]:
    """Return sorted relative paths created, modified, or deleted between snapshots."""
    changed: list[str] = []
    for rel in sorted(set(before.keys()) | set(after.keys())):
        if before.get(rel) != after.get(rel):
            changed.append(f"{prefix}{rel}" if prefix else rel)
    return tuple(changed)
