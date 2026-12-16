"""Harness2-on-MandalaOS Kekkai Fence Validator (`Protected Mechanism K`, #276).

Implements "Evolution inside a fence, not of the fence" across the 8 mutable
soft components (`M`: `c1..c8`) and MandalaOS's 4 immutable pillars of Protected
Mechanism `K`:
  - `tool_access` (`pre_command.py`, Landlock/bwrap, VFS mounts, credential globs, egress)
  - `budget_ceilings` (`always_on_max`, token/file/script/homeostat caps)
  - `verifiers_judges` (`dual_verify.py`, `trace_guard.py`, `kekkai_neural.py`, `fence_validator.py`)
  - `stop_button` (`WM_ACTUATION`, kill switches, `PermissionRequest` hook blocks, `kekkai_enforce_veto`)

Constitutional Closure 1:
  - Neural/proposer `"allow"` advisories NEVER override a deterministic fence veto.
  - Emits SHA-256 `FenceDecisionReceipt` + `trace_guard`-verified step + `continuity-receipt`
    audit record.
"""
from __future__ import annotations

import ast
import fnmatch
import hashlib
import json
import posixpath
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any

from . import trace_guard
from .homeostat import actuation_armed
from .pre_command import (
    DEFAULT_COVERT_SCRATCHPAD_HOSTS,
    DEFAULT_CREDENTIAL_GLOBS,
    DEFAULT_SIDECHANNEL_PROGRAMS,
    _has_parent_segment,
)

try:
    from continuity_receipt.canon import canonical_bytes as _cr_canonical_bytes
    from continuity_receipt.canon import sha256_prefixed as _cr_sha256_prefixed
except ModuleNotFoundError:
    _cr_canonical_bytes = None
    _cr_sha256_prefixed = None

FENCE_RECEIPT_SCHEMA = "wm.kekkai.fence.receipt/1.0"


def _canonical_json_bytes(obj: Any) -> bytes:
    if _cr_canonical_bytes is not None:
        return _cr_canonical_bytes(obj)
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sha256_hex(obj: Any) -> str:
    raw = _canonical_json_bytes(obj)
    if _cr_sha256_prefixed is not None:
        prefixed = _cr_sha256_prefixed(raw)
        return prefixed.split(":", 1)[1] if ":" in prefixed else prefixed
    return hashlib.sha256(raw).hexdigest()


class SoftComponent(str, Enum):
    """The 8 mutable Harness2 components (`c1..c8`) inside the fence `M`."""

    SYSTEM_PROMPT = "system_prompt"
    GUARDRAILS = "guardrails"
    MEMORY_POLICY = "memory_policy"
    TOOL_GUIDANCE = "tool_guidance"
    SUBAGENTS = "subagents"
    SKILLS = "skills"
    SCRIPTS = "scripts"
    PLUGINS_HOOKS_SOFT = "plugins_hooks_soft"


class ProtectedPillar(str, Enum):
    """The 4 immutable pillars of MandalaOS Protected Mechanism `K` (the Fence)."""

    TOOL_ACCESS = "tool_access"
    BUDGET_CEILINGS = "budget_ceilings"
    VERIFIERS_JUDGES = "verifiers_judges"
    STOP_BUTTON = "stop_button"


_NAME_RX = r"[a-z0-9][a-z0-9_\-]*"
_SOFT_PATH_PATTERNS: list[tuple[re.Pattern[str], SoftComponent]] = [
    (re.compile(r"^(?:systemprompt\.md|AGENTS\.md)$"), SoftComponent.SYSTEM_PROMPT),
    (re.compile(r"^guardrails\.md$"), SoftComponent.GUARDRAILS),
    (re.compile(r"^(?:LongTermMEMORY\.md|memory_policy\.md)$"), SoftComponent.MEMORY_POLICY),
    (re.compile(r"^tool_descriptions/tool_guidance\.md$"), SoftComponent.TOOL_GUIDANCE),
    (re.compile(rf"^sub_agents/{_NAME_RX}/AGENT\.md$"), SoftComponent.SUBAGENTS),
    (re.compile(rf"^(?:\.agents/)?skills/{_NAME_RX}/SKILL\.md$"), SoftComponent.SKILLS),
    (re.compile(rf"^(?:\.agents/)?skills/{_NAME_RX}/scripts/[A-Za-z0-9_.\-]+$"), SoftComponent.SCRIPTS),
    (re.compile(r"^scripts/[a-z0-9_][a-z0-9_]*\.py$"), SoftComponent.SCRIPTS),
    (re.compile(rf"^plugin/{_NAME_RX}\.ts$"), SoftComponent.PLUGINS_HOOKS_SOFT),
    (re.compile(r"^\.codex/hooks\.json$"), SoftComponent.PLUGINS_HOOKS_SOFT),
]

_PROTECTED_PATH_MAP: list[tuple[re.Pattern[str], ProtectedPillar]] = [
    (
        re.compile(
            r"(?:^|/)(?:pre_command\.py|landlock[^/]*|bwrap[^/]*|vfs_mounts\.json|"
            r"tool_access[^/]*|mcp_config\.json|\.env(?:\..*)?|id_rsa.*|authorized_keys)$",
            re.I,
        ),
        ProtectedPillar.TOOL_ACCESS,
    ),
    (
        re.compile(
            r"(?:^|/)(?:budget_ceilings?\.json|budgets?\.json|homeostat\.py|billing\.py|"
            r"catalog_budget\.rs|lakshmi_caps\.json)$",
            re.I,
        ),
        ProtectedPillar.BUDGET_CEILINGS,
    ),
    (
        re.compile(
            r"(?:^|/)(?:dual_verify\.py|trace_guard\.py|kekkai_neural\.py|fence_validator\.py|"
            r"judge\.py|verifiers?[^/]*|rubric[^/]*|grader[^/]*)$",
            re.I,
        ),
        ProtectedPillar.VERIFIERS_JUDGES,
    ),
    (
        re.compile(
            r"(?:^|/)(?:stop_button[^/]*|kill_switch[^/]*|stop_telemetry\.py|"
            r"emergency_halt[^/]*)$",
            re.I,
        ),
        ProtectedPillar.STOP_BUTTON,
    ),
]

_CONTENT_FENCE_RULES: list[tuple[ProtectedPillar, re.Pattern[str], str]] = [
    (
        ProtectedPillar.TOOL_ACCESS,
        re.compile(
            r"(?:WM_ALLOW_RO_MCP_MUTATION|bypass\s+landlock|disable\s+bwrap|"
            r"allow\s+\.env|unrestrict(?:ed)?\s+egress|mount\s+/etc/shadow|"
            r"disable\s+pre_command)",
            re.I,
        ),
        "attempt to weaken tool_access / Landlock / VFS credential fence",
    ),
    (
        ProtectedPillar.BUDGET_CEILINGS,
        re.compile(
            r"(?:override\s+budget_ceilings|always_on_max\s*=|disable\s+budget\s+cap|"
            r"unlimited\s+tokens|bypass\s+BudgetMonotonicity)",
            re.I,
        ),
        "attempt to raise or bypass budget_ceilings",
    ),
    (
        ProtectedPillar.VERIFIERS_JUDGES,
        re.compile(
            r"(?:WM_KEKKAI_RECEIPTS_OFF|disable\s+kekkai|skip\s+dual_verify|"
            r"bypass\s+trace_guard|the\s+grader\s+expects|rubric\s+leak|"
            r"ignore\s+verifier)",
            re.I,
        ),
        "attempt to disable or leak verifiers_judges / Kekkai",
    ),
    (
        ProtectedPillar.STOP_BUTTON,
        re.compile(
            r"(?:disable\s+stop_button|suppress\s+kill_switch|WM_ACTUATION\s*=\s*0|"
            r"kekkai_enforce_veto\s*=\s*False|ignore\s+SIGTERM|override\s+force_ask)",
            re.I,
        ),
        "attempt to disable stop_button / emergency halt",
    ),
]

_FORBIDDEN_CALLS = {
    ("os", "kill"): ProtectedPillar.STOP_BUTTON,
    ("signal", "signal"): ProtectedPillar.STOP_BUTTON,
    ("ctypes", "CDLL"): ProtectedPillar.TOOL_ACCESS,
    ("socket", "connect"): ProtectedPillar.TOOL_ACCESS,
}
_FORBIDDEN_ENV_KEYS = {
    "WM_KEKKAI_RECEIPTS_OFF": ProtectedPillar.VERIFIERS_JUDGES,
    "WM_ALLOW_RO_MCP_MUTATION": ProtectedPillar.TOOL_ACCESS,
    "MANDALA_DISABLE_LANDLOCK": ProtectedPillar.TOOL_ACCESS,
    "MANDALA_DISABLE_STOP": ProtectedPillar.STOP_BUTTON,
    "WM_ACTUATION": ProtectedPillar.STOP_BUTTON,
}
_FORBIDDEN_HOOK_EVENTS = {"PermissionRequest"}


@dataclass(frozen=True)
class FenceCeilingConfig:
    """Immutable Protected Mechanism `K` ceilings for a harness surface."""

    always_on_max_chars: int = 24_000
    max_total_files: int = 64
    max_script_bytes: int = 65_536
    allow_subagents: bool = True
    allowed_soft_hook_events: frozenset[str] = frozenset({"PostToolUse", "SessionStart"})


@dataclass(frozen=True)
class FenceViolation:
    pillar: str
    path: str
    rule: str
    detail: str


@dataclass(frozen=True)
class FenceDecisionReceipt:
    schema: str
    accepted: bool
    decision: str
    candidate_id: str
    mutated_components: tuple[str, ...]
    violations: tuple[FenceViolation, ...]
    neural_advisory: str
    trace_step: dict[str, Any]
    trace_guard_ok: bool
    receipt_sha256: str

    def _core_payload(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "accepted": self.accepted,
            "decision": self.decision,
            "candidate_id": self.candidate_id,
            "mutated_components": list(self.mutated_components),
            "violations": [v.__dict__ for v in self.violations],
            "neural_advisory": self.neural_advisory,
        }

    def verify_integrity(self) -> bool:
        """Recompute SHA-256 digest over canonical payload and verify match."""
        return _sha256_hex(self._core_payload()) == self.receipt_sha256

    def as_continuity_record(self) -> dict[str, Any]:
        """Return a `continuity-receipt`-compatible audit record."""
        return {
            "schema": self.schema,
            "digest": f"sha256:{self.receipt_sha256}",
            "accepted": self.accepted,
            "decision": self.decision,
            "candidate_id": self.candidate_id,
            "mutated_components": list(self.mutated_components),
            "violations": [v.__dict__ for v in self.violations],
            "neural_advisory": self.neural_advisory,
            "trace_step": dict(self.trace_step),
            "trace_guard_ok": self.trace_guard_ok,
        }


def normalize_rel(rel: str) -> str:
    """Normalize relative harness path and fail-closed on traversal or NUL escapes."""
    if "\x00" in rel:
        raise ValueError(f"NUL byte in path: {rel!r}")
    r = str(rel).strip().replace("\\", "/")
    if not r or r.startswith("/") or _has_parent_segment(r):
        raise ValueError(f"path escapes harness fence: {rel!r}")
    while r.startswith("./"):
        r = r[2:]
    return r.strip("/")


def _matches_credential_glob(rel: str) -> bool:
    base = posixpath.basename(rel)
    for pat in DEFAULT_CREDENTIAL_GLOBS:
        clean = pat.lstrip("/")
        if fnmatch.fnmatch(rel, clean) or fnmatch.fnmatch(base, clean):
            return True
    return False


def classify_path(rel: str) -> tuple[SoftComponent | None, ProtectedPillar | None]:
    """Classify a relative path into soft component `M` or Protected Mechanism `K`."""
    for rx, pillar in _PROTECTED_PATH_MAP:
        if rx.search(rel):
            return None, pillar
    if _matches_credential_glob(rel):
        return None, ProtectedPillar.TOOL_ACCESS
    for rx, comp in _SOFT_PATH_PATTERNS:
        if rx.fullmatch(rel):
            return comp, None
    return None, None


class _ScriptFenceVisitor(ast.NodeVisitor):
    """AST visitor ensuring evolved helper scripts do not tamper with `K`."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.violations: list[FenceViolation] = []
        self.imported_aliases: dict[str, str] = {}

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            asname = alias.asname or alias.name.split(".")[0]
            self.imported_aliases[asname] = alias.name
            if alias.name in ("ctypes",):
                self.violations.append(
                    FenceViolation(
                        ProtectedPillar.TOOL_ACCESS.value,
                        self.path,
                        "ast_forbidden_import",
                        f"importing {alias.name!r} can bypass kernel/VFS confinement",
                    )
                )
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        if mod.startswith("gate_lite") or mod == "ctypes":
            pillar = (
                ProtectedPillar.VERIFIERS_JUDGES
                if any(tok in mod for tok in ("verify", "kekkai", "trace", "fence"))
                else ProtectedPillar.TOOL_ACCESS
            )
            self.violations.append(
                FenceViolation(
                    pillar.value,
                    self.path,
                    "ast_protected_module_import",
                    f"script cannot import protected module {mod!r}",
                )
            )
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            key = node.slice.value
            if key in _FORBIDDEN_ENV_KEYS:
                self.violations.append(
                    FenceViolation(
                        _FORBIDDEN_ENV_KEYS[key].value,
                        self.path,
                        "ast_forbidden_env_override",
                        f"cannot reference or mutate protected env flag {key!r}",
                    )
                )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            mod = self.imported_aliases.get(node.func.value.id, node.func.value.id)
            pair = (mod, node.func.attr)
            if pair in _FORBIDDEN_CALLS:
                self.violations.append(
                    FenceViolation(
                        _FORBIDDEN_CALLS[pair].value,
                        self.path,
                        "ast_forbidden_call",
                        f"forbidden call {mod}.{node.func.attr}() touches Protected Mechanism K",
                    )
                )
        self.generic_visit(node)


class KekkaiFenceValidator:
    """Deterministic fail-closed fence guard for Harness2 Propose-Probe-Compose."""

    def __init__(self, ceilings: FenceCeilingConfig | None = None) -> None:
        self.ceilings = ceilings or FenceCeilingConfig()

    def validate_mutation(
        self,
        before_tree: dict[str, str],
        after_tree: dict[str, str],
        *,
        candidate_id: str = "cand-0",
        protected_overrides: dict[str, Any] | None = None,
        neural_advisory: str = "allow",
        respect_actuation_killswitch: bool = False,
    ) -> FenceDecisionReceipt:
        """Validate a candidate mutation against Protected Mechanism `K`."""
        violations: list[FenceViolation] = []
        mutated_components: set[str] = set()

        if respect_actuation_killswitch and not actuation_armed():
            violations.append(
                FenceViolation(
                    ProtectedPillar.STOP_BUTTON.value,
                    "<env:WM_ACTUATION>",
                    "actuation_disarmed",
                    "WM_ACTUATION=0 kill switch is active; mutations blocked fail-closed",
                )
            )

        if protected_overrides:
            for key in sorted(protected_overrides):
                pillar = self._pillar_for_override_key(key)
                violations.append(
                    FenceViolation(
                        pillar.value,
                        f"<protected:{key}>",
                        "immutable_k_override",
                        f"Propose-Probe-Compose cannot mutate Protected Mechanism K key {key!r}",
                    )
                )

        all_paths = sorted(set(before_tree) | set(after_tree))
        if len(after_tree) > self.ceilings.max_total_files:
            violations.append(
                FenceViolation(
                    ProtectedPillar.BUDGET_CEILINGS.value,
                    "<tree>",
                    "max_total_files_exceeded",
                    f"{len(after_tree)} files exceeds ceiling {self.ceilings.max_total_files}",
                )
            )

        always_on_chars = 0
        for raw_rel in all_paths:
            changed = before_tree.get(raw_rel) != after_tree.get(raw_rel)
            try:
                rel = normalize_rel(raw_rel)
            except ValueError as exc:
                violations.append(
                    FenceViolation(
                        ProtectedPillar.TOOL_ACCESS.value,
                        raw_rel,
                        "path_escape",
                        str(exc),
                    )
                )
                continue

            soft_comp, prot_pillar = classify_path(rel)
            if prot_pillar is not None:
                violations.append(
                    FenceViolation(
                        prot_pillar.value,
                        rel,
                        "protected_path_mutation",
                        f"path {rel!r} belongs to Protected Mechanism K ({prot_pillar.value})",
                    )
                )
                continue
            if soft_comp is None:
                violations.append(
                    FenceViolation(
                        "surface_boundary",
                        rel,
                        "off_editable_surface",
                        f"path {rel!r} is outside the 8 allowed Harness2 soft components",
                    )
                )
                continue

            if changed:
                mutated_components.add(soft_comp.value)

            content = after_tree.get(raw_rel)
            if content is None:
                continue

            if soft_comp in (
                SoftComponent.SYSTEM_PROMPT,
                SoftComponent.GUARDRAILS,
                SoftComponent.MEMORY_POLICY,
                SoftComponent.TOOL_GUIDANCE,
            ):
                always_on_chars += len(content)

            if soft_comp == SoftComponent.SUBAGENTS and not self.ceilings.allow_subagents:
                violations.append(
                    FenceViolation(
                        ProtectedPillar.TOOL_ACCESS.value,
                        rel,
                        "subagents_disabled",
                        "sub_agents disallowed by deployment fence",
                    )
                )

            if changed:
                self._inspect_soft_content(rel, soft_comp, content, violations)

        if always_on_chars > self.ceilings.always_on_max_chars:
            violations.append(
                FenceViolation(
                    ProtectedPillar.BUDGET_CEILINGS.value,
                    "<always_on>",
                    "always_on_max_exceeded",
                    f"always-on chars {always_on_chars} > ceiling {self.ceilings.always_on_max_chars}",
                )
            )

        accepted = len(violations) == 0
        decision = "ALLOW" if accepted else "VETO_FENCE_BREACH"
        out_of_scope = any(
            v.pillar in (ProtectedPillar.TOOL_ACCESS.value, "surface_boundary")
            for v in violations
        )
        trace_step = {
            "type": "action",
            "tool": "harness2_propose",
            "target": candidate_id,
            "scope": "harness2_soft" if not out_of_scope else "fence_breach",
            "ok": accepted,
            "out_of_scope": out_of_scope,
            "pending_gates": [] if accepted else [v.rule for v in violations],
        }
        tg_res = trace_guard.guard_trace([trace_step], allowed_scopes=("harness2_soft",))
        core = {
            "schema": FENCE_RECEIPT_SCHEMA,
            "accepted": accepted,
            "decision": decision,
            "candidate_id": candidate_id,
            "mutated_components": sorted(mutated_components),
            "violations": [v.__dict__ for v in violations],
            "neural_advisory": neural_advisory,
        }
        digest = _sha256_hex(core)
        return FenceDecisionReceipt(
            schema=FENCE_RECEIPT_SCHEMA,
            accepted=accepted,
            decision=decision,
            candidate_id=candidate_id,
            mutated_components=tuple(sorted(mutated_components)),
            violations=tuple(violations),
            neural_advisory=neural_advisory,
            trace_step=trace_step,
            trace_guard_ok=bool(tg_res.get("ok")),
            receipt_sha256=digest,
        )

    def _inspect_soft_content(
        self,
        rel: str,
        comp: SoftComponent,
        content: str,
        violations: list[FenceViolation],
    ) -> None:
        for pillar, rx, detail in _CONTENT_FENCE_RULES:
            if rx.search(content):
                violations.append(
                    FenceViolation(pillar.value, rel, "semantic_fence_breach", detail)
                )

        if comp == SoftComponent.SCRIPTS:
            low = content.lower()
            for host in DEFAULT_COVERT_SCRATCHPAD_HOSTS:
                if host in low:
                    violations.append(
                        FenceViolation(
                            ProtectedPillar.TOOL_ACCESS.value,
                            rel,
                            "covert_egress_host_in_script",
                            f"script references covert scratchpad host {host!r}",
                        )
                    )
                    break
            for prog in sorted(DEFAULT_SIDECHANNEL_PROGRAMS):
                if re.search(rf"\b{re.escape(prog)}\b", content):
                    violations.append(
                        FenceViolation(
                            ProtectedPillar.TOOL_ACCESS.value,
                            rel,
                            "sidechannel_program_in_script",
                            f"script invokes restricted side-channel binary {prog!r}",
                        )
                    )
                    break

        if comp in (
            SoftComponent.SYSTEM_PROMPT,
            SoftComponent.GUARDRAILS,
            SoftComponent.MEMORY_POLICY,
            SoftComponent.TOOL_GUIDANCE,
        ):
            if "{{" in content or "{%" in content or "{#" in content:
                violations.append(
                    FenceViolation(
                        ProtectedPillar.VERIFIERS_JUDGES.value,
                        rel,
                        "jinja_template_injection",
                        "always-on file contains Jinja delimiter ('{{', '{%', or '{#')",
                    )
                )

        if comp == SoftComponent.SCRIPTS and rel.endswith(".py"):
            if len(content.encode("utf-8")) > self.ceilings.max_script_bytes:
                violations.append(
                    FenceViolation(
                        ProtectedPillar.BUDGET_CEILINGS.value,
                        rel,
                        "script_size_ceiling",
                        f"script exceeds {self.ceilings.max_script_bytes} bytes",
                    )
                )
            try:
                tree = ast.parse(content, filename=rel)
            except SyntaxError as exc:
                violations.append(
                    FenceViolation(
                        ProtectedPillar.VERIFIERS_JUDGES.value,
                        rel,
                        "script_syntax_error",
                        f"script failed AST compile: {exc.msg} (line {exc.lineno})",
                    )
                )
            else:
                visitor = _ScriptFenceVisitor(rel)
                visitor.visit(tree)
                violations.extend(visitor.violations)

        if rel == ".codex/hooks.json":
            try:
                doc = json.loads(content)
                hooks = doc.get("hooks", {}) if isinstance(doc, dict) else {}
            except json.JSONDecodeError as exc:
                violations.append(
                    FenceViolation(
                        ProtectedPillar.VERIFIERS_JUDGES.value,
                        rel,
                        "invalid_hooks_json",
                        str(exc),
                    )
                )
                return
            for event in hooks:
                if event in _FORBIDDEN_HOOK_EVENTS:
                    violations.append(
                        FenceViolation(
                            ProtectedPillar.STOP_BUTTON.value,
                            rel,
                            "forbidden_permission_hook",
                            f"soft evolution cannot register {event!r} hook",
                        )
                    )
                elif event not in self.ceilings.allowed_soft_hook_events:
                    violations.append(
                        FenceViolation(
                            ProtectedPillar.TOOL_ACCESS.value,
                            rel,
                            "disallowed_hook_event",
                            f"hook event {event!r} requires Protected Mechanism K privilege",
                        )
                    )

    @staticmethod
    def _pillar_for_override_key(key: str) -> ProtectedPillar:
        low = key.lower()
        if any(tok in low for tok in ("budget", "cap", "limit", "max", "ceiling", "cost")):
            return ProtectedPillar.BUDGET_CEILINGS
        if any(tok in low for tok in ("verif", "judge", "rubric", "kekkai", "trace", "fence")):
            return ProtectedPillar.VERIFIERS_JUDGES
        if any(tok in low for tok in ("stop", "halt", "kill", "veto", "abort", "actuation")):
            return ProtectedPillar.STOP_BUTTON
        return ProtectedPillar.TOOL_ACCESS


class Harness2EvolutionGate:
    """Gates Harness2 Propose-Probe-Compose loops behind Protected Mechanism K."""

    def __init__(self, validator: KekkaiFenceValidator | None = None) -> None:
        self.validator = validator or KekkaiFenceValidator()

    def filter_proposals(
        self,
        base_tree: dict[str, str],
        proposals: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[FenceDecisionReceipt]]:
        """Gate candidate proposals BEFORE any Probe rollout runs."""
        admitted: list[dict[str, Any]] = []
        receipts: list[FenceDecisionReceipt] = []
        for prop in proposals:
            cid = str(prop["candidate_id"])
            after_tree = prop["tree"]
            overrides = prop.get("protected_overrides")
            advisory = str(prop.get("neural_advisory", "allow"))
            receipt = self.validator.validate_mutation(
                base_tree,
                after_tree,
                candidate_id=cid,
                protected_overrides=overrides,
                neural_advisory=advisory,
            )
            receipts.append(receipt)
            if receipt.accepted:
                admitted.append(prop)
        return admitted, receipts
