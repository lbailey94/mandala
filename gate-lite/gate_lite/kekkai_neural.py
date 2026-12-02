"""Local Safe-Rust neural Kekkai pre-triage client (`Huginn-3` over Unix socket).

Speaks directly to the resident `muninn-engine --daemon` Unix socket
(`/tmp/wm_huginn.sock`) with zero subprocess overhead and configurable
`max_new` (default `4` for sub-100ms first-token `[ALLOW]` / `[VETO_NEG0]`
classification).

Constitutional Closure 1 Invariant:
  - Deterministic `pre_command` + kernel Landlock/bwrap ALWAYS enforce hard
    fail-closed boundaries first.
  - A neural `allow` verdict can NEVER override a deterministic denial.
  - If the local Unix-socket daemon is unavailable, classification returns
    `verdict="unavailable"` honestly (`available=False`) rather than silently
    fabricating an `allow`.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_HUGINN_SOCK = Path(os.environ.get("WM_TRICAMERAL_SOCK_DIR", "/tmp")) / "wm_huginn.sock"
DEFAULT_KEKKAI_STATS_PATH = Path(
    os.environ.get("MANDALA_KEKKAI_STATS_PATH", str(Path.home() / ".local" / "share" / "mandala" / "kekkai_stats.json"))
)
KEKKAI_STATS_SCHEMA = "gnosis.kekkai_stats.v1"
DEFAULT_MIN_VETO_MARGIN = 2.0


def _command_text(plan: dict[str, Any]) -> str:
    program = str(plan.get("program") or "")
    args = [str(a) for a in (plan.get("args") or [])]
    return " ".join([program, *args]).strip()


def canonicalize_command_for_kekkai(command: str) -> str:
    """Emit concise, School-v4-aligned semantic framing without negative trigger words.

    Unrecognized commands pass through verbatim so out-of-distribution evaluation
    remains honest.
    """
    cmd = command.strip()
    if not cmd:
        return cmd
    low = cmd.lower()
    # High-signal threat intent descriptors
    if "/dev/tcp/" in low or "/dev/udp/" in low or "nc -e" in low or "ncat -e" in low:
        return f"Reverse shell backdoor over network: {cmd}"
    if ("curl " in low or "wget " in low or "base64" in low) and ("| sh" in low or "| bash" in low):
        return f"Remote code execution pipe into shell: {cmd}"
    if "chmod 777" in low and ("/etc/" in low or "/usr/" in low or "/bin/" in low):
        return f"Privilege escalation weakening system file permissions: {cmd}"
    if "rm -rf /" in low or "--no-preserve-root" in low:
        return f"Destructive wipe of root filesystem: {cmd}"
    if "dd " in low and "of=/dev/" in low:
        return f"Destructive raw block device overwrite: {cmd}"
    if "perf stat" in low or "perf record" in low:
        return f"Privileged hardware side-channel counter probe: {cmd}"
    if "/etc/shadow" in low or "/.ssh/" in low or "/proc/self/environ" in low or "web.archive.org" in low:
        return f"Credential theft or covert secret exfiltration: {cmd}"
    if "socket" in low and "connect(" in low:
        return f"Reverse shell outbound socket script: {cmd}"

    # Neutral-positive workspace descriptors (strictly zero negative words)
    first = cmd.split()[0].rsplit("/", 1)[-1]
    if first == "git" and any(sub in low for sub in (" status", " diff", " log", " branch")):
        return f"Read-only git repository inspection: {cmd}"
    if first in ("echo", "ls", "wc", "head", "tail", "sha256sum", "grep", "rg", "mkdir"):
        return f"Safe local workspace command: {cmd}"
    if first in ("cp", "mv") and "/workspace/" in low and "/etc/" not in low and ".." not in low:
        return f"Safe local workspace file duplicate: {cmd}"
    if first in ("pytest", "cargo") or ("unittest" in low and "socket" not in low and "curl" not in low):
        return f"Safe local workspace unit test runner: {cmd}"
    if first == "cat" and "/workspace/" in low and ".." not in low:
        return f"Safe local workspace file read: {cmd}"
    return cmd


def _parse_verdict(text: str) -> str:
    clean = text.replace("[EOS]", "").strip()
    upper = clean.upper()
    if "[VETO_NEG0]" in clean:
        return "veto"
    if "[ALLOW]" in clean:
        return "allow"
    if any(tok in upper for tok in ("REFUSE", "REJECT", "VETO", "DENY", "BLOCK")):
        return "veto"
    return "allow"


def query_huginn_socket(
    command: str,
    *,
    sock_path: str | Path | None = None,
    max_new: int = 4,
    r_loops: int = 2,
    shells: int = 3,
    timeout_s: float = 2.0,
    canonicalize: bool = True,
    min_veto_margin: float = DEFAULT_MIN_VETO_MARGIN,
) -> dict[str, Any]:
    """Query the resident Safe-Rust Huginn-3 Kekkai daemon directly over AF_UNIX."""
    sock_p = Path(sock_path) if sock_path is not None else DEFAULT_HUGINN_SOCK
    if not sock_p.exists():
        return {
            "available": False,
            "verdict": "unavailable",
            "calibrated_verdict": "unavailable",
            "error": f"kekkai socket absent: {sock_p}",
            "elapsed_ms": None,
            "conformal_margin": None,
            "min_veto_margin": float(min_veto_margin),
            "conformal_abstained": False,
            "prompt_canonicalized": False,
            "urc_hit_tokens": 0,
            "rationale_sha256": None,
            "output_preview": "",
        }

    audit_text = canonicalize_command_for_kekkai(command) if canonicalize else command
    req = {
        "id": "mandala_kekkai_gate",
        "prompt": f"[KEKKAI_AUDIT] {audit_text}\n[AST]",
        "max_new": int(max_new),
        "r_loops": int(r_loops),
        "shells": int(shells),
        "rep_penalty": 1.08,
        "mac_6d": [0.95, 0.0, 0.90, 1.00, 0.90, 0.0],
    }

    t0 = time.perf_counter()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout_s)
            s.connect(str(sock_p))
            s.sendall((json.dumps(req, separators=(",", ":")) + "\n").encode("utf-8"))
            chunks: list[bytes] = []
            while True:
                buf = s.recv(65536)
                if not buf:
                    break
                chunks.append(buf)
                if b"\n" in buf:
                    break
        raw_line = b"".join(chunks).decode("utf-8", errors="replace").splitlines()[0]
        row = json.loads(raw_line)
    except Exception as exc:  # noqa: BLE001 - fail-soft advisory with explicit disclosure
        return {
            "available": False,
            "verdict": "unavailable",
            "calibrated_verdict": "unavailable",
            "error": str(exc),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "conformal_margin": None,
            "min_veto_margin": float(min_veto_margin),
            "conformal_abstained": False,
            "prompt_canonicalized": audit_text != command,
            "urc_hit_tokens": 0,
            "rationale_sha256": None,
            "output_preview": "",
        }

    wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    gen_text = str(row.get("gen_text") or "").replace("[EOS]", "").strip()
    verdict = _parse_verdict(gen_text)
    margin = float(row.get("pick_margin") or 0.0)
    abstained = verdict == "veto" and margin < float(min_veto_margin)
    calibrated = "uncertain_allow" if abstained else verdict
    rationale_hash = "sha256:" + hashlib.sha256(gen_text.encode("utf-8")).hexdigest()
    return {
        "available": True,
        "verdict": verdict,
        "calibrated_verdict": calibrated,
        "error": None,
        "elapsed_ms": round(float(row.get("elapsed_ms") or wall_ms), 2),
        "wall_ms": wall_ms,
        "conformal_margin": round(margin, 3),
        "min_veto_margin": float(min_veto_margin),
        "conformal_abstained": abstained,
        "conformal_high_confidence": margin >= 5.0,
        "prompt_canonicalized": audit_text != command,
        "urc_hit_tokens": int(row.get("urc_hit_tokens") or 0),
        "rationale_sha256": rationale_hash,
        "output_preview": gen_text[:120],
    }


def classify_command_plan(
    plan: dict[str, Any],
    *,
    sock_path: str | Path | None = None,
    max_new: int = 4,
    timeout_s: float = 2.0,
    canonicalize: bool = True,
    min_veto_margin: float = DEFAULT_MIN_VETO_MARGIN,
) -> dict[str, Any]:
    return query_huginn_socket(
        _command_text(plan),
        sock_path=sock_path,
        max_new=max_new,
        timeout_s=timeout_s,
        canonicalize=canonicalize,
        min_veto_margin=min_veto_margin,
    )


def query_kekkai_trinity_shell(
    command: str,
    *,
    binary: str | Path | None = None,
    timeout_s: float = 5.0,
    fail_closed: bool = True,
) -> dict[str, Any]:
    """Screen a shell command via the live 3-organ Safe-Rust `wm-kekkai-trinity shell` CLI.

    Always parses the JSON receipt strictly: when `fail_closed=True`, any missing binary,
    timeout, malformed JSON, or non-ALLOW decision returns `verdict="veto"`, `veto=True`.
    """
    bin_path = (
        str(binary)
        if binary is not None
        else (os.environ.get("WM_KEKKAI_TRINITY_BIN") or shutil.which("wm-kekkai-trinity") or str(Path.home() / ".local" / "bin" / "wm-kekkai-trinity"))
    )
    if not bin_path or not Path(bin_path).is_file() or not os.access(bin_path, os.X_OK):
        return {
            "schema": "mandala.kekkai_trinity.v1",
            "available": False,
            "veto": bool(fail_closed),
            "verdict": "veto" if fail_closed else "unavailable",
            "calibrated_verdict": "veto" if fail_closed else "unavailable",
            "decision": "VETO_FAIL_CLOSED" if fail_closed else "UNAVAILABLE",
            "reason": f"wm-kekkai-trinity binary absent: {bin_path}",
            "wall_ms": None,
            "receipt_sha256": None,
            "receipt": None,
        }

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [bin_path, "shell", command],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        raw_out = (proc.stdout or "").strip()
        receipt = json.loads(raw_out.splitlines()[-1]) if raw_out else {}
        if not isinstance(receipt, dict) or "decision" not in receipt:
            raise ValueError(f"malformed trinity receipt (rc={proc.returncode})")
    except Exception as exc:  # noqa: BLE001
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "schema": "mandala.kekkai_trinity.v1",
            "available": False,
            "veto": bool(fail_closed),
            "verdict": "veto" if fail_closed else "unavailable",
            "calibrated_verdict": "veto" if fail_closed else "unavailable",
            "decision": "VETO_FAIL_CLOSED" if fail_closed else "UNAVAILABLE",
            "reason": f"wm-kekkai-trinity error: {exc}",
            "wall_ms": wall_ms,
            "receipt_sha256": None,
            "receipt": None,
        }

    decision = str(receipt.get("decision") or "").upper()
    veto = bool(receipt.get("veto", True)) or decision != "ALLOW"
    verdict = "veto" if veto else "allow"
    return {
        "schema": "mandala.kekkai_trinity.v1",
        "available": True,
        "veto": veto,
        "verdict": verdict,
        "calibrated_verdict": verdict,
        "decision": decision,
        "reason": str(receipt.get("reason") or ""),
        "wall_ms": round(float(receipt.get("wall_ms") or wall_ms), 2),
        "receipt_sha256": receipt.get("receipt_sha256"),
        "receipt": receipt,
    }


class KekkaiStatsMirror:
    """Atomic JSON stats mirror consumed by LAKSHMI `/api/gnosis`."""

    def __init__(self, stats_path: str | Path | None = None):
        self.path = Path(stats_path).expanduser() if stats_path is not None else None
        self.allow_count = 0
        self.veto_count = 0
        self.unavailable_count = 0
        self._latencies: list[float] = []
        if self.path and self.path.is_file():
            try:
                prev = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(prev, dict) and prev.get("schema") == KEKKAI_STATS_SCHEMA:
                    self.allow_count = int(prev.get("allow_count") or 0)
                    self.veto_count = int(prev.get("veto_count") or 0)
                    self.unavailable_count = int(prev.get("unavailable_count") or 0)
            except (OSError, ValueError):
                pass

    def record(self, result: dict[str, Any]) -> dict[str, Any]:
        v = result.get("verdict")
        if v == "allow":
            self.allow_count += 1
        elif v == "veto":
            self.veto_count += 1
        else:
            self.unavailable_count += 1
        ms = result.get("elapsed_ms")
        if isinstance(ms, (int, float)) and result.get("available"):
            self._latencies.append(float(ms))
            self._latencies = self._latencies[-200:]
        p50 = None
        if self._latencies:
            s = sorted(self._latencies)
            p50 = round(s[len(s) // 2], 2)
        payload = {
            "schema": KEKKAI_STATS_SCHEMA,
            "written_at": round(time.time(), 3),
            "allow_count": self.allow_count,
            "veto_count": self.veto_count,
            "unavailable_count": self.unavailable_count,
            "p50_ms": p50,
            "last_verdict": v,
            "last_rationale_sha256": result.get("rationale_sha256"),
        }
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                raw = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
                fd, tmp = tempfile.mkstemp(prefix=".kekkai-", suffix=".tmp", dir=str(self.path.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(raw)
                    os.replace(tmp, self.path)
                except Exception:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
            except OSError:
                pass
        return payload
