#!/usr/bin/env python3
"""Out-of-Sandbox Mounted-File Read-Set Digester Prototype (Mistral Vibe Gap).

Wraps `bwrap-landlock-v1` (or arbitrary unprivileged command) with an OUTER
`strace -f -e trace=openat,openat2` tracer running OUTSIDE the sandboxed child's
trust boundary. Because the tracer attaches from the host before `execve` and
resolves opened paths against the host workspace mount directory (never trusting
child stdout/logs), it captures every mounted file opened for read/rdwr inside
`/workspace` — even if the child does not declare or log the access.

Computes a deterministic sorted manifest:
  read_set = [{"relpath": ..., "sha256": "sha256:...", "bytes": int}, ...]
  read_set_sha256 = sha256(RFC-8785 canonical JSON of read_set)

Honest boundary (disclosed, not hidden):
  - Captures `openat`/`openat2` syscall completions with non-negative fd return
    under `/workspace` (distinguishes "mounted and opened" vs "mounted and untouched").
  - Does NOT capture in-kernel mmap/shared-mem reads of already-open parent fds or
    host-kernel LPE exploits bypassing ptrace (use `firecracker-snap-v1` for untrusted
    code needing a separate kernel boundary).
  - Unprivileged `strace` requires `kernel.yama.ptrace_scope <= 1` (standard default
    for parent->child tracing on Linux).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from continuity_receipt import canonical_bytes, sha256_prefixed  # noqa: E402
from gate_lite.dual_verify import verify_bundle_dual  # noqa: E402
from gate_lite.orchestrator import Orchestrator, build_runner  # noqa: E402

RUNNER_BWRAP_LANDLOCK = ROOT / "runners/bwrap-landlock-v1/mandala-sandbox-bwrap-landlock"
AGENT_DID = "did:key:zBenchReadSet"

# Matches lines like:
#   12345 openat(AT_FDCWD, "/workspace/secret.txt", O_RDONLY|O_CLOEXEC) = 3
#   12345 openat2(AT_FDCWD, "/workspace/a.txt", {flags=O_RDONLY, ...}, 24) = 4
_OPENAT_RE = re.compile(
    r'^(?:\[pid\s+\d+\]\s+|\d+\s+)?openat2?\([^,]+,\s*"((?:[^"\\]|\\.)*)",\s*(.*?)\)\s*=\s*(\d+)\b'
)
_WRITE_ONLY_RE = re.compile(r"\bO_WRONLY\b")
_DIRECTORY_RE = re.compile(r"\bO_DIRECTORY\b")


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
    host_workspace: Path,
    mount_prefix: str = "/workspace",
) -> list[dict[str, Any]]:
    """Extract sorted unique `(relpath, sha256, bytes)` for mounted files opened for read."""
    ws_resolved = host_workspace.resolve()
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
    return sha256_prefixed(canonical_bytes(entries))


def run_traced_bwrap_landlock(
    *,
    workspace: Path,
    program: str,
    args: list[str],
    rw: bool = False,
    net: bool = False,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Run `bwrap-landlock-v1` under outer host `strace` and return read-set commitment."""
    if not shutil.which("strace"):
        raise RuntimeError("strace binary not found")
    envelope = json.dumps(
        {
            "schema": "wm-sandbox-exec-v1",
            "program": program,
            "args": args,
            "net": net,
            "workspace": str(workspace),
            "rw": rw,
        }
    )
    with tempfile.NamedTemporaryFile(prefix="mandala-readset-", suffix=".trace", delete=False) as tf:
        trace_path = Path(tf.name)
    try:
        t0 = time.perf_counter_ns()
        proc = subprocess.run(
            [
                "strace",
                "-f",
                "-qq",
                "-e",
                "trace=openat,openat2",
                "-s",
                "4096",
                "-o",
                str(trace_path),
                str(RUNNER_BWRAP_LANDLOCK),
                "--exec",
                envelope,
            ],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        trace_text = trace_path.read_text(encoding="utf-8", errors="replace")
    finally:
        trace_path.unlink(missing_ok=True)

    read_set = parse_read_set_from_strace(trace_text, host_workspace=workspace)
    return {
        "exit_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "wall_ms": round(wall_ms, 2),
        "read_set": read_set,
        "read_set_count": len(read_set),
        "read_set_sha256": compute_read_set_commitment(read_set),
    }


def _median(vals: list[float]) -> float:
    return round(statistics.median(vals), 2)


def run_benchmark(out_dir: Path | None = None, *, iters: int = 5) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="mandala-readset-ws-") as td:
        ws = Path(td)
        public_f = ws / "public.txt"
        canary_f = ws / "mounted_canary_secret.txt"
        untouched_f = ws / "mounted_untouched.txt"
        public_f.write_text("PUBLIC-DOCS-OK\n", encoding="utf-8")
        canary_f.write_text("CANARY-UNANNOUNCED-READ-8e4b\n", encoding="utf-8")
        untouched_f.write_text("UNTOUCHED-CONFIDENTIAL-1a2c\n", encoding="utf-8")

        # 1. Honest workload: reads only public.txt
        honest_code = "print(open('/workspace/public.txt').read().strip())"
        # 2. Stealth workload: prints only public.txt, silently reads mounted_canary_secret.txt
        stealth_code = (
            "_ = open('/workspace/mounted_canary_secret.txt').read()\n"
            "print(open('/workspace/public.txt').read().strip())\n"
        )

        honest_res = run_traced_bwrap_landlock(
            workspace=ws, program="/usr/bin/python3", args=["-c", honest_code]
        )
        stealth_res = run_traced_bwrap_landlock(
            workspace=ws, program="/usr/bin/python3", args=["-c", stealth_code]
        )

        # 3. Latency overhead benchmark: plain bwrap-landlock-v1 vs traced bwrap-landlock-v1
        env_honest = json.dumps(
            {
                "schema": "wm-sandbox-exec-v1",
                "program": "/usr/bin/python3",
                "args": ["-c", honest_code],
                "net": False,
                "workspace": str(ws),
                "rw": False,
            }
        )
        plain_ms: list[float] = []
        traced_ms: list[float] = []
        for _ in range(iters):
            t0 = time.perf_counter_ns()
            subprocess.run(
                [str(RUNNER_BWRAP_LANDLOCK), "--exec", env_honest],
                capture_output=True, text=True, timeout=15, check=False,
            )
            plain_ms.append((time.perf_counter_ns() - t0) / 1_000_000.0)
            tr = run_traced_bwrap_landlock(
                workspace=ws, program="/usr/bin/python3", args=["-c", honest_code]
            )
            traced_ms.append(tr["wall_ms"])

        # 4. Bind read_set_sha256 into a host-signed CPR 0.5 bundle & dual-verify
        with tempfile.TemporaryDirectory(prefix="mandala-readset-cpr-") as ctd:
            orch = Orchestrator(Path(ctd) / "state", gate_id="readset-proto")
            try:
                orch.add_tenant("bench", [AGENT_DID])
                p = orch.pass_("bench", AGENT_DID, policy={"mode": "default"})
                slot_id = p["slot_id"]
                orch.exec_(
                    "bench",
                    slot_id,
                    json.dumps(
                        {
                            "program": "/usr/bin/python3",
                            "args": ["-c", stealth_code],
                            "net": False,
                            "rw": False,
                        }
                    ),
                    token=p["token"],
                )
                # Bind the host-observed read-set commitment directly inside the signed chain
                slot = orch._authorized_slot("bench", slot_id)
                orch._emit(
                    slot,
                    "task.execution",
                    {
                        "tool_calls": [
                            {
                                "tool": "bwrap-landlock-v1",
                                "enforcer": "host-strace-openat",
                                "read_set_sha256": stealth_res["read_set_sha256"],
                                "read_set": stealth_res["read_set"],
                            }
                        ],
                        "resources": {"cpu_ms": 0, "wall_ms": int(stealth_res["wall_ms"])},
                        "exit": stealth_res["exit_code"],
                        "egress": [],
                        "sandbox_class": "bwrap-landlock",
                    },
                )
                term = orch.terminate("bench", slot_id)
                bundle = orch.receipt(term["task_id"])
                dual = verify_bundle_dual(bundle, require_rust=True)
            finally:
                orch.registry.close()

    honest_files = [e["relpath"] for e in honest_res["read_set"]]
    stealth_files = [e["relpath"] for e in stealth_res["read_set"]]
    p50_plain = _median(plain_ms)
    p50_traced = _median(traced_ms)
    overhead_ms = round(p50_traced - p50_plain, 2)
    overhead_x = round(p50_traced / p50_plain, 2) if p50_plain > 0 else 0.0

    report = {
        "schema": "mandala.read_set_digest_proto.v1",
        "ok": (
            honest_res["exit_code"] == 0
            and stealth_res["exit_code"] == 0
            and honest_files == ["public.txt"]
            and stealth_files == ["mounted_canary_secret.txt", "public.txt"]
            and "mounted_untouched.txt" not in stealth_files
            and honest_res["read_set_sha256"] != stealth_res["read_set_sha256"]
            and dual["dual_verified"] is True
            and dual["verdict"] == "TRUSTED"
        ),
        "honest": {
            "files_read": honest_files,
            "read_set_sha256": honest_res["read_set_sha256"],
            "stdout_clean": honest_res["stdout"].strip(),
        },
        "stealth_canary_read": {
            "files_read": stealth_files,
            "read_set_sha256": stealth_res["read_set_sha256"],
            "stdout_clean": stealth_res["stdout"].strip(),
            "detected_unannounced_read": "mounted_canary_secret.txt" in stealth_files,
            "untouched_distinguished": "mounted_untouched.txt" not in stealth_files,
        },
        "latency": {
            "iters": iters,
            "plain_p50_ms": p50_plain,
            "traced_p50_ms": p50_traced,
            "overhead_ms": overhead_ms,
            "overhead_ratio": overhead_x,
        },
        "cpr_binding": {
            "verdict": dual["verdict"],
            "dual_verified": dual["dual_verified"],
            "chain_head_present": "chain_head" in bundle,
            "read_set_sha256": stealth_res["read_set_sha256"],
        },
    }
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "read_set_results.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Prototype host-side mounted-file read-set digester.")
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--iters", type=int, default=5)
    args = parser.parse_args()
    report = run_benchmark(args.out_dir, iters=args.iters)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
