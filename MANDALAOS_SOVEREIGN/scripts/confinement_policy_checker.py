#!/usr/bin/env python3
"""Stdlib-only confinement policy checker & honest host capability probe.

Audits:
1. Cilium Tetragon TracingPolicy YAML/JSON files (Tier-0 observe-only discipline).
2. MandalaOS NixOS containment module (`modules/landlock-isolation.nix`) and
   portable sandbox runners (`scripts/mandala-sandbox`, `scripts/landrun-sandbox`).
3. Live host Linux kernel LSM sysfs (`/sys/kernel/security/lsm`) and Landlock ABI
   syscall probe without making kernel-exploit immunity or hypervisor claims.
"""
from __future__ import annotations

import argparse
import ctypes
import errno
import json
import os
import platform
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

TETRAGON_API_VERSION = "cilium.io/v1alpha1"
TETRAGON_KIND = "TracingPolicy"
FORBIDDEN_TIER0_ACTIONS = frozenset(
    {
        "sigkill",
        "override",
        "signal",
        "notifyenforcer",
        "followfd",
        "unfollowfd",
        "copyfd",
    }
)
ALLOWED_OBSERVE_ACTIONS = frozenset({"post"})

# Linux syscall number for landlock_create_ruleset on x86_64 and aarch64.
SYS_LANDLOCK_CREATE_RULESET = 444
LANDLOCK_CREATE_RULESET_VERSION = 1

CLAIM_BOUNDARY_DISCLOSURE = (
    "Shared-kernel process containment only (namespaces/Landlock/LSM). "
    "Does NOT provide kernel-exploit immunity, hypervisor/VM isolation, "
    "hostile-root defense, or hardware/side-channel protection."
)


class YamlParseError(ValueError):
    """Raised when a Tetragon YAML policy cannot be parsed safely."""


@dataclass(frozen=True)
class _Line:
    lineno: int
    indent: int
    text: str


def _strip_comment_and_validate_line(raw: str, lineno: int) -> _Line | None:
    if "\t" in raw[: len(raw) - len(raw.lstrip(" \t"))]:
        raise YamlParseError(f"line {lineno}: tab indentation is forbidden in YAML")

    in_single = False
    in_double = False
    escaped = False
    out_chars: list[str] = []
    for ch in raw:
        if escaped:
            out_chars.append(ch)
            escaped = False
            continue
        if in_double and ch == "\\":
            out_chars.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            out_chars.append(ch)
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            out_chars.append(ch)
            continue
        if ch == "#" and not in_single and not in_double:
            if not out_chars or out_chars[-1].isspace():
                break
        out_chars.append(ch)

    if in_single or in_double:
        raise YamlParseError(f"line {lineno}: unterminated quoted string")

    cleaned = "".join(out_chars).rstrip()
    if not cleaned.strip():
        return None
    indent = len(cleaned) - len(cleaned.lstrip(" "))
    return _Line(lineno=lineno, indent=indent, text=cleaned.lstrip(" "))


def _split_mapping_entry(text: str, lineno: int) -> tuple[str, str | None] | None:
    """Split `key: value` or `key:` outside quotes; return None if not a mapping entry."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            continue
        if ch == ":" and not in_single and not in_double:
            next_ch = text[idx + 1] if idx + 1 < len(text) else ""
            if next_ch == "" or next_ch == " ":
                raw_key = text[:idx].strip()
                if not raw_key:
                    raise YamlParseError(f"line {lineno}: empty mapping key")
                key = str(_parse_scalar(raw_key, lineno))
                rest = text[idx + 1 :].strip()
                return key, (rest if rest != "" else None)
    return None


def _parse_scalar(token: str, lineno: int) -> Any:
    token = token.strip()
    if token == "":
        return None
    if (token.startswith('"') and token.endswith('"')) or (
        token.startswith("'") and token.endswith("'")
    ):
        if len(token) < 2:
            raise YamlParseError(f"line {lineno}: malformed quoted scalar")
        if token.startswith('"'):
            try:
                return json.loads(token)
            except json.JSONDecodeError as exc:
                raise YamlParseError(f"line {lineno}: invalid double-quoted string: {exc}") from exc
        return token[1:-1].replace("''", "'")

    if token.startswith("[") or token.startswith("{"):
        try:
            return json.loads(token)
        except json.JSONDecodeError as exc:
            raise YamlParseError(f"line {lineno}: invalid inline JSON/YAML collection: {exc}") from exc

    low = token.lower()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)", token):
        return int(token)
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)\.[0-9]+", token):
        return float(token)
    if any(ch in token for ch in ('"', "'")):
        raise YamlParseError(f"line {lineno}: unexpected quote in unquoted scalar {token!r}")
    return token


def _is_seq_marker(text: str) -> bool:
    return text == "-" or text.startswith("- ")


def _parse_block(lines: list[_Line], idx: int, indent: int) -> tuple[Any, int]:
    if idx >= len(lines):
        return None, idx
    first = lines[idx]
    if first.indent != indent:
        raise YamlParseError(
            f"line {first.lineno}: expected indent {indent}, got {first.indent}"
        )
    if _is_seq_marker(first.text):
        return _parse_sequence(lines, idx, indent)
    if _split_mapping_entry(first.text, first.lineno) is not None:
        return _parse_mapping(lines, idx, indent)
    return _parse_scalar(first.text, first.lineno), idx + 1


def _parse_sequence(lines: list[_Line], idx: int, seq_indent: int) -> tuple[list[Any], int]:
    items: list[Any] = []
    while idx < len(lines):
        line = lines[idx]
        if line.indent < seq_indent:
            break
        if line.indent > seq_indent:
            raise YamlParseError(
                f"line {line.lineno}: unexpected indent {line.indent} inside sequence at {seq_indent}"
            )
        if not _is_seq_marker(line.text):
            break

        rest = line.text[1:].lstrip(" ")
        if rest == "":
            idx += 1
            if idx < len(lines) and lines[idx].indent > seq_indent:
                child, idx = _parse_block(lines, idx, lines[idx].indent)
                items.append(child)
            else:
                items.append(None)
            continue

        entry_col = seq_indent + (len(line.text) - len(rest))
        mapping_head = _split_mapping_entry(rest, line.lineno)
        if mapping_head is not None:
            mapping, idx = _parse_mapping_from_inline_head(
                lines, idx, line.lineno, entry_col, mapping_head
            )
            items.append(mapping)
        else:
            items.append(_parse_scalar(rest, line.lineno))
            idx += 1
    return items, idx


def _parse_mapping_from_inline_head(
    lines: list[_Line],
    idx: int,
    head_lineno: int,
    key_indent: int,
    head: tuple[str, str | None],
) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    key, val_text = head
    idx += 1
    if val_text is not None:
        result[key] = _parse_scalar(val_text, head_lineno)
    else:
        val, idx = _parse_child_value(lines, idx, key_indent)
        result[key] = val

    while idx < len(lines):
        line = lines[idx]
        if line.indent < key_indent:
            break
        if line.indent > key_indent:
            raise YamlParseError(
                f"line {line.lineno}: unexpected indent {line.indent} in mapping at {key_indent}"
            )
        if _is_seq_marker(line.text):
            break
        pair = _split_mapping_entry(line.text, line.lineno)
        if pair is None:
            raise YamlParseError(f"line {line.lineno}: expected mapping entry, got {line.text!r}")
        k, v_text = pair
        if k in result:
            raise YamlParseError(f"line {line.lineno}: duplicate mapping key {k!r}")
        idx += 1
        if v_text is not None:
            result[k] = _parse_scalar(v_text, line.lineno)
        else:
            result[k], idx = _parse_child_value(lines, idx, key_indent)
    return result, idx


def _parse_mapping(lines: list[_Line], idx: int, map_indent: int) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    while idx < len(lines):
        line = lines[idx]
        if line.indent < map_indent:
            break
        if line.indent > map_indent:
            raise YamlParseError(
                f"line {line.lineno}: unexpected indent {line.indent} in mapping at {map_indent}"
            )
        if _is_seq_marker(line.text):
            break
        pair = _split_mapping_entry(line.text, line.lineno)
        if pair is None:
            raise YamlParseError(f"line {line.lineno}: expected mapping entry, got {line.text!r}")
        key, val_text = pair
        if key in result:
            raise YamlParseError(f"line {line.lineno}: duplicate mapping key {key!r}")
        idx += 1
        if val_text is not None:
            result[key] = _parse_scalar(val_text, line.lineno)
        else:
            result[key], idx = _parse_child_value(lines, idx, map_indent)
    return result, idx


def _parse_child_value(lines: list[_Line], idx: int, parent_indent: int) -> tuple[Any, int]:
    if idx >= len(lines):
        return None, idx
    nxt = lines[idx]
    if _is_seq_marker(nxt.text) and nxt.indent >= parent_indent:
        return _parse_sequence(lines, idx, nxt.indent)
    if nxt.indent > parent_indent:
        return _parse_block(lines, idx, nxt.indent)
    return None, idx


def parse_tetragon_yaml(text: str) -> dict[str, Any]:
    """Parse a Tetragon TracingPolicy YAML or JSON document using stdlib only."""
    stripped = text.strip()
    if not stripped:
        raise YamlParseError("empty policy document")
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            doc = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise YamlParseError(f"invalid JSON policy: {exc}") from exc
        if not isinstance(doc, dict):
            raise YamlParseError("policy root must be a mapping/object")
        return doc

    raw_lines = text.splitlines()
    parsed_lines: list[_Line] = []
    for lineno, raw in enumerate(raw_lines, start=1):
        if raw.strip() in ("---", "..."):
            continue
        item = _strip_comment_and_validate_line(raw, lineno)
        if item is not None:
            parsed_lines.append(item)

    if not parsed_lines:
        raise YamlParseError("policy document contains no YAML content")

    doc, next_idx = _parse_block(parsed_lines, 0, parsed_lines[0].indent)
    if next_idx != len(parsed_lines):
        trailing = parsed_lines[next_idx]
        raise YamlParseError(f"line {trailing.lineno}: unexpected trailing content")
    if not isinstance(doc, dict):
        raise YamlParseError("policy root must be a YAML mapping")
    return doc


@dataclass
class PolicyAuditResult:
    ok: bool
    target: str
    kind: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _walk_find_actions(node: Any, path: str, hits: list[tuple[str, str]]) -> None:
    if isinstance(node, dict):
        for key, val in node.items():
            k_low = str(key).lower()
            child_path = f"{path}.{key}"
            if k_low == "actions" and isinstance(val, list):
                for idx, entry in enumerate(val):
                    if isinstance(entry, dict):
                        act = str(entry.get("action", "")).strip()
                        hits.append((f"{child_path}[{idx}].action", act or "<missing>"))
                    elif isinstance(entry, str):
                        hits.append((f"{child_path}[{idx}]", entry.strip()))
                    else:
                        hits.append((f"{child_path}[{idx}]", repr(entry)))
            elif k_low == "action" and isinstance(val, str):
                hits.append((child_path, val.strip()))
            _walk_find_actions(val, child_path, hits)
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            _walk_find_actions(item, f"{path}[{idx}]", hits)


def audit_tetragon_text(
    text: str,
    *,
    source_name: str = "<inline>",
    observe_only: bool = True,
) -> PolicyAuditResult:
    """Audit a Tetragon TracingPolicy YAML/JSON text fail-closed."""
    errors: list[str] = []
    warnings: list[str] = []
    try:
        doc = parse_tetragon_yaml(text)
    except YamlParseError as exc:
        return PolicyAuditResult(
            ok=False,
            target=source_name,
            kind="tetragon_tracing_policy",
            errors=[f"yaml_parse_error: {exc}"],
        )

    api_version = doc.get("apiVersion")
    kind = doc.get("kind")
    if api_version != TETRAGON_API_VERSION:
        errors.append(
            f"invalid apiVersion {api_version!r}; expected {TETRAGON_API_VERSION!r}"
        )
    if kind != TETRAGON_KIND:
        errors.append(f"invalid kind {kind!r}; expected {TETRAGON_KIND!r}")

    metadata = doc.get("metadata")
    policy_name = ""
    if not isinstance(metadata, dict) or not isinstance(metadata.get("name"), str) or not metadata["name"].strip():
        errors.append("metadata.name must be a non-empty string")
    else:
        policy_name = metadata["name"].strip()

    spec = doc.get("spec")
    kprobe_calls: list[str] = []
    watched_paths: list[str] = []
    selector_count = 0

    if not isinstance(spec, dict):
        errors.append("spec must be a mapping")
    else:
        kprobes = spec.get("kprobes")
        if not isinstance(kprobes, list) or len(kprobes) == 0:
            errors.append("spec.kprobes must be a non-empty list")
        else:
            for k_idx, kp in enumerate(kprobes):
                if not isinstance(kp, dict):
                    errors.append(f"spec.kprobes[{k_idx}] must be a mapping")
                    continue
                call = kp.get("call")
                if not isinstance(call, str) or not call.strip():
                    errors.append(f"spec.kprobes[{k_idx}].call must be a non-empty string")
                else:
                    kprobe_calls.append(call.strip())

                selectors = kp.get("selectors")
                if not isinstance(selectors, list) or len(selectors) == 0:
                    errors.append(
                        f"spec.kprobes[{k_idx}].selectors must be a non-empty list"
                    )
                    continue
                selector_count += len(selectors)
                for s_idx, sel in enumerate(selectors):
                    if not isinstance(sel, dict):
                        errors.append(
                            f"spec.kprobes[{k_idx}].selectors[{s_idx}] must be a mapping"
                        )
                        continue
                    match_args = sel.get("matchArgs")
                    if match_args is not None:
                        if not isinstance(match_args, list) or len(match_args) == 0:
                            errors.append(
                                f"spec.kprobes[{k_idx}].selectors[{s_idx}].matchArgs must be a non-empty list"
                            )
                        else:
                            for m_idx, ma in enumerate(match_args):
                                if not isinstance(ma, dict):
                                    errors.append(
                                        f"spec.kprobes[{k_idx}].selectors[{s_idx}].matchArgs[{m_idx}] must be a mapping"
                                    )
                                    continue
                                vals = ma.get("values")
                                if not isinstance(vals, list) or len(vals) == 0:
                                    errors.append(
                                        f"spec.kprobes[{k_idx}].selectors[{s_idx}].matchArgs[{m_idx}].values must be a non-empty list"
                                    )
                                else:
                                    for v in vals:
                                        if isinstance(v, str):
                                            watched_paths.append(v)

    action_hits: list[tuple[str, str]] = []
    _walk_find_actions(doc, "root", action_hits)
    if observe_only and action_hits:
        for loc, act in action_hits:
            act_low = act.lower()
            if act_low in FORBIDDEN_TIER0_ACTIONS or act_low not in ALLOWED_OBSERVE_ACTIONS:
                errors.append(
                    f"observe_only violation at {loc}: forbidden action {act!r}"
                )

    return PolicyAuditResult(
        ok=len(errors) == 0,
        target=source_name,
        kind="tetragon_tracing_policy",
        errors=errors,
        warnings=warnings,
        details={
            "apiVersion": api_version,
            "kind": kind,
            "policy_name": policy_name,
            "observe_only": observe_only,
            "kprobe_calls": kprobe_calls,
            "selector_count": selector_count,
            "watched_paths": watched_paths,
            "actions_found": [{"location": loc, "action": act} for loc, act in action_hits],
        },
    )


def audit_tetragon_file(path: Path | str, *, observe_only: bool = True) -> PolicyAuditResult:
    p = Path(path)
    if not p.is_file():
        return PolicyAuditResult(
            ok=False,
            target=str(p),
            kind="tetragon_tracing_policy",
            errors=[f"file not found: {p}"],
        )
    return audit_tetragon_text(
        p.read_text(encoding="utf-8"),
        source_name=str(p),
        observe_only=observe_only,
    )


def _strip_shell_comments(text: str) -> str:
    kept: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        kept.append(line)
    return "\n".join(kept)


def _check_exec_envelope_guard(
    text: str,
    *,
    require_rw_check: bool,
    errors: list[str],
    checks: dict[str, bool],
) -> None:
    """Verify `--exec` JSON envelope fail-closed NUL/type checks and coprocess wait."""
    has_exec_flag = "--exec" in text
    has_prog_str = '(.program | type) != "string"' in text and '.program == ""' in text
    has_nul_check = 'index("\\u0000")' in text or "index('\\u0000')" in text
    has_args_array = '(.args | type) != "array"' in text and 'type != "string"' in text
    has_net_bool = '(.net | type) != "boolean"' in text
    has_ws_str = '(.workspace | type) != "string"' in text
    has_rw_bool = (not require_rw_check) or ('(.rw | type) != "boolean"' in text)
    has_wait_exit64 = "wait" in text and "exit 64" in text

    checks["exec_flag"] = has_exec_flag
    checks["exec_program_type_and_nonempty"] = has_prog_str
    checks["exec_nul_byte_rejection"] = has_nul_check
    checks["exec_args_string_array"] = has_args_array
    checks["exec_net_boolean"] = has_net_bool
    checks["exec_workspace_string"] = has_ws_str
    checks["exec_rw_boolean"] = has_rw_bool
    checks["exec_wait_fail_closed_exit64"] = has_wait_exit64

    if not has_exec_flag:
        errors.append("missing --exec JSON envelope handler")
    if not has_prog_str:
        errors.append("missing fail-closed string/non-empty check for envelope.program")
    if not has_nul_check:
        errors.append("missing fail-closed NUL byte (\\u0000) rejection in --exec jq guard")
    if not has_args_array:
        errors.append("missing fail-closed array/string type check for envelope.args")
    if not has_net_bool:
        errors.append("missing fail-closed boolean type check for envelope.net")
    if not has_ws_str:
        errors.append("missing fail-closed string type check for envelope.workspace")
    if not has_rw_bool:
        errors.append("missing fail-closed boolean type check for envelope.rw")
    if not has_wait_exit64:
        errors.append("missing fail-closed coprocess wait + exit 64 guard in --exec")


def audit_mandala_sandbox_text(text: str, *, source_name: str = "mandala-sandbox") -> PolicyAuditResult:
    """Audit `scripts/mandala-sandbox` containment & envelope invariants."""
    errors: list[str] = []
    checks: dict[str, bool] = {}
    code_only = _strip_shell_comments(text)

    checks["unshare_all"] = "--unshare-all" in code_only
    checks["die_with_parent"] = "--die-with-parent" in code_only
    checks["bwrap_exec_separator"] = bool(
        re.search(r"exec\s+bwrap\s+.*--\s+\"\$@\"", code_only)
    )
    checks["net_default_off"] = "with_net=0" in code_only

    if not checks["unshare_all"]:
        errors.append("mandala-sandbox missing --unshare-all")
    if not checks["die_with_parent"]:
        errors.append("mandala-sandbox missing --die-with-parent")
    if not checks["bwrap_exec_separator"]:
        errors.append("mandala-sandbox missing `exec bwrap ... -- \"$@\"` argv boundary")
    if not checks["net_default_off"]:
        errors.append("mandala-sandbox missing `with_net=0` default network isolation")

    _check_exec_envelope_guard(code_only, require_rw_check=True, errors=errors, checks=checks)

    return PolicyAuditResult(
        ok=len(errors) == 0,
        target=source_name,
        kind="mandala_sandbox",
        errors=errors,
        details={"checks": checks},
    )


def audit_landrun_sandbox_text(text: str, *, source_name: str = "landrun-sandbox") -> PolicyAuditResult:
    """Audit `scripts/landrun-sandbox` stacking, envelope, and pure-Landlock invariants."""
    errors: list[str] = []
    checks: dict[str, bool] = {}
    code_only = _strip_shell_comments(text)

    checks["no_bwrap_invocation"] = not bool(re.search(r"\bbwrap\b", code_only))
    checks["landrun_stacking_path_filter"] = (
        "path_accessible" in code_only and "add_existing" in code_only
    )
    checks["add_exec_flag"] = "--add-exec" in code_only
    checks["exec_landrun_separator"] = bool(
        re.search(r'exec\s+"\$landrun_bin"\s+.*--\s+"\$@"', code_only)
    )
    checks["net_default_off"] = "with_net=0" in code_only
    checks["sandboxed_env"] = "WM_SANDBOXED=1" in code_only

    if not checks["no_bwrap_invocation"]:
        errors.append(
            "landrun-sandbox stacking violation: must not invoke bwrap inside Landlock domain"
        )
    if not checks["landrun_stacking_path_filter"]:
        errors.append(
            "landrun-sandbox missing `path_accessible` / `add_existing` intersection stacking filter"
        )
    if not checks["add_exec_flag"]:
        errors.append("landrun-sandbox missing --add-exec")
    if not checks["exec_landrun_separator"]:
        errors.append('landrun-sandbox missing `exec "$landrun_bin" ... -- "$@"` argv boundary')
    if not checks["net_default_off"]:
        errors.append("landrun-sandbox missing `with_net=0` default network isolation")

    _check_exec_envelope_guard(code_only, require_rw_check=False, errors=errors, checks=checks)

    return PolicyAuditResult(
        ok=len(errors) == 0,
        target=source_name,
        kind="landrun_sandbox",
        errors=errors,
        details={"checks": checks},
    )


def audit_landlock_isolation_nix_text(
    text: str, *, source_name: str = "modules/landlock-isolation.nix"
) -> PolicyAuditResult:
    """Audit `modules/landlock-isolation.nix` bwrap flags, --exec guard, and landrun stacking."""
    errors: list[str] = []
    checks: dict[str, bool] = {}

    checks["unshare_all"] = "--unshare-all" in text
    checks["die_with_parent"] = "--die-with-parent" in text
    checks["bwrap_exec_separator"] = bool(re.search(r"exec\s+bwrap\s+.*--\s+\"\$@\"", text))
    checks["landrun_package_present"] = "landrunSandbox" in text and "landrun-sandbox" in text
    checks["daemon_uses_landrun_stacking"] = bool(
        re.search(
            r"systemd\.services\.whitemagic-daemon\.environment\.WM_SANDBOX_RUNNER\s*=\s*landrunRunnerPath\s*;",
            text,
        )
    )
    checks["readonly_uses_bwrap_runner"] = bool(
        re.search(
            r"systemd\.services\.wm-mcp-readonly\.environment\.WM_SANDBOX_RUNNER\s*=\s*runnerPath\s*;",
            text,
        )
    )
    checks["selftest_unit_present"] = "mandala-sandbox-selftest" in text

    if not checks["unshare_all"]:
        errors.append("landlock-isolation.nix missing --unshare-all in mandalaSandbox")
    if not checks["die_with_parent"]:
        errors.append("landlock-isolation.nix missing --die-with-parent in mandalaSandbox")
    if not checks["bwrap_exec_separator"]:
        errors.append('landlock-isolation.nix missing `exec bwrap ... -- "$@"`')
    if not checks["landrun_package_present"]:
        errors.append("landlock-isolation.nix missing landrunSandbox definition")
    if not checks["daemon_uses_landrun_stacking"]:
        errors.append(
            "landlock-isolation.nix missing stacking rule: whitemagic-daemon WM_SANDBOX_RUNNER = landrunRunnerPath"
        )
    if not checks["readonly_uses_bwrap_runner"]:
        errors.append(
            "landlock-isolation.nix missing wm-mcp-readonly WM_SANDBOX_RUNNER = runnerPath"
        )

    _check_exec_envelope_guard(text, require_rw_check=True, errors=errors, checks=checks)

    return PolicyAuditResult(
        ok=len(errors) == 0,
        target=source_name,
        kind="landlock_isolation_nix",
        errors=errors,
        details={"checks": checks},
    )


def _default_landlock_abi_probe() -> tuple[int | None, int | None]:
    """Query Linux `landlock_create_ruleset(NULL, 0, LANDLOCK_CREATE_RULESET_VERSION)`."""
    if sys.platform != "linux":
        return None, errno.ENOSYS
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        syscall_fn = libc.syscall
        syscall_fn.restype = ctypes.c_long
        abi = syscall_fn(
            ctypes.c_long(SYS_LANDLOCK_CREATE_RULESET),
            ctypes.c_void_p(0),
            ctypes.c_size_t(0),
            ctypes.c_uint32(LANDLOCK_CREATE_RULESET_VERSION),
        )
        if abi >= 0:
            return int(abi), None
        err = ctypes.get_errno() or errno.EOPNOTSUPP
        return None, int(err)
    except Exception:
        return None, errno.ENOSYS


def probe_host_confinement_capabilities(
    *,
    lsm_path: str | Path = "/sys/kernel/security/lsm",
    abi_probe_fn: Callable[[], tuple[int | None, int | None]] | None = None,
) -> dict[str, Any]:
    """Probe host Linux LSM sysfs and Landlock ABI with strict claim boundaries."""
    probe_errors: list[str] = []
    lsm_file = Path(lsm_path)
    lsm_sysfs_present = lsm_file.is_file()
    lsm_active: list[str] = []

    if lsm_sysfs_present:
        try:
            raw_lsm = lsm_file.read_text(encoding="utf-8").strip()
            lsm_active = [item.strip() for item in raw_lsm.split(",") if item.strip()]
        except OSError as exc:
            probe_errors.append(f"lsm_read_error: {exc}")
    else:
        probe_errors.append(f"lsm_sysfs_missing: {lsm_file}")

    probe_fn = abi_probe_fn or _default_landlock_abi_probe
    abi_version, abi_errno = probe_fn()
    if abi_errno is not None:
        probe_errors.append(
            f"landlock_abi_unavailable: errno={abi_errno} ({os.strerror(abi_errno)})"
        )

    landlock_lsm_enabled = "landlock" in lsm_active
    landlock_supported = bool(landlock_lsm_enabled and abi_version is not None and abi_version >= 1)

    if landlock_supported:
        confinement_class = "shared_kernel_process_confinement"
    elif lsm_active:
        confinement_class = "shared_kernel_partial_lsm_only"
    else:
        confinement_class = "unavailable"

    return {
        "schema": "mandala.confinement.host_probe.v1",
        "kernel_release": platform.release(),
        "lsm_sysfs_path": str(lsm_file),
        "lsm_sysfs_present": lsm_sysfs_present,
        "lsm_active": lsm_active,
        "landlock_lsm_enabled": landlock_lsm_enabled,
        "yama_lsm_enabled": "yama" in lsm_active,
        "bpf_lsm_enabled": "bpf" in lsm_active,
        "apparmor_lsm_enabled": "apparmor" in lsm_active,
        "landlock_abi_version": abi_version,
        "landlock_supported": landlock_supported,
        "confinement_class": confinement_class,
        "kernel_exploit_immunity": False,
        "hypervisor_isolation": False,
        "claim_boundary": CLAIM_BOUNDARY_DISCLOSURE,
        "probe_errors": probe_errors,
    }


def _audit_file_with(
    path: Path, fn: Callable[..., PolicyAuditResult], **kwargs: Any
) -> PolicyAuditResult:
    if not path.is_file():
        return PolicyAuditResult(
            ok=False,
            target=str(path),
            kind=fn.__name__,
            errors=[f"file not found: {path}"],
        )
    return fn(path.read_text(encoding="utf-8"), source_name=str(path), **kwargs)


def audit_repo(repo_root: Path | str, *, include_host_probe: bool = True) -> dict[str, Any]:
    """Run all static policy checks across a MANDALAOS_SOVEREIGN checkout."""
    root = Path(repo_root)
    results = {
        "observe_etc_shadow": audit_tetragon_file(
            root / "scripts" / "tetragon" / "observe-etc-shadow.yaml", observe_only=True
        ).to_dict(),
        "observe_tier0_kekkai": audit_tetragon_file(
            root / "scripts" / "tetragon" / "observe-tier0-kekkai.yaml", observe_only=True
        ).to_dict(),
        "landlock_isolation_nix": _audit_file_with(
            root / "modules" / "landlock-isolation.nix", audit_landlock_isolation_nix_text
        ).to_dict(),
        "mandala_sandbox": _audit_file_with(
            root / "scripts" / "mandala-sandbox", audit_mandala_sandbox_text
        ).to_dict(),
        "landrun_sandbox": _audit_file_with(
            root / "scripts" / "landrun-sandbox", audit_landrun_sandbox_text
        ).to_dict(),
    }
    errors = [
        f"{name}: {err}"
        for name, item in results.items()
        for err in item["errors"]
    ]
    report: dict[str, Any] = {
        "schema": "mandala.confinement.policy_audit.v1",
        "repo_root": str(root),
        "ok": len(errors) == 0,
        "checks": results,
        "errors": errors,
    }
    if include_host_probe:
        report["host_probe"] = probe_host_confinement_capabilities()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit Tetragon, Landlock/NixOS, and sandbox wrapper confinement policies."
    )
    parser.add_argument(
        "--repo",
        default=str(Path(__file__).resolve().parents[1]),
        help="Path to MANDALAOS_SOVEREIGN repository root",
    )
    parser.add_argument(
        "--tetragon",
        help="Audit a single Tetragon TracingPolicy YAML file instead of full repo",
    )
    parser.add_argument(
        "--allow-enforce",
        action="store_true",
        help="Allow non-observe actions when checking --tetragon",
    )
    parser.add_argument(
        "--probe-only",
        action="store_true",
        help="Only run the host Landlock/LSM probe",
    )
    args = parser.parse_args(argv)

    if args.probe_only:
        print(json.dumps(probe_host_confinement_capabilities(), indent=2))
        return 0

    if args.tetragon:
        res = audit_tetragon_file(args.tetragon, observe_only=not args.allow_enforce)
        print(json.dumps(res.to_dict(), indent=2))
        return 0 if res.ok else 1

    report = audit_repo(args.repo, include_host_probe=True)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
