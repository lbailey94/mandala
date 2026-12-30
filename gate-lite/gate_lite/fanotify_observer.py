"""Pure-stdlib + ctypes unprivileged fanotify (`FAN_REPORT_DFID_NAME`) observer and workspace snapshot diff.

Factored cleanly from `tools/read_set_observers_proto.py` for production wiring
into `gate_lite.orchestrator`. Captures host-side workspace read and write
events outside the child trust boundary without `ptrace` (`yama.ptrace_scope`
compatible), detects queue overflow (`FAN_Q_OVERFLOW`) and newly created
directory race windows (`FAN_CREATE | FAN_ONDIR`), and provides fast
`os.scandir`-based `snapshot_workspace` / `snapshot_workspace_verified` /
`diff_workspace_snapshots` helpers plus a fail-closed `FanotifyObserverCache`
for reused read-only mounts.
"""
from __future__ import annotations

import collections
import ctypes
import ctypes.util
import errno
import os
import struct
import threading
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
FAN_DIR_MUTATION_MASK = FAN_CREATE | FAN_MOVED_TO | FAN_DELETE

FAN_EVENT_INFO_TYPE_DFID_NAME = 2
AT_FDCWD = -100

_HANDLE_BUF_CAP = 128
_HANDLE_HDR_FMT = "Ii"
_HANDLE_HDR_SIZE = struct.calcsize(_HANDLE_HDR_FMT)
_FAN_META_FMT = "IBBHQii"
_FAN_META_SIZE = struct.calcsize(_FAN_META_FMT)
_FAN_INFO_HDR_FMT = "BBH"

_LIBC: ctypes.CDLL | None = None


def _get_libc() -> ctypes.CDLL:
    global _LIBC
    if _LIBC is None:
        libc_name = ctypes.util.find_library("c") or "libc.so.6"
        _LIBC = ctypes.CDLL(libc_name, use_errno=True)
    return _LIBC


def _name_to_handle_bytes_raw(
    libc: ctypes.CDLL,
    path_bytes: bytes,
    buf: ctypes.Array[ctypes.c_char],
    mount_id: ctypes.c_int,
) -> bytes | None:
    """Resolve a path's kernel `file_handle` blob reusing caller-supplied buffers."""
    struct.pack_into(_HANDLE_HDR_FMT, buf, 0, _HANDLE_BUF_CAP, 0)
    mount_id.value = 0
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
    hbytes, htype = struct.unpack_from(_HANDLE_HDR_FMT, buf, 0)
    if hbytes < 0 or hbytes > _HANDLE_BUF_CAP:
        return None
    return buf.raw[: _HANDLE_HDR_SIZE + hbytes]


def name_to_handle_bytes(path: Path) -> bytes | None:
    """Resolve a path's kernel `file_handle` blob via `name_to_handle_at`."""
    libc = _get_libc()
    buf = ctypes.create_string_buffer(_HANDLE_HDR_SIZE + _HANDLE_BUF_CAP)
    mount_id = ctypes.c_int(0)
    return _name_to_handle_bytes_raw(libc, os.fsencode(str(path)), buf, mount_id)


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


# ---------------------------------------------------------------------------
# Metadata tuple helpers (st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)
# ---------------------------------------------------------------------------

SnapshotMeta = tuple[int, int, int, int, int]
SnapshotMap = dict[str, SnapshotMeta]
DirMetaSig = tuple[int, int, int, int]  # (st_dev, st_ino, st_mtime_ns, st_ctime_ns)


def _stat_to_snapshot_meta(st: os.stat_result) -> SnapshotMeta:
    return (
        int(st.st_dev),
        int(st.st_ino),
        int(st.st_size),
        int(st.st_mtime_ns),
        int(st.st_ctime_ns),
    )


def _stat_to_dir_sig(st: os.stat_result) -> DirMetaSig:
    return (
        int(st.st_dev),
        int(st.st_ino),
        int(st.st_mtime_ns),
        int(st.st_ctime_ns),
    )


class FanotifyObserver:
    """Unprivileged `FAN_REPORT_DFID_NAME` + `FAN_MARK_INODE` workspace observer."""

    def __init__(self, root_dir: Path | str, *, walk_subdirs: bool = True) -> None:
        root_str = os.path.realpath(str(root_dir))
        os.makedirs(root_str, exist_ok=True)
        self.root_dir = Path(root_str)
        self._root_str = root_str
        self._root_prefix = root_str if root_str == "/" else root_str + os.sep
        self.walk_subdirs = walk_subdirs
        self.libc = _get_libc()
        self._handle_buf = ctypes.create_string_buffer(_HANDLE_HDR_SIZE + _HANDLE_BUF_CAP)
        self._mount_id = ctypes.c_int(0)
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
        self._dir_rels_by_fh: dict[bytes, str] = {}
        self._dir_sigs: dict[str, DirMetaSig] = {}
        self._marked_set: set[str] = set()
        self._digest_cache: dict[str, tuple[SnapshotMeta, str, int]] = {}
        self.marked_dirs: int = 0
        self.events_count: int = 0
        self.overflow: bool = False
        self.new_dir_race: bool = False
        self.cache_hit: bool = False
        self._read_rels: set[str] = set()
        self._write_rels: set[str] = set()
        self._watch_mask_c = ctypes.c_uint64(FAN_WATCH_MASK)
        try:
            self._mark_tree(walk_subdirs=walk_subdirs)
        except Exception:
            self.close()
            raise

    def _mark_dir_fast(
        self,
        dir_str: str,
        rel_dir: str,
        *,
        ignore_missing: bool = False,
        dir_sig: DirMetaSig | None = None,
    ) -> None:
        if dir_str in self._marked_set:
            return
        path_b = os.fsencode(dir_str)
        ctypes.set_errno(0)
        rc = self.libc.fanotify_mark(
            self.fd,
            FAN_MARK_ADD | FAN_MARK_INODE,
            self._watch_mask_c,
            AT_FDCWD,
            path_b,
        )
        if rc != 0:
            err = ctypes.get_errno()
            if ignore_missing and err in (errno.ENOENT, errno.ENOTDIR):
                return
            raise OSError(err, os.strerror(err), f"fanotify_mark({dir_str})")
        if dir_sig is None:
            try:
                dir_sig = _stat_to_dir_sig(os.lstat(dir_str))
            except OSError as exc:
                if ignore_missing and exc.errno in (errno.ENOENT, errno.ENOTDIR):
                    return
                raise
        self._marked_set.add(dir_str)
        self._dir_sigs[dir_str] = dir_sig
        self.marked_dirs += 1
        fh = _name_to_handle_bytes_raw(self.libc, path_b, self._handle_buf, self._mount_id)
        if fh is not None:
            self.dir_handles[fh] = Path(dir_str)
            self._dir_rels_by_fh[fh] = rel_dir

    def _mark_dir(self, dpath: Path, *, ignore_missing: bool = False) -> None:
        resolved = os.path.realpath(str(dpath))
        if resolved == self._root_str:
            rel_dir = ""
        elif resolved.startswith(self._root_prefix):
            rel_dir = resolved[len(self._root_prefix) :].replace(os.sep, "/")
        else:
            # Never mark or map external symlink targets to the workspace root.
            return
        self._mark_dir_fast(resolved, rel_dir, ignore_missing=ignore_missing)

    def _mark_tree(self, *, walk_subdirs: bool) -> None:
        self._mark_dir_fast(self._root_str, "")
        if not walk_subdirs:
            return
        stack: list[tuple[str, str]] = [(self._root_str, "")]
        while stack:
            cur_dir, rel_pref = stack.pop()
            try:
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        try:
                            if not entry.is_dir(follow_symlinks=False):
                                continue
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        child_path = entry.path
                        child_rel = f"{rel_pref}{entry.name}" if rel_pref else entry.name
                        self._mark_dir_fast(
                            child_path,
                            child_rel,
                            ignore_missing=True,
                            dir_sig=_stat_to_dir_sig(st),
                        )
                        stack.append((child_path, child_rel + "/"))
            except OSError:
                continue

    def _reset_run_state(self) -> None:
        self.events_count = 0
        self.overflow = False
        self.new_dir_race = False
        self._read_rels.clear()
        self._write_rels.clear()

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

    def is_clean_for_reuse(self) -> bool:
        """True iff this observer experienced no overflow, mkdir-race, or writes."""
        return (
            self.fd >= 0
            and not self.overflow
            and not self.new_dir_race
            and not self._write_rels
        )

    def verify_dir_marks_fresh(self) -> bool:
        """Fail-closed check that every cached directory matches `(dev, ino, mtime_ns, ctime_ns)`.

        In POSIX/Linux VFS, any subdir creation, deletion, rename, or remount
        inside a directory updates that directory's `mtime_ns`/`ctime_ns` (or
        `st_dev`/`st_ino`), so verifying all marked directories catches any tree
        mutation without re-issuing `fanotify_mark` or `name_to_handle_at`.
        """
        if self.fd < 0 or self.overflow or self.new_dir_race:
            return False
        if not self._dir_sigs:
            return False
        for dir_str, expected_sig in self._dir_sigs.items():
            try:
                st = os.lstat(dir_str)
            except OSError:
                return False
            if _stat_to_dir_sig(st) != expected_sig:
                return False
        return True

    def drain_and_check_idle_clean(self) -> bool:
        """Drain any stale events between cached RO runs; return False on write/dir/overflow."""
        stale = self.drain_events()
        if self.overflow or self.new_dir_race or self._write_rels:
            return False
        for ev in stale:
            mask = ev.get("mask", 0)
            if mask & (FAN_WRITE_MASK | FAN_Q_OVERFLOW):
                return False
            if (mask & FAN_ONDIR) and (mask & FAN_DIR_MUTATION_MASK):
                return False
        return True

    def drain_events(self) -> list[dict[str, Any]]:
        """Drain all pending fanotify events without blocking and update state."""
        if self.fd < 0:
            return []
        events: list[dict[str, Any]] = []
        unpack_meta = struct.unpack_from
        dir_handles = self.dir_handles
        dir_rels_by_fh = self._dir_rels_by_fh
        while True:
            try:
                buf = os.read(self.fd, 65536)
            except BlockingIOError:
                break
            if not buf:
                break
            buf_len = len(buf)
            off = 0
            while off + _FAN_META_SIZE <= buf_len:
                event_len, _vers, _res, metadata_len, mask, _ev_fd, pid = unpack_meta(
                    _FAN_META_FMT, buf, off
                )
                if event_len < metadata_len or off + event_len > buf_len:
                    break
                self.events_count += 1
                if mask & FAN_Q_OVERFLOW:
                    self.overflow = True

                info_off = off + metadata_len
                ev_end = off + event_len
                while info_off + 4 <= ev_end:
                    info_type, _pad, info_len = unpack_meta(_FAN_INFO_HDR_FMT, buf, info_off)
                    if info_len < 4 or info_off + info_len > ev_end:
                        break
                    if info_type == FAN_EVENT_INFO_TYPE_DFID_NAME and info_len >= 20 and info_off + 20 <= ev_end:
                        hbytes, htype = unpack_meta(_HANDLE_HDR_FMT, buf, info_off + 12)
                        if info_off + 20 + hbytes > info_off + info_len:
                            info_off += info_len
                            continue
                        fh_blob = (
                            buf[info_off + 12 : info_off + 20]
                            + buf[info_off + 20 : info_off + 20 + hbytes]
                        )
                        raw_name = buf[info_off + 20 + hbytes : info_off + info_len]
                        name = raw_name.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
                        parent_dir = dir_handles.get(fh_blob)
                        relpath: str | None = None
                        if parent_dir is not None and name and name not in (".", ".."):
                            rel_dir = dir_rels_by_fh.get(fh_blob, "")
                            relpath = f"{rel_dir}/{name}" if rel_dir else name
                            if mask & FAN_ONDIR:
                                if mask & (FAN_CREATE | FAN_MOVED_TO):
                                    self.new_dir_race = True
                                    target = parent_dir / name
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
        root_str = self._root_str
        root_prefix = self._root_prefix
        digest_cache = self._digest_cache
        for rel in sorted(self._read_rels):
            candidate = os.path.join(root_str, rel)
            host_real = os.path.realpath(candidate)
            if not host_real.startswith(root_prefix):
                continue
            try:
                st = os.lstat(host_real)
            except OSError:
                continue
            if not (st.st_mode & 0o170000 == 0o100000):  # regular file
                continue
            meta = _stat_to_snapshot_meta(st)
            cached = digest_cache.get(rel)
            if cached is not None and cached[0] == meta:
                digest, size = cached[1], cached[2]
            else:
                digest, size = _sha256_file(Path(host_real))
                digest_cache[rel] = (meta, digest, size)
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
            "cache_hit": self.cache_hit,
        }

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
# Thread-safe bounded LRU cache of warm FanotifyObserver instances (RO mounts)
# ---------------------------------------------------------------------------


class FanotifyObserverCache:
    """Reusable directory-mark cache for verified read-only (`rw=False`) mounts.

    Fail-closed invariants:
    1. Only caches observers whose run had no overflow, no `new_dir_race`, and
       no write events (`is_clean_for_reuse()`).
    2. On `checkout()`, drains stale events and refuses reuse if any write,
       dir-mutation, or overflow event occurred while idle.
    3. On `checkout()`, verifies every cached directory's
       `(st_dev, st_ino, st_mtime_ns, st_ctime_ns)` via `os.lstat`.
    4. Any check failure closes the stale fd and builds a fresh observer cold.
    """

    def __init__(self, *, max_entries: int = 16) -> None:
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._entries: collections.OrderedDict[tuple[str, bool], FanotifyObserver] = (
            collections.OrderedDict()
        )
        self.hits: int = 0
        self.misses: int = 0
        self.invalidations: int = 0

    def checkout(self, root_dir: Path | str, *, walk_subdirs: bool = True) -> FanotifyObserver:
        root_str = os.path.realpath(str(root_dir))
        key = (root_str, bool(walk_subdirs))
        cached: FanotifyObserver | None = None
        with self._lock:
            cached = self._entries.pop(key, None)
        if cached is not None:
            if cached.drain_and_check_idle_clean() and cached.verify_dir_marks_fresh():
                cached._reset_run_state()
                cached.cache_hit = True
                with self._lock:
                    self.hits += 1
                return cached
            cached.close()
            with self._lock:
                self.invalidations += 1
        fresh = FanotifyObserver(root_str, walk_subdirs=walk_subdirs)
        fresh.cache_hit = False
        with self._lock:
            self.misses += 1
        return fresh

    def release(self, obs: FanotifyObserver, *, reusable: bool) -> None:
        if not reusable or not obs.is_clean_for_reuse():
            obs.close()
            return
        key = (obs._root_str, obs.walk_subdirs)
        evicted: FanotifyObserver | None = None
        with self._lock:
            prev = self._entries.pop(key, None)
            self._entries[key] = obs
            self._entries.move_to_end(key)
            if len(self._entries) > self.max_entries:
                _, evicted = self._entries.popitem(last=False)
        if prev is not None and prev is not obs:
            prev.close()
        if evicted is not None:
            evicted.close()

    def clear(self) -> None:
        with self._lock:
            items = list(self._entries.values())
            self._entries.clear()
        for obs in items:
            obs.close()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


# ---------------------------------------------------------------------------
# Fast workspace snapshot diff (metadata fast-path before SHA-256)
# ---------------------------------------------------------------------------


def snapshot_workspace(root_dir: Path | str | None) -> SnapshotMap:
    """Capture a fast `(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)` map via `os.scandir`.

    Including `st_dev` catches cross-device remounts/bind swaps, and including
    kernel-managed `st_ctime_ns` catches timestamp-preserving (`utime`) tampering
    without paying SHA-256 read overhead on unchanged files.
    """
    if not root_dir:
        return {}
    root_str = os.path.realpath(str(root_dir))
    if not os.path.isdir(root_str):
        return {}
    snap: SnapshotMap = {}
    stack: list[tuple[str, str]] = [(root_str, "")]
    while stack:
        cur_dir, rel_pref = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            child_rel = f"{rel_pref}{entry.name}/" if rel_pref else f"{entry.name}/"
                            stack.append((entry.path, child_rel))
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    rel = f"{rel_pref}{entry.name}" if rel_pref else entry.name
                    snap[rel] = (
                        int(st.st_dev),
                        int(st.st_ino),
                        int(st.st_size),
                        int(st.st_mtime_ns),
                        int(st.st_ctime_ns),
                    )
        except OSError:
            continue
    return snap


def snapshot_workspace_verified(
    root_dir: Path | str | None,
    *,
    prev_meta: SnapshotMap | None = None,
    prev_hashes: dict[str, str] | None = None,
    hash_all: bool = False,
) -> tuple[SnapshotMap, dict[str, str], dict[str, int]]:
    """Snapshot workspace with metadata fast-path before SHA-256 hashing.

    When `prev_meta` and `prev_hashes` are supplied and `hash_all=False`, files
    whose `(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)` tuple matches
    `prev_meta[rel]` reuse `prev_hashes[rel]` without reading file bytes. Any
    new, modified, remounted, inode-swapped, or `utime`-touched entry is
    re-hashed via SHA-256.

    Returns `(meta_map, hash_map, {"hashed": n, "reused": m})`.
    """
    if not root_dir:
        return {}, {}, {"hashed": 0, "reused": 0}
    root_str = os.path.realpath(str(root_dir))
    if not os.path.isdir(root_str):
        return {}, {}, {"hashed": 0, "reused": 0}
    meta = snapshot_workspace(root_str)
    hashes: dict[str, str] = {}
    hashed = 0
    reused = 0
    use_cache = (not hash_all) and prev_meta is not None and prev_hashes is not None
    for rel, m in meta.items():
        if use_cache and prev_meta.get(rel) == m and rel in prev_hashes:
            hashes[rel] = prev_hashes[rel]
            reused += 1
            continue
        fpath = Path(root_str) / rel
        if fpath.is_symlink() or not fpath.is_file():
            # Record link target digest for symlinks so target swaps are detected.
            if fpath.is_symlink():
                import hashlib

                target = os.readlink(fpath).encode("utf-8", errors="surrogateescape")
                hashes[rel] = f"symlink-sha256:{hashlib.sha256(target).hexdigest()}"
                hashed += 1
            continue
        digest, _size = _sha256_file(fpath)
        hashes[rel] = digest
        hashed += 1
    return meta, hashes, {"hashed": hashed, "reused": reused}


def diff_workspace_snapshots(
    before: SnapshotMap,
    after: SnapshotMap,
    *,
    prefix: str = "",
) -> tuple[str, ...]:
    """Return sorted relative paths created, modified, or deleted between snapshots."""
    changed: list[str] = []
    keys = before.keys() | after.keys()
    for rel in sorted(keys):
        if before.get(rel) != after.get(rel):
            changed.append(f"{prefix}{rel}" if prefix else rel)
    return tuple(changed)
