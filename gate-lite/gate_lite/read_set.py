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
#   12345 openat2(AT_FDCWD, "/workspace/a.txt", {flags=O_RDONLY, ...}, 24) = 4
_OPENAT_RE = re.compile(
    r'^(?:\[pid\s+\d+\]\s+|\d+\s+)?openat2?\([^,]+,\s*"((?:[^"\\]|\\.)*)",\s*(.*?)\)\s*=\s*(\d+)\b'
)
_WRITE_ONLY_RE = re.compile(r"\bO_WRONLY\b")
_DIRECTORY_RE = re.compile(r"\bO_DIRECTORY\b")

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
    return raw.encode("latin-1").decode("unicode_escape")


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
    prefix = mount_prefix.rstrip("/") + "/"

    for line in strace_log.splitlines():
        m = _OPENAT_RE.match(line.strip())
        if not m:
            continue
        raw_path, flags, _fd = m.group(1), m.group(2), m.group(3)
        if _WRITE_ONLY_RE.search(flags) or _DIRECTORY_RE.search(flags):
            continue
        path_str = _unescape_strace_path(raw_path)
        if not path_str.startswith(prefix):
            continue
        rel = os.path.normpath(path_str[len(prefix):])
        if rel in (".", "") or rel.startswith("..") or rel in seen:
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
