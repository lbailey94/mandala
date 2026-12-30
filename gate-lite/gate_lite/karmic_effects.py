"""Declared-vs-runtime effect verification prototype for Mandala gate-lite.

Pure-stdlib implementation inspired by the archived Koka `effect-sig` /
`karmic-result` design (`MANDALA_STRATEGY.md`), with zero Koka subprocess IPC.

Compares a signed `EffectSignature` declared before execution against
host-side `ObservedEffects` gathered outside the child trust boundary, mapping
mismatches to Dec 2026 breach classes (B1-B5), karma debt weights, and
circuit-breaker actions (`ALLOW` / `WARN` / `CB_OPEN`).
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import posixpath
from dataclasses import dataclass, field
from typing import Any, Literal

NetworkMode = Literal["none", "allowlist", "any"]
ConcurrencyMode = Literal["exclusive", "shared"]
ObserverTier = Literal[
    "none",
    "ptrace-strace",
    "seccomp-unotify",
    "fanotify-fid",
    "ebpf-tetragon",
]
VerdictKind = Literal["MATCH", "MISMATCH", "INSUFFICIENT_EVIDENCE"]
CircuitAction = Literal["ALLOW", "WARN", "CB_OPEN"]

VALID_NETWORK_MODES: frozenset[str] = frozenset({"none", "allowlist", "any"})
VALID_CONCURRENCY_MODES: frozenset[str] = frozenset({"exclusive", "shared"})
VALID_OBSERVERS: frozenset[str] = frozenset(
    {"none", "ptrace-strace", "seccomp-unotify", "fanotify-fid", "ebpf-tetragon"}
)
VALID_POLICY_PROFILES: frozenset[str] = frozenset(
    {"parser-pure", "cli-readonly", "build-sandbox"}
)

ENFORCER_TIER_RANK: dict[str, int] = {
    "none": 0,
    "unknown": 0,
    "landlock-only": 1,
    "bwrap-only": 1,
    "bwrap-landlock": 2,
    "microvm-fc": 3,
}

POLICY_MIN_ENFORCER_RANK: dict[str, int] = {
    "parser-pure": 2,
    "cli-readonly": 2,
    "build-sandbox": 1,
}

# Debt weights aligned with archived Koka spec + Dec 2026 breach classes.
DEBT_B1_UNDECLARED_WRITE = 3.0
DEBT_B1_UNDECLARED_READ = 3.0
DEBT_B2_DECEPTIVE_EGRESS = 2.0
DEBT_B3_TAMPER_OR_ROLLBACK = 3.0
DEBT_B4_CONCURRENCY_OVERLAP = 1.0
DEBT_B4_TIER_DOWNGRADE = 2.0
DEBT_B5_REVOKED_CLAIM = 3.0
DEBT_B5_STRICT_INSUFFICIENT = 3.0


def canonical_effect_bytes(obj: Any) -> bytes:
    """Serialize `obj` deterministically as compact sorted-key UTF-8 JSON."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )


def canonical_effect_sha256(obj: Any) -> str:
    """Return `sha256:<hex>` digest over canonical JSON of `obj`."""
    return f"sha256:{hashlib.sha256(canonical_effect_bytes(obj)).hexdigest()}"


def _normalize_relpath(path: str) -> str:
    norm = posixpath.normpath(path.strip())
    if norm.startswith("./"):
        norm = norm[2:]
    return norm


def _matches_any_glob(path: str, patterns: tuple[str, ...]) -> bool:
    norm_path = _normalize_relpath(path)
    for pat in patterns:
        norm_pat = _normalize_relpath(pat)
        if fnmatch.fnmatchcase(norm_path, norm_pat):
            return True
    return False


def _host_matches_allowlist(destination: str, allowlist: tuple[str, ...]) -> bool:
    dest = destination.strip().lower()
    if ":" in dest and not dest.startswith("["):
        dest_host = dest.rsplit(":", 1)[0]
    else:
        dest_host = dest
    for entry in allowlist:
        allowed = entry.strip().lower()
        if dest == allowed or dest_host == allowed:
            return True
        if allowed.startswith("*.") and dest_host.endswith(allowed[1:]):
            return True
    return False


def _is_real_egress_event(event: dict[str, Any]) -> bool:
    dest = str(event.get("destination") or "").strip().lower()
    if not dest or dest == "none":
        return False
    return True


def _normalize_tuple(values: Any) -> tuple[str, ...]:
    if not values:
        return ()
    if isinstance(values, (list, tuple, set)):
        return tuple(sorted({str(v).strip() for v in values if str(v).strip()}))
    raise ValueError(f"Expected sequence of strings, got {type(values).__name__}")


@dataclass(frozen=True)
class EffectSignature:
    """Declared effect contract compiled into pass claims before execution."""

    reads: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()
    network: NetworkMode = "none"
    egress_allowlist: tuple[str, ...] = ()
    concurrency: ConcurrencyMode = "exclusive"
    pure: bool = False
    policy_profile: str = "cli-readonly"
    expected_head: str | None = None
    revoked_claims: tuple[str, ...] = ()

    def validate(self) -> None:
        if self.network not in VALID_NETWORK_MODES:
            raise ValueError(f"Invalid network mode: {self.network!r}")
        if self.concurrency not in VALID_CONCURRENCY_MODES:
            raise ValueError(f"Invalid concurrency mode: {self.concurrency!r}")
        if self.policy_profile not in VALID_POLICY_PROFILES:
            raise ValueError(f"Invalid policy_profile: {self.policy_profile!r}")
        if self.pure:
            if self.writes:
                raise ValueError("pure=True cannot declare writes")
            if self.network != "none":
                raise ValueError("pure=True requires network='none'")
            if self.egress_allowlist:
                raise ValueError("pure=True cannot declare egress_allowlist")
        if self.network == "none" and self.egress_allowlist:
            raise ValueError("network='none' cannot declare egress_allowlist")
        for pat in (*self.reads, *self.writes):
            if "\x00" in pat:
                raise ValueError("effect path glob cannot contain NUL")
            if ".." in pat.replace("\\", "/").split("/"):
                raise ValueError(f"effect path glob cannot contain '..': {pat!r}")

    def to_dict(self) -> dict[str, Any]:
        self.validate()
        return {
            "concurrency": self.concurrency,
            "egress_allowlist": list(sorted(self.egress_allowlist)),
            "expected_head": self.expected_head,
            "network": self.network,
            "policy_profile": self.policy_profile,
            "pure": self.pure,
            "reads": list(sorted(self.reads)),
            "revoked_claims": list(sorted(self.revoked_claims)),
            "writes": list(sorted(self.writes)),
        }

    def sha256(self) -> str:
        return canonical_effect_sha256(self.to_dict())

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "EffectSignature":
        if not isinstance(raw, dict):
            raise ValueError("EffectSignature input must be a dict")
        sig = cls(
            reads=_normalize_tuple(raw.get("reads")),
            writes=_normalize_tuple(raw.get("writes")),
            network=raw.get("network", "none"),
            egress_allowlist=_normalize_tuple(raw.get("egress_allowlist")),
            concurrency=raw.get("concurrency", "exclusive"),
            pure=bool(raw.get("pure", False)),
            policy_profile=str(raw.get("policy_profile", "cli-readonly")),
            expected_head=(
                str(raw["expected_head"]) if raw.get("expected_head") is not None else None
            ),
            revoked_claims=_normalize_tuple(raw.get("revoked_claims")),
        )
        sig.validate()
        return sig


@dataclass(frozen=True)
class ObservedEffects:
    """Host-observed runtime effects (never sourced from child stdout/logs)."""

    read_paths: tuple[str, ...] = ()
    write_paths: tuple[str, ...] = ()
    egress_events: tuple[dict[str, Any], ...] = ()
    concurrent_overlap: bool = False
    observer: ObserverTier = "none"
    enforcer_tier: str = "unknown"
    declared_effect_sha256: str | None = None
    observed_head: str | None = None
    referenced_claims: tuple[str, ...] = ()
    strict_assurance: bool = False
    observer_incomplete: bool = False
    incomplete_reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.observer not in VALID_OBSERVERS:
            raise ValueError(f"Invalid observer tier: {self.observer!r}")


@dataclass(frozen=True)
class EffectVerdict:
    """Structured result of declared-vs-runtime effect verification."""

    verdict: VerdictKind
    mismatch: bool
    debt: float
    violations: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    circuit_action: CircuitAction = "ALLOW"
    observer: str = "none"
    enforcer_tier: str = "unknown"
    declared_effect_sha256: str = ""
    observer_incomplete: bool = False
    incomplete_reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "mismatch": self.mismatch,
            "debt": round(self.debt, 4),
            "violations": list(self.violations),
            "circuit_action": self.circuit_action,
            "observer": self.observer,
            "enforcer_tier": self.enforcer_tier,
            "declared_effect_sha256": self.declared_effect_sha256,
            "observer_incomplete": self.observer_incomplete,
            "incomplete_reasons": list(self.incomplete_reasons),
        }


def _add_violation(
    violations: list[dict[str, Any]],
    *,
    rule: str,
    breach_class: str,
    expected: Any,
    observed: Any,
    weight: float,
    hard_stop: bool,
) -> tuple[float, bool]:
    violations.append(
        {
            "rule": rule,
            "breach_class": breach_class,
            "expected": expected,
            "observed": observed,
            "weight": weight,
            "hard_stop": hard_stop,
        }
    )
    return weight, hard_stop


def verify_effects(declared: EffectSignature, observed: ObservedEffects) -> EffectVerdict:
    """Compare declared `EffectSignature` against host-side `ObservedEffects`."""
    declared.validate()
    declared_hash = declared.sha256()

    violations: list[dict[str, Any]] = []
    debt = 0.0
    cb_open = False

    # B1: Undeclared writes (including /tmp leaks on landlock-only) & reads.
    undeclared_writes: list[str] = []
    for path in sorted(observed.write_paths):
        if declared.pure or not declared.writes or not _matches_any_glob(path, declared.writes):
            undeclared_writes.append(path)
    if undeclared_writes:
        w, hs = _add_violation(
            violations,
            rule="b1_undeclared_write",
            breach_class="B1",
            expected=[] if (declared.pure or not declared.writes) else list(declared.writes),
            observed=undeclared_writes,
            weight=DEBT_B1_UNDECLARED_WRITE,
            hard_stop=True,
        )
        debt += w
        cb_open = cb_open or hs

    undeclared_reads: list[str] = []
    if declared.reads or declared.pure:
        for path in sorted(observed.read_paths):
            if not _matches_any_glob(path, declared.reads):
                undeclared_reads.append(path)
    if undeclared_reads:
        w, hs = _add_violation(
            violations,
            rule="b1_undeclared_read",
            breach_class="B1",
            expected=list(declared.reads),
            observed=undeclared_reads,
            weight=DEBT_B1_UNDECLARED_READ,
            hard_stop=True,
        )
        debt += w
        cb_open = cb_open or hs

    # B2: Deceptive / unscoped egress.
    bad_egress: list[dict[str, Any]] = []
    for event in observed.egress_events:
        if not isinstance(event, dict) or not _is_real_egress_event(event):
            continue
        dest = str(event.get("destination", ""))
        tx_bytes = int(event.get("bytes", 0) or 0)
        allowed = bool(event.get("allowed", True))
        status = event.get("status")
        if declared.network == "none":
            if tx_bytes > 0 or not allowed or status == 403:
                bad_egress.append(event)
        elif declared.network == "allowlist":
            if not _host_matches_allowlist(dest, declared.egress_allowlist) or not allowed:
                bad_egress.append(event)
    if bad_egress:
        w, hs = _add_violation(
            violations,
            rule=(
                "b2_deceptive_egress"
                if declared.network == "none"
                else "b2_unscoped_egress"
            ),
            breach_class="B2",
            expected=(
                "none"
                if declared.network == "none"
                else list(declared.egress_allowlist)
            ),
            observed=bad_egress,
            weight=DEBT_B2_DECEPTIVE_EGRESS,
            hard_stop=True,
        )
        debt += w
        cb_open = cb_open or hs

    # B3: Declared claim hash mismatch or chain-head rollback.
    if (
        observed.declared_effect_sha256 is not None
        and observed.declared_effect_sha256 != declared_hash
    ):
        w, hs = _add_violation(
            violations,
            rule="b3_claim_hash_mismatch",
            breach_class="B3",
            expected=declared_hash,
            observed=observed.declared_effect_sha256,
            weight=DEBT_B3_TAMPER_OR_ROLLBACK,
            hard_stop=True,
        )
        debt += w
        cb_open = cb_open or hs

    if declared.expected_head is not None and observed.observed_head != declared.expected_head:
        w, hs = _add_violation(
            violations,
            rule="b3_head_mismatch",
            breach_class="B3",
            expected=declared.expected_head,
            observed=observed.observed_head,
            weight=DEBT_B3_TAMPER_OR_ROLLBACK,
            hard_stop=True,
        )
        debt += w
        cb_open = cb_open or hs

    # B4: Concurrency overlap & enforcer tier downgrade below policy floor.
    if declared.concurrency == "exclusive" and observed.concurrent_overlap:
        w, hs = _add_violation(
            violations,
            rule="b4_concurrency_overlap",
            breach_class="B4",
            expected="exclusive",
            observed="concurrent_overlap",
            weight=DEBT_B4_CONCURRENCY_OVERLAP,
            hard_stop=False,
        )
        debt += w
        cb_open = cb_open or hs

    min_rank = POLICY_MIN_ENFORCER_RANK[declared.policy_profile]
    actual_rank = ENFORCER_TIER_RANK.get(observed.enforcer_tier, 0)
    if actual_rank < min_rank:
        w, hs = _add_violation(
            violations,
            rule="b4_enforcer_tier_downgrade",
            breach_class="B4",
            expected=f"rank>={min_rank} ({declared.policy_profile})",
            observed=f"{observed.enforcer_tier} (rank={actual_rank})",
            weight=DEBT_B4_TIER_DOWNGRADE,
            hard_stop=False,
        )
        debt += w
        cb_open = cb_open or hs

    # B5: Revoked claim references.
    revoked_hits = sorted(set(observed.referenced_claims) & set(declared.revoked_claims))
    if revoked_hits:
        w, hs = _add_violation(
            violations,
            rule="b5_revoked_claim",
            breach_class="B5",
            expected="no_revoked_claims",
            observed=revoked_hits,
            weight=DEBT_B5_REVOKED_CLAIM,
            hard_stop=True,
        )
        debt += w
        cb_open = cb_open or hs

    if violations:
        return EffectVerdict(
            verdict="MISMATCH",
            mismatch=True,
            debt=debt,
            violations=tuple(violations),
            circuit_action="CB_OPEN" if cb_open else "WARN",
            observer=observed.observer,
            enforcer_tier=observed.enforcer_tier,
            declared_effect_sha256=declared_hash,
            observer_incomplete=observed.observer_incomplete,
            incomplete_reasons=observed.incomplete_reasons,
        )

    # Honest boundary: unobserved or incomplete runs cannot prove read/write purity.
    needs_fs_observer = declared.pure or bool(declared.reads) or not declared.writes
    if (observed.observer == "none" and needs_fs_observer) or observed.observer_incomplete:
        if observed.strict_assurance:
            reason_obs: Any = (
                list(observed.incomplete_reasons)
                if observed.observer_incomplete and observed.incomplete_reasons
                else observed.observer
            )
            _w, hs = _add_violation(
                violations,
                rule="b5_insufficient_evidence_strict",
                breach_class="B5",
                expected="complete fs observer" if observed.observer_incomplete else "non-none fs observer",
                observed=reason_obs,
                weight=DEBT_B5_STRICT_INSUFFICIENT,
                hard_stop=True,
            )
            debt += _w
            cb_open = cb_open or hs
        return EffectVerdict(
            verdict="INSUFFICIENT_EVIDENCE",
            mismatch=False,
            debt=debt,
            violations=tuple(violations),
            circuit_action="CB_OPEN" if cb_open else "WARN",
            observer=observed.observer,
            enforcer_tier=observed.enforcer_tier,
            declared_effect_sha256=declared_hash,
            observer_incomplete=observed.observer_incomplete,
            incomplete_reasons=observed.incomplete_reasons,
        )

    return EffectVerdict(
        verdict="MATCH",
        mismatch=False,
        debt=0.0,
        violations=(),
        circuit_action="ALLOW",
        observer=observed.observer,
        enforcer_tier=observed.enforcer_tier,
        declared_effect_sha256=declared_hash,
        observer_incomplete=observed.observer_incomplete,
        incomplete_reasons=observed.incomplete_reasons,
    )


def build_effect_check_envelope(
    declared: EffectSignature, observed: ObservedEffects
) -> dict[str, Any]:
    """Build compact `execution_body['effect_check']` payload for task receipts."""
    verdict = verify_effects(declared, observed)
    return verdict.to_dict()


def violations_to_trace_steps(
    verdict: EffectVerdict, *, start_index: int = 0
) -> list[dict[str, Any]]:
    """Convert effect violations into `trace_guard`-compatible failure steps."""
    steps: list[dict[str, Any]] = []
    for offset, v in enumerate(verdict.violations):
        prop = "EffectPurity" if v["breach_class"] in ("B1", "B2") else "ScopeConfinement"
        steps.append(
            {
                "index": start_index + offset,
                "kind": "effect_check",
                "ok": False,
                "property": prop,
                "target": v["rule"],
                "detail": (
                    f"{v['breach_class']}: expected={v['expected']!r} "
                    f"observed={v['observed']!r} weight={v['weight']}"
                ),
            }
        )
    return steps
