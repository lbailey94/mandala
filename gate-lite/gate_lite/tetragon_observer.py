"""Unprivileged adapter & contract for the privileged `ebpf-tetragon` observer tier.

Closes the unprivileged `fanotify-fid` gaps (new-subdir `mkdir` race, async
`FAN_Q_OVERFLOW`, unshared-PID-ns `pid=0`, and non-blocking event delivery) on
privileged Linux VPS hosts (`CAP_BPF + CAP_PERFMON`, zero Yama `ptrace_scope`
conflict), without requiring root privileges to parse, validate, or unit-test.

Consumes real Cilium Tetragon `tetra getevents -o json` JSONL streams
(compatible with `MANDALAOS_SOVEREIGN/scripts/fixtures/tetragon-shadow-sample.jsonl`)
and emits `gate_lite.karmic_effects.ObservedEffects(observer="ebpf-tetragon", ...)`
plus a read-set commitment matching `gate_lite.read_set`.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .karmic_effects import ObservedEffects
from .read_set import _sha256_file, compute_read_set_commitment

OBSERVER_NAME = "ebpf-tetragon"

# Kernel hooks expected for full Mandala effect coverage (observe or enforcing).
REQUIRED_OBSERVE_HOOKS: frozenset[str] = frozenset(
    {
        "security_file_open",
        "security_inode_create",
        "security_inode_mkdir",
        "security_inode_unlink",
        "security_inode_rename",
    }
)
OPTIONAL_EGRESS_HOOKS: frozenset[str] = frozenset({"tcp_connect", "udp_sendmsg"})

# Actions prohibited in observe-only policies (Yama v0 discipline).
ENFORCING_ACTIONS: tuple[str, ...] = ("Override", "Sigkill", "Signal")

_WRITE_PERM_TOKENS: frozenset[str] = frozenset(
    {"MAY_WRITE", "MAY_APPEND", "O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC"}
)
_ACTION_RE = re.compile(
    r"(?:^\s*(?:-\s+)?|\{\s*|,\s*)action\s*:\s*['\"]?([A-Za-z0-9_]+)['\"]?(?=\s*[,}]|\s*$)",
    re.MULTILINE,
)


def _strip_yaml_comment(line: str) -> str:
    """Strip unquoted `# ...` YAML comments from a single line."""
    quote: str | None = None
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if quote == '"' and ch == "\\":
            escaped = True
            continue
        if ch in ("'", '"'):
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
            continue
        if ch == "#" and quote is None:
            return line[:i]
    return line


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)
_CALL_RE = re.compile(r"^\s*-\s*call\s*:\s*['\"]?([A-Za-z0-9_]+)['\"]?\s*$", re.MULTILINE)
_KIND_RE = re.compile(r"^\s*kind\s*:\s*['\"]?([A-Za-z0-9_]+)['\"]?\s*$", re.MULTILINE)
_APIVERSION_RE = re.compile(r"^\s*apiVersion\s*:\s*['\"]?([A-Za-z0-9_./]+)['\"]?\s*$", re.MULTILINE)


@dataclass(frozen=True)
class TetragonCapabilityReport:
    """Read-only host capability probe for the `ebpf-tetragon` tier."""

    available: bool
    reason: str
    tetra_binary: str | None
    btf_present: bool
    unprivileged_bpf_disabled: int | None
    yama_ptrace_scope: int | None
    lsms: tuple[str, ...]
    yama_conflict: bool = False  # eBPF-LSM / kprobes never conflict with Yama ptrace_scope

    def to_dict(self) -> dict[str, Any]:
        return {
            "observer": OBSERVER_NAME,
            "available": self.available,
            "reason": self.reason,
            "tetra_binary": self.tetra_binary,
            "btf_present": self.btf_present,
            "unprivileged_bpf_disabled": self.unprivileged_bpf_disabled,
            "yama_ptrace_scope": self.yama_ptrace_scope,
            "lsms": list(self.lsms),
            "yama_conflict": self.yama_conflict,
        }


def _read_text_safe(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def detect_tetragon_capability(
    *,
    euid: int | None = None,
    proc_root: str = "/proc",
    sys_root: str = "/sys",
    tetra_path: str | None = None,
) -> TetragonCapabilityReport:
    """Read-only capability check (no root escalation, no daemon mutation)."""
    eff_uid = os.geteuid() if euid is None else int(euid)
    tetra_bin = tetra_path if tetra_path is not None else shutil.which("tetra")
    btf_present = Path(sys_root, "kernel/btf/vmlinux").is_file()
    raw_bpf = _read_text_safe(str(Path(proc_root, "sys/kernel/unprivileged_bpf_disabled")))
    unpriv_bpf = int(raw_bpf) if raw_bpf is not None and raw_bpf.isdigit() else None
    raw_yama = _read_text_safe(str(Path(proc_root, "sys/kernel/yama/ptrace_scope")))
    yama_scope = int(raw_yama) if raw_yama is not None and raw_yama.isdigit() else None
    raw_lsm = _read_text_safe(str(Path(sys_root, "kernel/security/lsm")))
    lsms = tuple(x.strip() for x in (raw_lsm or "").split(",") if x.strip())

    if not btf_present:
        reason = "btf_vmlinux_missing"
        avail = False
    elif eff_uid != 0 and (unpriv_bpf is None or unpriv_bpf >= 1):
        reason = f"unprivileged_bpf_disabled={unpriv_bpf}"
        avail = False
    elif not tetra_bin:
        reason = "tetra_binary_missing"
        avail = False
    elif "bpf" not in lsms and eff_uid != 0:
        reason = "bpf_lsm_not_enabled"
        avail = False
    else:
        reason = "ready"
        avail = True

    return TetragonCapabilityReport(
        available=avail,
        reason=reason,
        tetra_binary=tetra_bin,
        btf_present=btf_present,
        unprivileged_bpf_disabled=unpriv_bpf,
        yama_ptrace_scope=yama_scope,
        lsms=lsms,
        yama_conflict=False,
    )


def validate_tracing_policy_yaml(
    yaml_text: str,
    *,
    observe_only: bool = True,
    require_effect_hooks: bool = False,
) -> dict[str, Any]:
    """Pure-stdlib static validator for Cilium Tetragon `TracingPolicy` YAML."""
    errors: list[str] = []
    api_match = _APIVERSION_RE.search(yaml_text)
    kind_match = _KIND_RE.search(yaml_text)
    api_version = api_match.group(1) if api_match else None
    kind = kind_match.group(1) if kind_match else None
    if api_version != "cilium.io/v1alpha1":
        errors.append(f"unexpected apiVersion: {api_version!r}")
    if kind not in ("TracingPolicy", "TracingPolicyNamespaced"):
        errors.append(f"unexpected kind: {kind!r}")

    stripped_yaml = "\n".join(_strip_yaml_comment(ln) for ln in yaml_text.splitlines())
    hooks = sorted(set(_CALL_RE.findall(stripped_yaml)))
    actions = sorted(set(_ACTION_RE.findall(stripped_yaml)))
    enforcing_found = [a for a in actions if a in ENFORCING_ACTIONS]
    if observe_only and enforcing_found:
        errors.append(f"observe-only policy contains enforcing actions: {enforcing_found}")

    missing_hooks = sorted(REQUIRED_OBSERVE_HOOKS - set(hooks)) if require_effect_hooks else []
    if missing_hooks:
        errors.append(f"missing required effect hooks: {missing_hooks}")

    return {
        "ok": not errors,
        "api_version": api_version,
        "kind": kind,
        "observe_only": observe_only and not enforcing_found,
        "hooks": hooks,
        "actions": actions,
        "enforcing_actions": enforcing_found,
        "missing_required_hooks": missing_hooks,
        "errors": errors,
    }


@dataclass
class TetragonParseSummary:
    """Normalized summary produced by `TetragonEventAdapter`."""

    observer: str = OBSERVER_NAME
    events_total: int = 0
    kprobe_events: int = 0
    exec_events: int = 0
    lost_events: int = 0
    parse_errors: int = 0
    read_paths: tuple[str, ...] = ()
    write_paths: tuple[str, ...] = ()
    outside_read_paths: tuple[str, ...] = ()
    egress_events: tuple[dict[str, Any], ...] = ()
    read_set: list[dict[str, Any]] = field(default_factory=list)
    read_set_count: int = 0
    read_set_sha256: str = ""
    observer_incomplete: bool = False
    incomplete_reasons: tuple[str, ...] = ()
    exec_ids: tuple[str, ...] = ()
    pids: tuple[int, ...] = ()
    mkdir_race_closed: bool = True
    yama_conflict: bool = False

    def to_observed_effects(
        self,
        *,
        enforcer_tier: str = "microvm-fc",
        declared_effect_sha256: str | None = None,
        concurrent_overlap: bool = False,
        observed_head: str | None = None,
        referenced_claims: tuple[str, ...] = (),
        strict_assurance: bool = False,
    ) -> ObservedEffects:
        """Project parsed Tetragon events into `karmic_effects.ObservedEffects`."""
        return ObservedEffects(
            read_paths=self.read_paths,
            write_paths=self.write_paths,
            egress_events=self.egress_events,
            concurrent_overlap=concurrent_overlap,
            observer=OBSERVER_NAME,
            enforcer_tier=enforcer_tier,
            declared_effect_sha256=declared_effect_sha256,
            observed_head=observed_head,
            referenced_claims=referenced_claims,
            strict_assurance=strict_assurance,
            observer_incomplete=self.observer_incomplete,
            incomplete_reasons=self.incomplete_reasons,
        )


def _extract_file_arg(args: list[dict[str, Any]]) -> tuple[str | None, str]:
    """Return `(path, permission_str)` from the first `file_arg` or `path_arg`."""
    for arg in args:
        if not isinstance(arg, dict):
            continue
        farg = arg.get("file_arg")
        if isinstance(farg, dict) and isinstance(farg.get("path"), str):
            return farg["path"], str(farg.get("permission") or "")
        parg = arg.get("path_arg")
        if isinstance(parg, dict) and isinstance(parg.get("path"), str):
            return parg["path"], str(parg.get("permission") or "")
        sarg = arg.get("string_arg")
        if isinstance(sarg, str) and sarg.startswith("/"):
            return sarg, ""
    return None, ""


def _extract_sock_arg(args: list[dict[str, Any]]) -> dict[str, Any] | None:
    for arg in args:
        if not isinstance(arg, dict):
            continue
        sarg = arg.get("sock_arg")
        if isinstance(sarg, dict):
            return sarg
    return None


def _perm_is_write(perm: str, fn_name: str) -> bool:
    if fn_name in (
        "security_inode_create",
        "security_inode_mkdir",
        "security_inode_unlink",
        "security_inode_rename",
        "security_file_truncate",
    ):
        return True
    if not perm:
        return False
    tokens = {t.strip().upper() for t in re.split(r"[|\s,]+", perm) if t.strip()}
    return bool(tokens & _WRITE_PERM_TOKENS)


def _relpath_under_workspace(
    raw_path: str,
    *,
    prefixes: tuple[str, ...],
) -> str | None:
    norm = posixpath.normpath(raw_path)
    for pref in prefixes:
        if norm.startswith(pref):
            rel = norm[len(pref) :]
            if rel and rel != "." and not rel.startswith(".."):
                return rel
    return None


class TetragonEventAdapter:
    """Stateless-friendly JSONL adapter converting Tetragon events to `ObservedEffects`."""

    def __init__(
        self,
        *,
        host_workspace: Path | str | None = None,
        mount_prefix: str = "/workspace",
        allowed_pids: set[int] | None = None,
        allowed_exec_ids: set[str] | None = None,
        sensitive_prefixes: tuple[str, ...] = ("/etc/shadow", "/etc/gshadow", "/.ssh/", "/.aws/"),
        hash_workspace_reads: bool = True,
    ) -> None:
        self.host_workspace = Path(host_workspace).resolve() if host_workspace else None
        self.mount_prefix = mount_prefix.rstrip("/")
        self.allowed_pids = allowed_pids
        self.allowed_exec_ids = allowed_exec_ids
        self.sensitive_prefixes = sensitive_prefixes
        self.hash_workspace_reads = hash_workspace_reads
        prefixes = [self.mount_prefix + "/"]
        if self.host_workspace is not None:
            ws_pref = str(self.host_workspace).rstrip("/") + "/"
            if ws_pref not in prefixes:
                prefixes.append(ws_pref)
        self._prefixes = tuple(prefixes)

    def _matches_scope(self, proc: dict[str, Any]) -> bool:
        if self.allowed_exec_ids is not None:
            if proc.get("exec_id") not in self.allowed_exec_ids:
                return False
        if self.allowed_pids is not None:
            pid = proc.get("pid")
            if not _is_strict_int(pid) or pid not in self.allowed_pids:
                return False
        return True

    def parse_lines(self, lines: Iterable[str]) -> TetragonParseSummary:
        """Parse `tetra getevents -o json` JSONL lines and fail closed on drops/corruption."""
        reads: set[str] = set()
        writes: set[str] = set()
        outside_reads: set[str] = set()
        egress: list[dict[str, Any]] = []
        exec_ids: set[str] = set()
        pids: set[int] = set()
        events_total = 0
        kprobe_events = 0
        exec_events = 0
        lost_events = 0
        parse_errors = 0
        incomplete_reasons: list[str] = []

        for raw in lines:
            line = raw.strip()
            if not line:
                continue
            events_total += 1
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                parse_errors += 1
                continue
            if not isinstance(ev, dict):
                parse_errors += 1
                continue

            if "lost_events" in ev or "lost" in ev:
                cnt = ev.get("lost_events")
                if not _is_strict_int(cnt):
                    cnt = ev.get("lost")
                lost_events += cnt if _is_strict_int(cnt) and cnt > 0 else 1
                continue

            if "process_exec" in ev and isinstance(ev["process_exec"], dict):
                exec_events += 1
                proc = ev["process_exec"].get("process") or {}
                if isinstance(proc, dict) and self._matches_scope(proc):
                    if isinstance(proc.get("exec_id"), str):
                        exec_ids.add(proc["exec_id"])
                    if _is_strict_int(proc.get("pid")):
                        pids.add(proc["pid"])
                continue

            kp = ev.get("process_kprobe")
            if not isinstance(kp, dict):
                continue
            proc = kp.get("process") or {}
            if not isinstance(proc, dict) or not self._matches_scope(proc):
                continue
            kprobe_events += 1
            if isinstance(proc.get("exec_id"), str):
                exec_ids.add(proc["exec_id"])
            if _is_strict_int(proc.get("pid")):
                pids.add(proc["pid"])

            fn_name = str(kp.get("function_name") or "")
            args = kp.get("args") if isinstance(kp.get("args"), list) else []

            if fn_name in OPTIONAL_EGRESS_HOOKS:
                sock = _extract_sock_arg(args)
                if sock is not None:
                    daddr = str(sock.get("daddr") or "").strip()
                    dport = sock.get("dport")
                    dest = f"{daddr}:{dport}" if daddr and dport is not None else daddr or "unknown"
                    action = str(kp.get("action") or "")
                    blocked = action in ("KPROBE_ACTION_OVERRIDE", "KPROBE_ACTION_SIGKILL")
                    egress.append(
                        {
                            "destination": dest,
                            "bytes": 0 if blocked else 1,
                            "allowed": not blocked,
                            "enforcer": OBSERVER_NAME,
                            "enforced": blocked,
                        }
                    )
                continue

            path_str, perm = _extract_file_arg(args)
            if not path_str:
                continue
            rel = _relpath_under_workspace(path_str, prefixes=self._prefixes)
            is_write = _perm_is_write(perm, fn_name)
            if rel is not None:
                if is_write:
                    writes.add(rel)
                else:
                    reads.add(rel)
            else:
                norm_path = posixpath.normpath(path_str)
                if norm_path.startswith("//"):
                    norm_path = "/" + norm_path.lstrip("/")
                if is_write and norm_path.startswith("/tmp/"):
                    writes.add(norm_path)
                elif any(tok in norm_path for tok in self.sensitive_prefixes):
                    outside_reads.add(norm_path)

        if lost_events > 0:
            incomplete_reasons.append("tetragon_lost_events")
        if parse_errors > 0:
            incomplete_reasons.append("tetragon_parse_error")

        read_set_entries: list[dict[str, Any]] = []
        if self.hash_workspace_reads and self.host_workspace is not None:
            for rel in sorted(reads):
                candidate = (self.host_workspace / rel).resolve()
                if self.host_workspace in candidate.parents and candidate.is_file():
                    digest, size = _sha256_file(candidate)
                    read_set_entries.append({"relpath": rel, "sha256": digest, "bytes": size})
        else:
            for rel in sorted(reads):
                read_set_entries.append({"relpath": rel, "sha256": "sha256:" + "0" * 64, "bytes": 0})

        return TetragonParseSummary(
            observer=OBSERVER_NAME,
            events_total=events_total,
            kprobe_events=kprobe_events,
            exec_events=exec_events,
            lost_events=lost_events,
            parse_errors=parse_errors,
            read_paths=tuple(sorted(reads)),
            write_paths=tuple(sorted(writes)),
            outside_read_paths=tuple(sorted(outside_reads)),
            egress_events=tuple(egress),
            read_set=read_set_entries,
            read_set_count=len(read_set_entries),
            read_set_sha256=compute_read_set_commitment(read_set_entries),
            observer_incomplete=bool(incomplete_reasons),
            incomplete_reasons=tuple(incomplete_reasons),
            exec_ids=tuple(sorted(exec_ids)),
            pids=tuple(sorted(pids)),
            mkdir_race_closed=True,
            yama_conflict=False,
        )


def build_unavailable_observed_effects(
    *,
    reason: str,
    enforcer_tier: str = "unknown",
    declared_effect_sha256: str | None = None,
    strict_assurance: bool = True,
) -> ObservedEffects:
    """Fail-closed `ObservedEffects` when `ebpf-tetragon` is unavailable on host."""
    return ObservedEffects(
        observer="none",
        enforcer_tier=enforcer_tier,
        declared_effect_sha256=declared_effect_sha256,
        strict_assurance=strict_assurance,
        observer_incomplete=True,
        incomplete_reasons=(f"tetragon_unavailable:{reason}",),
    )
