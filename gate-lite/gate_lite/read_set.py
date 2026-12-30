"""Out-of-sandbox mounted-file read-set auditor for gate-lite runners.

Runs an OUTER `strace -f -qq -e trace=openat,openat2` tracer on the host
outside the sandboxed child's trust boundary, resolving opened paths under the
host workspace mount directory (never trusting child stdout/logs).

Computes:
  read_set = [{"relpath": ..., "sha256": "sha256:...", "bytes": int}, ...]
  read_set_sha256 = sha256(canonical JSON of read_set)

Honest boundary:
  - Captures `openat`/`openat2` completions with non-negative fd return under
    the workspace mount prefix.
  - Does NOT capture mmap/shared-mem reads of already-open parent fds or
    host-kernel LPE exploits bypassing ptrace.
  - Unprivileged `strace` requires `kernel.yama.ptrace_scope <= 1`.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from continuity_receipt.canon import canonical_bytes, sha256_prefixed

# Matches lines like:
#   12345 openat(AT_FDCWD, "/workspace/secret.txt", O_RDONLY|O_CLOEXEC) = 3
#   12345 openat(AT_FDCWD</workspace>, "public.txt", O_RDONLY|O_CLOEXEC) = 3</workspace/public.txt>
#   12345 openat2(AT_FDCWD, "/workspace/a.txt", {flags=O_RDONLY, ...}, 24) = 4</workspace/a.txt>
_OPENAT_RE = re.compile(
    r'^(?:\[pid\s+\d+\]\s+|\d+\s+)?openat2?\((?:AT_FDCWD|\d+)(?:<[^>]*>)?,\s*"((?:[^"\\]|\\.)*)",\s*(.*?)\)\s*=\s*(\d+)(?:<([^>\n]*)>)?'
)
_UNFINISHED_RE = re.compile(
    r'^(\[pid\s+\d+\]\s+|\d+\s+)?(openat2?\(.*?)\s*<unfinished \.\.\.>$'
)
_RESUMED_RE = re.compile(
    r'^(\[pid\s+\d+\]\s+|\d+\s+)?<\.\.\.\s+openat2?\s+resumed>\s*(.*)$'
)
_WRITE_ONLY_RE = re.compile(r"\bO_WRONLY\b")
_DIRECTORY_RE = re.compile(r"\bO_DIRECTORY\b")
_STRACE_ESCAPE_RE = re.compile(r'\\([0-7]{1,3}|x[0-9a-fA-F]{2}|.)')
_C_ESCAPES: dict[str, bytes] = {
    "a": b"\a",
    "b": b"\b",
    "f": b"\f",
    "n": b"\n",
    "r": b"\r",
    "t": b"\t",
    "v": b"\v",
    "\\": b"\\",
    '"': b'"',
    "'": b"'",
}

ENFORCER_TIER_BY_CLASS: dict[str, str] = {
    "landlock": "landlock-only",
    "bwrap": "bwrap-only",
    "bwrap-landlock": "bwrap-landlock",
    "microvm-fc": "microvm-fc",
    "none": "none",
}


def enforcer_tier_for_class(sandbox_class: str | None) -> str:
    """Map runner `sandbox_class` to the canonical `enforcer_tier` enum."""
    cls = (sandbox_class or "unknown").strip()
    return ENFORCER_TIER_BY_CLASS.get(cls, cls)


def _sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    return f"sha256:{h.hexdigest()}", size


def _unescape_strace_path(raw: str) -> str:
    if "\\" not in raw:
        return raw
    out = bytearray()
    pos = 0
    for m in _STRACE_ESCAPE_RE.finditer(raw):
        if m.start() > pos:
            out.extend(raw[pos : m.start()].encode("utf-8", errors="surrogateescape"))
        esc = m.group(1)
        if esc[0] in "01234567":
            out.append(int(esc, 8) & 0xFF)
        elif esc[0] == "x":
            out.append(int(esc[1:], 16) & 0xFF)
        elif esc in _C_ESCAPES:
            out.extend(_C_ESCAPES[esc])
        else:
            out.extend(esc.encode("utf-8", errors="surrogateescape"))
        pos = m.end()
    if pos < len(raw):
        out.extend(raw[pos:].encode("utf-8", errors="surrogateescape"))
    return os.fsdecode(bytes(out))


def parse_read_set_from_strace(
    strace_log: str,
    *,
    host_workspace: Path | str,
    mount_prefix: str = "/workspace",
) -> list[dict[str, Any]]:
    """Extract sorted unique `(relpath, sha256, bytes)` for mounted files opened for read."""
    ws_resolved = Path(host_workspace).resolve()
    seen: set[str] = set()
    entries: list[dict[str, Any]] = []
    prefixes = [mount_prefix.rstrip("/") + "/"]
    ws_prefix = str(ws_resolved).rstrip("/") + "/"
    if ws_prefix not in prefixes:
        prefixes.append(ws_prefix)
    pending_by_pid: dict[str, str] = {}

    for raw_line in strace_log.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_unfin = _UNFINISHED_RE.match(line)
        if m_unfin:
            pid_key = (m_unfin.group(1) or "").strip()
            pending_by_pid[pid_key] = (m_unfin.group(1) or "") + m_unfin.group(2)
            continue
        m_res = _RESUMED_RE.match(line)
        if m_res:
            pid_key = (m_res.group(1) or "").strip()
            prefix_part = pending_by_pid.pop(pid_key, None)
            if prefix_part is None:
                continue
            line = prefix_part + m_res.group(2)
        m = _OPENAT_RE.match(line)
        if not m:
            continue
        raw_path, flags, _fd, raw_fd_path = m.group(1), m.group(2), m.group(3), m.group(4)
        if _WRITE_ONLY_RE.search(flags) or _DIRECTORY_RE.search(flags):
            continue
        path_str = _unescape_strace_path(raw_fd_path if raw_fd_path else raw_path)
        rel: str | None = None
        for p in prefixes:
            if path_str.startswith(p):
                rel = os.path.normpath(path_str[len(p):])
                break
        if rel is None or rel in (".", "") or rel.startswith("..") or rel in seen:
            continue
        host_file = (ws_resolved / rel).resolve()
        if ws_resolved not in host_file.parents or not host_file.is_file():
            continue
        seen.add(rel)
        digest, size = _sha256_file(host_file)
        entries.append({"relpath": rel, "sha256": digest, "bytes": size})

    entries.sort(key=lambda e: e["relpath"])
    return entries


def compute_read_set_commitment(entries: list[dict[str, Any]]) -> str:
    """Compute canonical SHA-256 commitment over sorted read-set manifest."""
    return sha256_prefixed(canonical_bytes(entries))


def build_strace_argv(inner_argv: list[str], trace_path: Path) -> list[str]:
    """Wrap `inner_argv` in an outer host `strace` tracing `openat`/`openat2`."""
    if not shutil.which("strace"):
        raise RuntimeError("strace binary not found (required for --audit-read-set)")
    return [
        "strace",
        "-f",
        "-qq",
        "-y",
        "-e",
        "trace=openat,openat2",
        "-s",
        "4096",
        "-o",
        str(trace_path),
        *inner_argv,
    ]


def make_trace_tempfile() -> Path:
    """Create a temporary trace file path for `strace -o`."""
    tf = tempfile.NamedTemporaryFile(
        prefix="mandala-readset-", suffix=".trace", delete=False
    )
    tf.close()
    return Path(tf.name)


def summarize_trace_file(
    trace_path: Path,
    *,
    host_workspace: Path | str | None,
    mount_prefix: str = "/workspace",
    unlink: bool = True,
) -> dict[str, Any]:
    """Parse trace output, optionally unlink temp file, and return read-set summary."""
    try:
        trace_text = trace_path.read_text(encoding="utf-8", errors="replace") if trace_path.is_file() else ""
    finally:
        if unlink:
            trace_path.unlink(missing_ok=True)
    if not host_workspace:
        entries: list[dict[str, Any]] = []
    else:
        entries = parse_read_set_from_strace(
            trace_text,
            host_workspace=Path(host_workspace),
            mount_prefix=mount_prefix,
        )
    return {
        "read_set": entries,
        "read_set_count": len(entries),
        "read_set_sha256": compute_read_set_commitment(entries),
        "read_set_observer": "ptrace-strace",
    }
