"""Gate-lite orchestrator v0: pass → exec → settle → terminate with Continuity Receipts."""
import hashlib
import io
import ipaddress
import importlib.metadata
import json
import os
import re
import shutil
import shlex
import signal as signal_mod
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import trace_guard
from .errors import PreflightError
from .fanotify_observer import (
    FAN_CREATE,
    FAN_WRITE_MASK,
    FanotifyObserver,
    FanotifyObserverCache,
    diff_workspace_snapshots,
    fanotify_available,
    snapshot_workspace,
)
from .gnosis import GnosisTelemetry
from .homeostat import karma_actuation_armed
from .karmic_effects import (
    EffectSignature,
    ObservedEffects,
    VALID_OBSERVERS,
    build_effect_check_envelope,
)
from .kekkai_neural import KekkaiStatsMirror, classify_command_plan
from .pre_command import (
    PolicyError,
    check_covert_egress_destinations,
    evaluate_pre_command,
    policy_digest,
    validate_declared_effects,
    validate_policy,
    validate_vfs,
)
from .read_set import (
    build_strace_argv,
    enforcer_tier_for_class,
    make_trace_tempfile,
    summarize_trace_file,
)
from .tetragon_observer import (
    TetragonEventAdapter,
    detect_tetragon_capability,
)

try:
    from continuity_receipt import __version__ as RECEIPT_RUNTIME_VERSION, records
    from continuity_receipt.bundle import TaskChain, receipt_digest
    from continuity_receipt.canon import canonical_bytes, sha256_prefixed
    from continuity_receipt import keys
    from .tokens import issue_pass, verify_pass
    RECEIPT_IMPORT_ERROR = None
except ModuleNotFoundError as exc:
    if exc.name != "continuity_receipt" and not (exc.name or "").startswith("continuity_receipt."):
        raise
    RECEIPT_RUNTIME_VERSION = "missing"
    records = TaskChain = canonical_bytes = sha256_prefixed = keys = None
    issue_pass = verify_pass = None
    RECEIPT_IMPORT_ERROR = exc

from .models import SLOT_CLASSES, Slot, Tenant, now_epoch
from .registry import Registry

POLICY_VERSION = "2026-09-17.1"
RECEIPT_SPEC = "continuity-receipt/0.5"
RECEIPT_PACKAGE_VERSION = "0.5.0"
PROFILE_ID = "urn:mandala:runner-profile:bwrap-v1"
PROFILE_WRAPPER_SHA256 = "sha256:f7da8d6c3809ac5adbc4631c82fb9327abdb69638715bb0ea1493dc79996411e"
# L2 egress profile: the bwrap-egress wrapper (proxy-only egress, no raw
# network). Same bwrap/jq dependencies; a distinct wrapper digest and profile
# id so receipts can bind the enforced-egress mechanism.
PROFILE_ID_EGRESS = "urn:mandala:runner-profile:bwrap-egress-v1"
PROFILE_WRAPPER_EGRESS_SHA256 = "sha256:0a0720955e135ec2a6b31a74fcdb1a9c8ecfb372177fb8f6d925d48379b17a43"
PROFILE_EGRESS_SIDECAR_SHA256 = {
    "mandala-egress-proxy.py": "sha256:63400f0d98fc07ff29f5ef218ae6de4d72bed8e040e12bc21785e9af3dbf9d00",
    "mandala-fetch.py": "sha256:d1ce7db2a926d80174319582e047f87d1f65672d4f22661dfd71b13f404bfb33",
}
PROFILE_DIALOUT_WORKER_SHA256 = "sha256:034b4bb9cf5543e2e08d03056099e84c044160d941027f6265e85b69459d490c"
PROFILE_AUX_SERVICE_SHA256 = {
    **PROFILE_EGRESS_SIDECAR_SHA256,
    "mandala-dialout-worker.py": PROFILE_DIALOUT_WORKER_SHA256,
}
_CPUSET_RE = re.compile(r"^[0-9]+(?:[-,][0-9]+)*$")
PROFILE_BWRAP_SHA256 = "sha256:e318903862396f96de3df57264e0158682b952fd3fb53ac23d876413e7b30f71"
# Reviewed bwrap digests: Ubuntu 24.04 (0.9.0) + Debian 13 VPS (0.12.0-1~deb13u1)
PROFILE_BWRAP_REVIEWED_SHA256S = frozenset({
    PROFILE_BWRAP_SHA256,
    "sha256:573236e5328ac2ebb08f59ae3a9805b4f8d12bdef14be8af4450d5463294985f",
})
PROFILE_JQ_SHA256 = "sha256:59cfd58d7e470b103aede0e7589cfea929e45ee27f5471f08aa9676ac7bfc566"
# Reviewed jq digests: Ubuntu 24.04.1/.3 + Ubuntu 24.04.4 (1.7.1-3ubuntu0.24.04.4, Dec 21 2026) + Debian 13 VPS (1.7.1-6+deb13u4)
PROFILE_JQ_REVIEWED_SHA256S = frozenset({
    PROFILE_JQ_SHA256,
    "sha256:db2438d431415bf932146d36a202e89a1d34650b383dfa86bd5a9e7189dfcdd5",
    "sha256:b0b41584d8c82894b00e6963b1ec25ee8a22645993796eb373fea831c34a30be",
    "sha256:eee6f2ae7194cf9ea6d8fbfb7132a1556bb54ed19b21f89e2f1de8a2452eec85",
})
PROFILE_ID_LANDLOCK = "urn:mandala:runner-profile:landlock-wm-v1"
PROFILE_WRAPPER_LANDLOCK_SHA256 = "sha256:5ab3e88b48b29de63ba891417800a751ae45152209d4ae6bb12696c8f926b8b8"
PROFILE_ID_LANDLOCK_DIRECT = "urn:mandala:runner-profile:landlock-wm-direct-v1"
PROFILE_WM_SANDBOX_SHA256 = "sha256:e5d26d557efb99e035858289f8520dcbbf2edf99282721f2a485d85f987a1595"
PROFILE_ID_BWRAP_LANDLOCK = "urn:mandala:runner-profile:bwrap-landlock-v1"
PROFILE_WRAPPER_BWRAP_LANDLOCK_SHA256 = "sha256:72f00c02e08f5f2a3a777b91892a7ec04dd17a9f7fe4f39505f9e82ab955b1ee"
PROFILE_ID_FC = "urn:mandala:runner-profile:firecracker-snap-v1"
PROFILE_WRAPPER_FC_SHA256 = "sha256:b1ee8dd21d23b4eb91ab4b7870912001157530c890a74c37d4577520a4f8bbb9"
PROFILE_FC_API_EXEC_SHA256 = "sha256:de103862749ae5fd5d6d70cacbfacf5cdf8f12167a19ec76525107c9ce0c1ed1"
PROFILE_VSOCK_EGRESS_PROXY_SHA256 = "sha256:64a6f5b79a09a88b0cf52f0a984fad3a950a107d82d2fc37ad776b2657233152"
FC_REQUIRED_ARTIFACTS = ("kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap")
GATE_CLASS = "gate-lite"
BLOCKED_STATES = ("terminated", "expired", "denied", "frozen", "receipt_incomplete")
CPU_QUOTA_PERCENT = {"small": 100, "medium": 200}
TERMINAL_STATES = ("terminated", "expired", "denied", "receipt_incomplete")
# Lifecycle transitions that are in flight (issue #1): a start may not be
# sealed and a seal may not be started while one of these is held. `starting`
# is written by the atomic start CAS before any receipt or side effect;
# `terminating` reserves a terminal transition so a concurrent start cannot
# slip between the read and the seal.
STARTING_STATE = "starting"
TERMINATING_STATE = "terminating"
PRE_START_STATES = ("placed", "active")
# States an idle seal may start from. `frozen` is a static non-terminal state
# (snapshot attestation), not an in-flight transition, so it stays sealable.
IDLE_SEALABLE_STATES = ("placed", "active", "frozen")


class EmitterError(RuntimeError):
    """Receipt emitter unavailable — the gate fails closed (no unrecorded work)."""


class RunnerProfileError(PreflightError):
    """Real execution is unavailable until its runner has a reviewed profile."""

    def __init__(self, message: str, *, code="runner_profile_refused", expected=None, found=None, action=None):
        super().__init__(code, message, expected=expected, found=found,
                         action=action or "configure a runner matching the reviewed profile")


class PassError(PermissionError):
    """Pass/token authorization failure. `code` is the stable machine code
    (token_required, token_invalid, pass_expired, token_subject_mismatch,
    token_slot_mismatch, pass_replayed, agent_not_registered)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def rfc3339(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def verify_aux_service_digests(
    tools_dir: str | Path | None = None,
    *,
    expected: dict[str, str] | None = None,
    strict: bool = False,
) -> dict:
    """Verify SHA-256 digests of reviewed auxiliary services (proxy, fetch, dial-out)."""
    root = Path(tools_dir) if tools_dir is not None else (Path(__file__).resolve().parents[1] / "tools")
    pins = dict(PROFILE_AUX_SERVICE_SHA256 if expected is None else expected)
    observed: dict[str, str | None] = {}
    mismatches: list[dict] = []
    for name, want in pins.items():
        path = root / name
        if not path.is_file():
            observed[name] = None
            mismatches.append({"file": name, "expected": want, "found": "missing"})
            continue
        got = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        observed[name] = got
        if got != want:
            mismatches.append({"file": name, "expected": want, "found": got})
    report = {"ok": len(mismatches) == 0, "observed": observed, "mismatches": mismatches}
    if strict and mismatches:
        first = mismatches[0]
        raise RunnerProfileError(
            f"auxiliary service digest mismatch: {first['file']}",
            code="aux_service_digest_mismatch",
            expected=first["expected"],
            found=first["found"],
            action="restore the reviewed auxiliary service script or update its pinned qualification record",
        )
    return report


def tree_hash(root: Path) -> str:
    """Deterministic hash over file names + contents under `root`."""
    digest = hashlib.sha256()
    files: list[Path] = []
    for dirpath, _, filenames in os.walk(root):
        base = Path(dirpath)
        for fn in filenames:
            files.append(base / fn)
    for path in sorted(files):
        if path.is_file():
            digest.update(str(path.relative_to(root)).encode("utf-8"))
            digest.update(b"\x00")
            with path.open("rb") as fh:
                digest.update(hashlib.file_digest(fh, "sha256").digest())
    return "sha256:" + digest.hexdigest()


def _safe_extract(tar: tarfile.TarFile, target: Path) -> None:
    target = target.resolve()
    for member in tar.getmembers():
        member_path = (target / member.name).resolve()
        if member_path != target and not str(member_path).startswith(str(target) + os.sep):
            raise ValueError(f"unsafe path in snapshot archive: {member.name}")
        if member.issym() or member.islnk() or member.isdev():
            raise ValueError(f"unsupported entry in snapshot archive: {member.name}")
    try:
        tar.extractall(target, filter="data")
    except TypeError:
        tar.extractall(target)


@dataclass
class ExecResult:
    exit_code: int
    stdout_hash: str
    artifacts: list = field(default_factory=list)
    resources: dict = field(default_factory=dict)
    egress: list = field(default_factory=list)
    stderr_hash: str | None = None
    killed_by: str | None = None
    read_set_sha256: str | None = None
    read_set_count: int | None = None
    read_set_observer: str = "none"
    read_paths: tuple[str, ...] = ()
    write_paths: tuple[str, ...] = ()
    concurrent_overlap: bool = False
    observer_incomplete: bool = False
    incomplete_reasons: tuple[str, ...] = ()


def parse_payload(payload_ref: str) -> dict:
    """Payload is a plain command or a declared-execution envelope.

    Envelope: {"program": "curl", "args": [...], "net": true,
               "egress": ["example.com"]}. Egress is default-deny: network is
    shared only when `net` is true AND destinations are declared. Undeclared
    attempts run without network and are recorded as denied. These entries
    are the declared intent with their baseline enforcement; with the
    egress-capable wrapper profile (`bwrap-egress`), the runner replaces them
    with enforced outcomes from the proxy log
    (`"enforcer": "unix-proxy-allowlist"`). See
    design/EGRESS_ENFORCEMENT_2026-09-30.md.
    """
    text = payload_ref.strip()
    if text.startswith("{"):
        def unique_members(pairs):
            result = {}
            for name, value in pairs:
                if name in result:
                    raise ValueError(f"duplicate payload envelope member: {name}")
                result[name] = value
            return result

        data = json.loads(text, object_pairs_hook=unique_members)
        program = data.get("program")
        if not isinstance(program, str) or not program or "\x00" in program:
            raise ValueError("payload envelope needs a non-empty string 'program' without NUL")
        args = data.get("args", [])
        declared = data.get("egress", [])
        for name, values in (("args", args), ("egress", declared)):
            if (not isinstance(values, list)
                    or any(not isinstance(value, str) or "\x00" in value
                           or (name == "egress" and not value) for value in values)):
                raise ValueError(f"payload envelope '{name}' must be an array of strings without NUL")
        wants_net = data.get("net", False)
        if not isinstance(wants_net, bool):
            raise ValueError("payload envelope 'net' must be a boolean")
        wants_rw = data.get("rw")
        if wants_rw is not None and not isinstance(wants_rw, bool):
            raise ValueError("payload envelope 'rw' must be a boolean")
    else:
        parts = shlex.split(text)
        if not parts:
            raise ValueError("empty payload")
        program, args = parts[0], parts[1:]
        wants_net, declared, wants_rw = False, [], None

    allowed_net = wants_net and bool(declared)
    # `enforced` is per entry: denials are enforced by the netns unshare.
    # Granted egress is whole-network on the baseline wrapper, so declared
    # destinations are recorded intent and are NOT individually enforced;
    # the egress wrapper replaces these entries with proxy-log outcomes.
    egress = [
        {
            "destination": dest,
            "bytes": None if allowed_net else 0,
            "allowed": allowed_net,
            "enforcer": (
                "bwrap --share-net (whole network; destinations not individually enforced)"
                if allowed_net else "bwrap --unshare-net"
            ),
            "enforced": not allowed_net,
        }
        for dest in declared
    ]
    if wants_net and not declared:
        egress = [
            {
                "destination": "undeclared",
                "bytes": 0,
                "allowed": False,
                "enforcer": "bwrap --unshare-net",
                "enforced": True,
                "denied_reason": "net requested without declared destinations",
            }
        ]
    parsed = {
        "program": program,
        "args": args,
        "net": allowed_net,
        "requested_net": wants_net,
        "declared": declared,
        "egress": egress,
    }
    if wants_rw is not None:
        parsed["rw"] = wants_rw
    return parsed


def _plan_envelope(plan: dict) -> str:
    envelope = {
        "schema": "wm-sandbox-exec-v1",
        "program": plan["program"],
        "args": plan["args"],
        "net": plan["net"],
        "egress": list(plan.get("declared") or []),
    }
    workspace = plan.get("workspace")
    if workspace:
        envelope["workspace"] = workspace
        envelope["rw"] = bool(plan.get("rw", True))
    return json.dumps(envelope)


def _egress_outcomes_from_log(
    plan: dict,
    log_path,
    *,
    enforcer: str = "unix-proxy-allowlist",
) -> list[dict] | None:
    """Build enforced egress outcomes from the wrapper's proxy log.

    Returns None only when no egress log was requested. Once a log path was
    requested, missing, unreadable, or malformed evidence becomes an explicit
    fail-closed outcome; callers must not fall back to declared intent.
    Successful outcomes are keyed by normalized host *and port* so traffic to
    multiple services on one host is not attributed to the first port seen.
    """
    path = Path(log_path)

    def unavailable(reason: str) -> list[dict]:
        return [
            {
                "destination": destination,
                "bytes": 0,
                "allowed": False,
                "enforced": False,
                "enforcer": enforcer,
                "evidence_error": reason,
            }
            for destination in plan.get("declared") or []
        ]

    if not path.is_file():
        return unavailable("proxy log missing")
    records = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                record = json.loads(line)
                if not isinstance(record, dict):
                    return unavailable("proxy log contains a non-object JSONL record")
                records.append(record)
    except (OSError, UnicodeError, ValueError):
        return unavailable("proxy log unreadable or malformed")

    def normalize_host(host: str) -> str:
        # Match the proxy allowlist's identity rules, including IDNA aliases.
        host = host.strip().strip("[]").lower().rstrip(".")
        try:
            return ipaddress.ip_address(host).compressed.lower()
        except ValueError:
            host = host.encode("idna").decode("ascii")
            if (not host or len(host) > 253
                    or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                           for label in host.split("."))):
                raise ValueError("invalid destination hostname")
            return host

    totals: dict[tuple[str, int], dict] = {}
    denies: dict[tuple[str, int], dict] = {}
    starts: dict[str, tuple[str, int]] = {}
    completed: set[str] = set()
    for record in records:
        host = record.get("host")
        port = record.get("port")
        if (not isinstance(host, str) or not host.strip()
                or not isinstance(port, int) or isinstance(port, bool)
                or not 1 <= port <= 65535
                or not isinstance(record.get("allowed"), bool)):
            return unavailable("proxy log contains an invalid destination record")
        try:
            normalized_host = normalize_host(host)
        except (UnicodeError, ValueError):
            return unavailable("proxy log contains an invalid destination hostname")
        key = (normalized_host, port)
        event = record.get("event")
        connection_id = record.get("connection_id")
        if event in ("connect_start", "http_start"):
            if (not record["allowed"] or not isinstance(connection_id, str)
                    or not connection_id or connection_id in starts):
                return unavailable("proxy log contains an invalid or duplicate connection start")
            starts[connection_id] = key
            continue
        if event in ("connect_complete", "http_complete"):
            if (not record["allowed"] or not isinstance(connection_id, str)
                    or connection_id not in starts or connection_id in completed
                    or starts[connection_id] != key):
                return unavailable("proxy log contains an orphan or duplicate connection completion")
            completed.add(connection_id)
            out_bytes, in_bytes = record.get("bytes_out", 0), record.get("bytes_in", 0)
            if (not isinstance(out_bytes, int) or isinstance(out_bytes, bool) or out_bytes < 0
                    or not isinstance(in_bytes, int) or isinstance(in_bytes, bool) or in_bytes < 0):
                return unavailable("proxy log contains invalid byte counts")
            bucket = totals.setdefault(key, {"bytes_out": 0, "bytes_in": 0})
            bucket["bytes_out"] += out_bytes
            bucket["bytes_in"] += in_bytes
        elif not record["allowed"] and event in ("connect", "http"):
            denies.setdefault(key, {"reason": record.get("reason") or "denied"})
        else:
            return unavailable("proxy log contains an unsupported or incomplete event")

    if set(starts) != completed:
        return unavailable("proxy log contains a connection without a terminal outcome")

    def parse_destination(destination: str) -> tuple[str, int | None]:
        destination = destination.strip()
        if destination.startswith("["):
            host, marker, rest = destination[1:].partition("]")
            if not marker:
                raise ValueError("invalid bracketed destination")
            if ipaddress.ip_address(host).version != 6:
                raise ValueError("bracketed destination must be IPv6")
            if rest.startswith(":") and rest[1:].isdigit():
                port = int(rest[1:])
                if not 1 <= port <= 65535:
                    raise ValueError("invalid destination port")
                return normalize_host(host), port
            if not rest:
                return normalize_host(host), None
            raise ValueError("invalid bracketed destination")
        try:
            return ipaddress.ip_address(destination).compressed.lower(), None
        except ValueError:
            pass
        host, marker, port_text = destination.rpartition(":")
        if marker and port_text.isdigit() and host:
            port = int(port_text)
            if not 1 <= port <= 65535:
                raise ValueError("invalid destination port")
            return normalize_host(host), port
        return normalize_host(destination), None

    def format_destination(host: str, port: int) -> str:
        return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"

    entries: list[dict] = []
    try:
        declared_keys = {parse_destination(declared) for declared in plan.get("declared") or []}
    except (UnicodeError, ValueError):
        return unavailable("declared allowlist contains an invalid destination")
    if any(key not in declared_keys and (key[0], None) not in declared_keys for key in totals):
        return unavailable("proxy log contains allowed traffic outside the declared allowlist")
    for declared in plan.get("declared") or []:
        host, port = parse_destination(declared)
        matched_totals = [
            (record_key, total) for record_key, total in totals.items()
            if record_key[0] == host and (port is None or record_key[1] == port)
        ]
        matched_denies = [
            (record_key, deny) for record_key, deny in denies.items()
            if record_key[0] == host and (port is None or record_key[1] == port)
        ]
        if matched_totals:
            bytes_out = sum(total["bytes_out"] for _, total in matched_totals)
            bytes_in = sum(total["bytes_in"] for _, total in matched_totals)
            entries.append({
                "destination": declared,
                "bytes": bytes_out + bytes_in,
                "bytes_out": bytes_out,
                "bytes_in": bytes_in,
                "allowed": True,
                "enforced": True,
                "enforcer": enforcer,
            })
        elif matched_denies:
            entries.append({
                "destination": declared,
                "bytes": 0,
                "allowed": False,
                "enforced": True,
                "enforcer": enforcer,
                "denied_reason": matched_denies[0][1]["reason"],
            })
        else:
            entries.append({
                "destination": declared,
                "bytes": 0,
                "allowed": True,
                "enforced": True,
                "enforcer": enforcer,
            })
    for key, deny in denies.items():
        if key not in declared_keys and (key[0], None) not in declared_keys:
            entries.append({
                "destination": format_destination(key[0], key[1]),
                "bytes": 0,
                "allowed": False,
                "enforced": True,
                "enforcer": enforcer,
                "denied_reason": deny["reason"],
            })
    return entries


class StubRunner:
    """Deterministic runner for tests and dogfood dry-runs."""

    sandbox_class = "none"

    def run(self, slot: dict, payload_ref: str, on_spawn=None) -> ExecResult:
        return ExecResult(
            exit_code=0,
            stdout_hash=sha256_prefixed(("stub:" + payload_ref).encode()),
            resources={"cpu_ms": 900, "mem_peak_mb": 32, "disk_peak_mb": 4},
            egress=[{"destination": "none", "bytes": 0, "allowed": True,
                     "enforcer": "demo-stub", "enforced": False}],
        )


class SandboxRunner:
    """Identity-check a host wrapper pending a qualified receipt profile.

    The configured binary is resolved and hashed, but real runs remain blocked
    until evidence for the exact executable and its mechanisms is reviewed
    against the pinned receipt vocabulary. An adapter hint selects how the
    wrapper is invoked; it does not qualify the mechanism. A digest identifies
    bytes; it proves no containment behavior.
    """

    sandbox_class = "unknown"

    def __init__(self, runner_path: str, sandbox_class: str | None = None):
        try:
            self.runner_path = str(Path(runner_path).expanduser().resolve(strict=True))
            if not Path(self.runner_path).is_file() or not os.access(self.runner_path, os.X_OK):
                raise RunnerProfileError("runner identity unavailable: executable is not runnable")
            self.runner_digest = self._digest(self.runner_path)
        except RunnerProfileError:
            raise
        except OSError as exc:
            raise RunnerProfileError(f"runner identity unavailable: {exc}") from exc
        adapter_hint = sandbox_class
        if adapter_hint is None:
            adapter_hint = os.environ.get("WM_MANDALA_SANDBOX_CLASS")
        if adapter_hint is None:
            adapter_hint = os.environ.get("WM_SANDBOX_CLASS")
        runner_name = Path(self.runner_path).name
        if adapter_hint is None:
            if "bwrap-landlock" in runner_name:
                adapter_hint = "bwrap-landlock"
            elif "landrun" in runner_name or "landlock" in runner_name or "wm-sandbox" in runner_name:
                adapter_hint = "landlock"
            elif "firecracker" in runner_name:
                adapter_hint = "microvm-fc"

        # Selection is useful for choosing a wrapper adapter, but neither a
        # class string nor the wrapper's filename is qualification evidence.
        self.adapter_id = adapter_hint
        self.sandbox_class = "unknown"
        self.profile_id = None
        self.profile_status = "unqualified"

        spec = self._reviewed_profiles().get(self.runner_digest)
        if spec is not None and self._dependencies_match():
            # Only the exact reviewed bytes qualify. A contradictory hint on
            # those bytes (for example a Landlock hint on Bubblewrap-only
            # bytes) is a typed refusal, never a silently misreported class.
            if adapter_hint not in spec["allowed_hints"]:
                expected_cls = spec["sandbox_class"]
                raise RunnerProfileError(
                    f"runner class hint contradicts the reviewed {expected_cls} wrapper; refusing",
                    code="runner_class_hint_conflict",
                    expected=f"{expected_cls}-compatible selection or no hint",
                    found=adapter_hint,
                    action=f"remove the conflicting class hint or select the reviewed {expected_cls} wrapper",
                )
            self.profile_id = spec["profile_id"]
            self.profile_status = "locally_qualified"
            self.sandbox_class = spec["sandbox_class"]

        self._observed_adapter_id = self.adapter_id
        self._observed_class = self.sandbox_class
        self._observed_profile_id = self.profile_id
        self._observed_profile_status = self.profile_status
        self._fanotify_ro_cache = FanotifyObserverCache(max_entries=16)

    @staticmethod
    def _digest(path: str) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as runner_file:
            for chunk in iter(lambda: runner_file.read(1024 * 1024), b""):
                digest.update(chunk)
        return "sha256:" + digest.hexdigest()

    @staticmethod
    def _reviewed_profiles() -> dict[str, dict]:
        # Resolved dynamically from module globals so profile tests can patch
        # individual constants without import-time aliasing.
        return {
            PROFILE_WRAPPER_SHA256: {
                "profile_id": PROFILE_ID,
                "sandbox_class": "bwrap",
                "allowed_hints": (None, "bwrap"),
                "deps": (("bwrap", PROFILE_BWRAP_SHA256), ("jq", PROFILE_JQ_SHA256)),
            },
            PROFILE_WRAPPER_EGRESS_SHA256: {
                "profile_id": PROFILE_ID_EGRESS,
                "sandbox_class": "bwrap",
                "allowed_hints": (None, "bwrap"),
                "deps": (("bwrap", PROFILE_BWRAP_SHA256), ("jq", PROFILE_JQ_SHA256)),
            },
            PROFILE_WRAPPER_LANDLOCK_SHA256: {
                "profile_id": PROFILE_ID_LANDLOCK,
                "sandbox_class": "landlock",
                "allowed_hints": (None, "landlock"),
                "deps": (("wm-sandbox", PROFILE_WM_SANDBOX_SHA256), ("jq", PROFILE_JQ_SHA256)),
            },
            PROFILE_WM_SANDBOX_SHA256: {
                "profile_id": PROFILE_ID_LANDLOCK_DIRECT,
                "sandbox_class": "landlock",
                "allowed_hints": (None, "landlock"),
                "deps": (),
            },
            PROFILE_WRAPPER_BWRAP_LANDLOCK_SHA256: {
                "profile_id": PROFILE_ID_BWRAP_LANDLOCK,
                "sandbox_class": "bwrap-landlock",
                "allowed_hints": (None, "bwrap-landlock"),
                "deps": (
                    ("bwrap", PROFILE_BWRAP_SHA256),
                    ("wm-sandbox", PROFILE_WM_SANDBOX_SHA256),
                    ("jq", PROFILE_JQ_SHA256),
                ),
            },
        }

    def _deps_for_digest(self) -> tuple[tuple[str, str], ...]:
        spec = self._reviewed_profiles().get(self.runner_digest)
        if spec is not None:
            return spec["deps"]
        return (("bwrap", PROFILE_BWRAP_SHA256), ("jq", PROFILE_JQ_SHA256))

    def _deps_for_profile(self, profile_id: str | None) -> tuple[tuple[str, str], ...]:
        for spec in self._reviewed_profiles().values():
            if spec["profile_id"] == profile_id:
                return spec["deps"]
        if profile_id == PROFILE_ID_FC:
            return (("jq", PROFILE_JQ_SHA256),)
        return (("bwrap", PROFILE_BWRAP_SHA256), ("jq", PROFILE_JQ_SHA256))

    @staticmethod
    def _dep_digest_allowed(name: str, observed: str, expected: str) -> bool:
        if observed == expected:
            return True
        if name == "bwrap" and expected == PROFILE_BWRAP_SHA256 and observed in PROFILE_BWRAP_REVIEWED_SHA256S:
            return True
        if name == "jq" and expected == PROFILE_JQ_SHA256 and observed in PROFILE_JQ_REVIEWED_SHA256S:
            return True
        return False

    def _dependencies_match(self) -> bool:
        for name, expected in self._deps_for_digest():
            path = shutil.which(name)
            if not path:
                return False
            try:
                if not self._dep_digest_allowed(name, self._digest(path), expected):
                    return False
            except OSError:
                return False
        if self.runner_digest == PROFILE_WRAPPER_EGRESS_SHA256:
            if not self._egress_sidecars_match():
                return False
        return True

    def _egress_sidecar_digests(self) -> dict[str, str] | None:
        sidecars = {}
        root = Path(self.runner_path).parent
        for name in PROFILE_EGRESS_SIDECAR_SHA256:
            path = root / name
            try:
                sidecars[name] = self._digest(str(path.resolve(strict=True)))
            except OSError:
                return None
        return sidecars

    def _egress_sidecars_match(self) -> bool:
        observed = self._egress_sidecar_digests()
        return observed == PROFILE_EGRESS_SIDECAR_SHA256

    def _check_pinned_deps(self, deps: tuple[tuple[str, str], ...]) -> None:
        for name, expected in deps:
            path = shutil.which(name)
            if not path:
                raise RunnerProfileError(
                    f"runner dependency identity mismatch: {name}", code="runner_dependency_mismatch",
                    expected=expected, found="missing",
                    action=f"install the reviewed {name} executable and retry",
                )
            try:
                dependency_digest = self._digest(path)
            except OSError as exc:
                raise RunnerProfileError(
                    f"runner dependency identity unavailable: {name}: {exc}",
                    code="runner_dependency_unavailable", expected=expected, found="unavailable",
                    action=f"restore the reviewed {name} executable and retry",
                ) from exc
            if not self._dep_digest_allowed(name, dependency_digest, expected):
                raise RunnerProfileError(
                    f"runner dependency identity mismatch: {name}", code="runner_dependency_mismatch",
                    expected=expected, found=dependency_digest,
                    action=f"install the reviewed {name} executable and retry",
                )

    def _require_profile(self) -> None:
        if self.sandbox_class != self._observed_class:
            raise RunnerProfileError("runner profile class mismatch", expected=self._observed_class, found=self.sandbox_class)
        if self.adapter_id != self._observed_adapter_id:
            raise RunnerProfileError("runner adapter selection mismatch", expected=self._observed_adapter_id, found=self.adapter_id)
        if self.profile_id != self._observed_profile_id:
            raise RunnerProfileError("runner profile identity mismatch", expected=self._observed_profile_id, found=self.profile_id)
        if self.profile_status != self._observed_profile_status:
            raise RunnerProfileError("runner profile status mismatch", expected=self._observed_profile_status, found=self.profile_status)
        try:
            current_path = str(Path(self.runner_path).resolve(strict=True))
            current_digest = self._digest(current_path)
        except OSError as exc:
            raise RunnerProfileError(f"runner identity unavailable: {exc}", expected=self.runner_path, found="unavailable") from exc
        if current_path != self.runner_path or current_digest != self.runner_digest:
            raise RunnerProfileError("runner identity changed after inspection", expected=self.runner_digest, found=current_digest)
        if self.profile_id == PROFILE_ID_EGRESS and not self._egress_sidecars_match():
            raise RunnerProfileError("runner sidecar identity mismatch", expected=PROFILE_EGRESS_SIDECAR_SHA256, found=self._egress_sidecar_digests())
        known_profiles = {
            PROFILE_ID,
            PROFILE_ID_EGRESS,
            PROFILE_ID_LANDLOCK,
            PROFILE_ID_LANDLOCK_DIRECT,
            PROFILE_ID_BWRAP_LANDLOCK,
            PROFILE_ID_FC,
        }
        if self.profile_id not in known_profiles:
            expected_by_hint = {
                "landlock": [PROFILE_ID_LANDLOCK, PROFILE_ID_LANDLOCK_DIRECT],
                "landlock-v5": [PROFILE_ID_LANDLOCK, PROFILE_ID_LANDLOCK_DIRECT],
                "bwrap-landlock": [PROFILE_ID_BWRAP_LANDLOCK],
                "microvm-fc": [PROFILE_ID_FC],
            }
            expected_profiles = expected_by_hint.get(
                self.adapter_id, [PROFILE_ID, PROFILE_ID_EGRESS]
            )
            raise RunnerProfileError(
                "no reviewed runner profile matches executable; real payload execution is disabled",
                expected=expected_profiles,
                found=self.profile_id,
            )
        self._check_pinned_deps(self._deps_for_profile(self.profile_id))

    def _argv(self, plan: dict) -> list[str]:
        return [self.runner_path, "--exec", _plan_envelope(plan)]

    def profile_for(self, slot: dict, payload_ref: str) -> dict:
        plan = parse_payload(payload_ref)
        if slot.get("workspace"):
            plan["workspace"] = slot["workspace"]
        invocation = self._argv(plan)[1:]
        if self.profile_id == PROFILE_ID_EGRESS:
            # Keep the Continuity Receipt runner_profile wire shape stable:
            # sidecar identity is committed by the invocation digest rather
            # than added as an unrecognized profile field.
            invocation = {
                "argv": invocation,
                "sidecar_digests": self._egress_sidecar_digests(),
            }
        return {
            "profile_id": self.profile_id,
            "executable_digest": self.runner_digest,
            "invocation_digest": sha256_prefixed(canonical_bytes(invocation)),
        }

    def _wall_seconds(self, slot: dict) -> int:
        return max(int(slot.get("quotas", {}).get("wall_ms", 60000) / 1000), 1)

    def _popen(
        self,
        slot: dict,
        plan: dict,
        env: dict | None = None,
        argv_override: list[str] | None = None,
    ):
        popen_cwd = None
        if self.profile_id == PROFILE_ID_LANDLOCK_DIRECT:
            ws = plan.get("workspace")
            if ws and Path(ws).is_dir():
                popen_cwd = ws
        return subprocess.Popen(
            argv_override if argv_override is not None else self._argv(plan),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
            start_new_session=True,
            cwd=popen_cwd,
            env=env,
        )

    def _terminate(self, proc) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), signal_mod.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def _inspect_kill(self, slot: dict, proc) -> str | None:
        return None

    def _result(self, plan: dict, exit_code: int, stdout: bytes, stderr: bytes,
                killed_by: str | None = None, resources: dict | None = None,
                egress: list | None = None,
                read_set_sha256: str | None = None,
                read_set_count: int | None = None,
                read_set_observer: str = "none",
                read_paths: tuple[str, ...] = (),
                write_paths: tuple[str, ...] = (),
                concurrent_overlap: bool = False,
                observer_incomplete: bool = False,
                incomplete_reasons: tuple[str, ...] = ()) -> ExecResult:
        return ExecResult(
            exit_code=exit_code,
            stdout_hash=sha256_prefixed(stdout),
            resources=resources or {"cpu_ms": 0, "mem_peak_mb": 0, "disk_peak_mb": 0},
            egress=egress if egress is not None else [dict(entry) for entry in plan["egress"]],
            stderr_hash=sha256_prefixed(stderr),
            killed_by=killed_by,
            read_set_sha256=read_set_sha256,
            read_set_count=read_set_count,
            read_set_observer=read_set_observer,
            read_paths=read_paths,
            write_paths=write_paths,
            concurrent_overlap=concurrent_overlap,
            observer_incomplete=observer_incomplete,
            incomplete_reasons=incomplete_reasons,
        )

    def _egress_log_env(self, plan: dict) -> tuple[dict | None, Path | None]:
        """Prepare the proxy-log environment for enforced-egress runs.

        Only the L2 profile produces proxy evidence. Baseline whole-network
        grants keep their declared-intent entries and never require a log.
        """
        if (self.profile_id != PROFILE_ID_EGRESS
                or not plan.get("net") or not plan.get("declared")):
            return None, None
        log_dir = Path(tempfile.mkdtemp(prefix="mandala-egress-log-"))
        env = {**os.environ, "MANDALA_EGRESS_LOG": str(log_dir / "egress.jsonl")}
        return env, log_dir

    @staticmethod
    def _egress_log_result(plan: dict, log_dir: Path | None) -> list | None:
        if log_dir is None:
            return None
        try:
            return _egress_outcomes_from_log(plan, log_dir / "egress.jsonl")
        finally:
            shutil.rmtree(log_dir, ignore_errors=True)

    @property
    def exposes_writable_tmpdir(self) -> bool:
        """True when the sandbox leaves a host-writable tmpdir (e.g. Landlock-only)."""
        return self.sandbox_class == "landlock"

    _communicate_timeout_pad: int = 10

    def _resources_for_proc(self, proc) -> dict | None:
        return None

    def run(
        self,
        slot: dict,
        payload_ref: str,
        on_spawn=None,
        *,
        audit_read_set: bool = False,
        read_set_observer: str | None = None,
        track_tmpdir_writes: bool = False,
    ) -> ExecResult:
        self._require_profile()
        if read_set_observer is None:
            obs_mode = "ptrace-strace" if audit_read_set else "none"
        else:
            obs_mode = str(read_set_observer).strip()
            if obs_mode not in ("none", "ptrace-strace", "fanotify-fid", "ebpf-tetragon"):
                raise ValueError(f"Unsupported read_set_observer: {obs_mode!r}")
            if audit_read_set and obs_mode == "none":
                raise ValueError("audit_read_set=True conflicts with read_set_observer='none'")

        plan = parse_payload(payload_ref)
        if slot.get("workspace"):
            plan["workspace"] = slot["workspace"]
        env, log_dir = self._egress_log_env(plan)
        trace_path: Path | None = None
        argv_override: list[str] | None = None
        fan_obs: FanotifyObserver | None = None
        run_tmpdir: Path | None = None
        before_tmp_snap: dict = {}
        before_tmp_names: set[str] = set()
        tmp_fan_obs: FanotifyObserver | None = None
        fan_obs_cached = False
        ro_cache: FanotifyObserverCache | None = None
        obs_incomplete = False
        ws_writes: tuple[str, ...] = ()
        if obs_mode == "ptrace-strace":
            trace_path = make_trace_tempfile()
            try:
                argv_override = build_strace_argv(self._argv(plan), trace_path)
            except Exception:
                trace_path.unlink(missing_ok=True)
                raise
        elif obs_mode == "fanotify-fid":
            ws_dir = plan.get("workspace")
            if not ws_dir:
                raise ValueError("fanotify-fid observer requires a slot workspace")
            if plan.get("rw") is False:
                ro_cache = getattr(self, "_fanotify_ro_cache", None)
                if ro_cache is not None:
                    fan_obs = ro_cache.checkout(ws_dir, walk_subdirs=True)
                    fan_obs_cached = True
                else:
                    fan_obs = FanotifyObserver(ws_dir, walk_subdirs=True)
            else:
                fan_obs = FanotifyObserver(ws_dir, walk_subdirs=True)
        try:
            if track_tmpdir_writes and self.exposes_writable_tmpdir:
                run_tmpdir = Path(tempfile.mkdtemp(prefix="mandala-run-tmp-", dir="/tmp"))
                env = {**os.environ, **(env or {}), "TMPDIR": str(run_tmpdir)}
                before_tmp_snap = snapshot_workspace(run_tmpdir)
                tmp_root = Path("/tmp")
                if tmp_root.is_dir():
                    before_tmp_names = set(os.listdir(tmp_root))
                    if fanotify_available(tmp_root):
                        tmp_fan_obs = FanotifyObserver(tmp_root, walk_subdirs=False)
            if argv_override is not None:
                proc = self._popen(slot, plan, env=env, argv_override=argv_override)
            else:
                proc = self._popen(slot, plan, env=env)
            if on_spawn:
                on_spawn(proc.pid, os.getpgid(proc.pid), getattr(proc, "unit", None))
            timed_out = False
            try:
                stdout, stderr = proc.communicate(timeout=self._wall_seconds(slot) + self._communicate_timeout_pad)
            except subprocess.TimeoutExpired:
                self._terminate(proc)
                stdout, stderr = proc.communicate()
                timed_out = True
            killed_by = self._inspect_kill(slot, proc)
            if timed_out and killed_by is None:
                killed_by = "wall"
            exit_code = 137 if killed_by else proc.returncode
            egress = self._egress_log_result(plan, log_dir)
            if any(entry.get("evidence_error") for entry in (egress or [])):
                exit_code = 125
            rs_sha256: str | None = None
            rs_count: int | None = None
            rs_observer = "none"
            rs_paths: tuple[str, ...] = ()
            ws_writes: tuple[str, ...] = ()
            obs_incomplete = False
            incomplete_reasons: tuple[str, ...] = ()
            if trace_path is not None:
                rs_summary = summarize_trace_file(
                    trace_path,
                    host_workspace=plan.get("workspace"),
                    unlink=True,
                )
                rs_sha256 = rs_summary["read_set_sha256"]
                rs_count = rs_summary["read_set_count"]
                rs_observer = rs_summary["read_set_observer"]
                rs_paths = tuple(
                    entry["relpath"] for entry in rs_summary.get("read_set", ())
                )
            elif fan_obs is not None:
                fan_summary = fan_obs.summarize()
                rs_sha256 = fan_summary["read_set_sha256"]
                rs_count = fan_summary["read_set_count"]
                rs_observer = fan_summary["observer"]
                rs_paths = tuple(fan_summary["read_paths"])
                ws_writes = tuple(fan_summary["write_paths"])
                reasons: list[str] = []
                if fan_summary.get("overflow"):
                    reasons.append("fanotify_overflow")
                if fan_summary.get("new_dir_race"):
                    reasons.append("fanotify_new_dir_race")
                obs_incomplete = bool(reasons)
                incomplete_reasons = tuple(reasons)
            elif obs_mode == "ebpf-tetragon":
                rs_observer = "ebpf-tetragon"
                tet_events_raw = (os.environ.get("MANDALA_TETRAGON_EVENTS_JSONL") or "").strip()
                if tet_events_raw and Path(tet_events_raw).is_file():
                    raw_exec_ids = (os.environ.get("MANDALA_TETRAGON_ALLOWED_EXEC_IDS") or "").strip()
                    raw_pids = (os.environ.get("MANDALA_TETRAGON_ALLOWED_PIDS") or "").strip()
                    allowed_exec_ids = (
                        {x.strip() for x in raw_exec_ids.split(",") if x.strip()}
                        if raw_exec_ids
                        else None
                    )
                    allowed_pids = (
                        {int(x.strip()) for x in raw_pids.split(",") if x.strip().isdigit()}
                        if raw_pids
                        else (None if allowed_exec_ids is not None else {proc.pid})
                    )
                    adapter = TetragonEventAdapter(
                        host_workspace=plan.get("workspace"),
                        allowed_pids=allowed_pids,
                        allowed_exec_ids=allowed_exec_ids,
                    )
                    try:
                        with open(tet_events_raw, encoding="utf-8") as tf:
                            tet_summary = adapter.parse_lines(tf)
                        rs_sha256 = tet_summary.read_set_sha256
                        rs_count = tet_summary.read_set_count
                        rs_paths = tet_summary.read_paths
                        ws_writes = tuple(
                            sorted(set(ws_writes) | set(tet_summary.write_paths))
                        )
                        obs_incomplete = tet_summary.observer_incomplete
                        incomplete_reasons = tet_summary.incomplete_reasons
                    except OSError:
                        obs_incomplete = True
                        incomplete_reasons = ("tetragon_events_unreadable",)
                else:
                    tet_cap = detect_tetragon_capability()
                    obs_incomplete = True
                    incomplete_reasons = (
                        (f"tetragon_unavailable:{tet_cap.reason}",)
                        if not tet_cap.available
                        else ("tetragon_events_missing",)
                    )
            tmp_writes: set[str] = set()
            if run_tmpdir is not None:
                after_tmp_snap = snapshot_workspace(run_tmpdir)
                tmp_writes.update(
                    diff_workspace_snapshots(before_tmp_snap, after_tmp_snap, prefix="/tmp/")
                )
            if tmp_fan_obs is not None:
                for ev in tmp_fan_obs.drain_events():
                    name = ev.get("name") or ""
                    if (
                        not name
                        or ev.get("ondir")
                        or not ev.get("dir_resolved")
                        or name.startswith(
                            ("mandala-run-tmp-", "mandala-readset-", "mandala-egress-log-")
                        )
                    ):
                        continue
                    if (ev.get("mask", 0) & FAN_WRITE_MASK) and (
                        name not in before_tmp_names
                        or bool(ev.get("mask", 0) & FAN_CREATE)
                    ):
                        tmp_writes.add(f"/tmp/{name}")
            if tmp_writes:
                ws_writes = tuple(sorted(set(ws_writes) | tmp_writes))
            return self._result(
                plan,
                exit_code,
                stdout or b"",
                stderr or b"",
                killed_by=killed_by,
                resources=self._resources_for_proc(proc),
                egress=egress,
                read_set_sha256=rs_sha256,
                read_set_count=rs_count,
                read_set_observer=rs_observer,
                read_paths=rs_paths,
                write_paths=ws_writes,
                observer_incomplete=obs_incomplete,
                incomplete_reasons=incomplete_reasons,
            )
        finally:
            if trace_path is not None:
                trace_path.unlink(missing_ok=True)
            if fan_obs is not None:
                if fan_obs_cached and ro_cache is not None:
                    ro_cache.release(
                        fan_obs,
                        reusable=(plan.get("rw") is False and not obs_incomplete and not ws_writes),
                    )
                else:
                    fan_obs.close()
            if tmp_fan_obs is not None:
                tmp_fan_obs.close()
            if run_tmpdir is not None:
                shutil.rmtree(run_tmpdir, ignore_errors=True)


class LandlockRunner(SandboxRunner):
    """Adapter for invoking a Landlock ABI 8 runner (`landlock-wm-v1`)."""

    def __init__(self, runner_path: str, sandbox_class: str = "landlock"):
        super().__init__(runner_path, sandbox_class=sandbox_class)


_STAT_DIGEST_CACHE_MAX_ENTRIES = 256


def _digest_cache_path() -> Path | None:
    if (os.environ.get("MANDALA_NO_DIGEST_CACHE") or "").strip().lower() in ("1", "true", "yes"):
        return None
    explicit = (os.environ.get("MANDALA_DIGEST_CACHE_PATH") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".cache" / "mandala" / "provenance-digest-cache.json"


def stat_cached_sha256_file(path: str | Path, *, digest_fn=None) -> str:
    """Return `sha256:<hex>` validated against (dev, ino, size, mtime_ns, ctime_ns).

    Any content edit, permission change, or timestamp mutation changes `ctime_ns`/stat
    and immediately forces a fresh SHA-256 recomputation.
    """
    p = Path(path).expanduser()
    resolved = str(p.resolve())
    st = os.stat(resolved)
    stat_sig = [int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns), int(st.st_ctime_ns)]

    cache_p = _digest_cache_path()
    cache_data: dict = {}
    if cache_p is not None:
        try:
            if cache_p.is_file():
                loaded = json.loads(cache_p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cache_data = loaded
                    ent = cache_data.get(resolved)
                    if (
                        isinstance(ent, dict)
                        and ent.get("stat") == stat_sig
                        and isinstance(ent.get("sha256"), str)
                        and ent["sha256"].startswith("sha256:")
                        and len(ent["sha256"]) == 71
                    ):
                        return ent["sha256"]
        except Exception:
            cache_data = {}

    if digest_fn is not None:
        digest = digest_fn(resolved)
    else:
        h = hashlib.sha256()
        with open(resolved, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        digest = f"sha256:{h.hexdigest()}"

    if cache_p is not None:
        try:
            cache_p.parent.mkdir(parents=True, exist_ok=True)
            cache_data[resolved] = {"stat": stat_sig, "sha256": digest, "ts": int(time.time())}
            if len(cache_data) > _STAT_DIGEST_CACHE_MAX_ENTRIES:
                ordered = sorted(
                    cache_data.items(),
                    key=lambda kv: int((kv[1] or {}).get("ts") or 0) if isinstance(kv[1], dict) else 0,
                )
                cache_data = dict(ordered[-_STAT_DIGEST_CACHE_MAX_ENTRIES:])
            tmp = cache_p.with_suffix(cache_p.suffix + f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(cache_data, separators=(",", ":")), encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, cache_p)
        except Exception:
            pass
    return digest


class FirecrackerSnapRunner(SandboxRunner):
    """Jasmine-inspired Firecracker snapshot microVM runner (`microvm-fc`).

    Stays unqualified (failing closed) unless the wrapper digest matches
    `PROFILE_WRAPPER_FC_SHA256`, `firecracker` + `jq` match reviewed binaries,
    and all 4 VM snapshot artifacts match `expected_image_digests`.
    """

    def __init__(
        self,
        runner_path: str,
        snapshot_dir: str | Path | None = None,
        expected_image_digests: dict[str, str] | None = None,
        expected_firecracker_sha256: str | None = None,
        sandbox_class: str | None = "microvm-fc",
        cpuset: str | None = None,
        smt_isolated: bool = False,
    ):
        if cpuset is not None:
            cpuset = str(cpuset).strip()
            if not cpuset or not _CPUSET_RE.fullmatch(cpuset):
                raise RunnerProfileError(
                    f"invalid Firecracker cpuset specification: {cpuset!r}",
                    code="invalid_cpuset",
                    expected="numeric CPU list/range such as '2-3' or '4,5'",
                    found=cpuset,
                    action="supply a valid Linux cpuset mask for isolated microVM execution",
                )
        if not isinstance(smt_isolated, bool):
            raise RunnerProfileError(
                "smt_isolated must be a boolean",
                code="invalid_smt_isolated",
                expected="bool",
                found=type(smt_isolated).__name__,
            )
        self._cpuset = cpuset
        self._smt_isolated = smt_isolated
        super().__init__(runner_path, sandbox_class=sandbox_class)
        self._fc_snapshot_dir = (
            str(Path(snapshot_dir).expanduser()) if snapshot_dir else os.environ.get("MANDALA_FC_SNAPSHOT_DIR")
        )
        self._expected_image_digests = dict(expected_image_digests) if expected_image_digests else None
        self._expected_firecracker_sha256 = expected_firecracker_sha256
        self._fc_bin: str | None = None
        self._digest_cache: dict[str, tuple[tuple[int, int, int, int, int], str]] = {}
        self._fc_api_exec_mod = None

        if (
            self.profile_status == "unqualified"
            and self.runner_digest == PROFILE_WRAPPER_FC_SHA256
            and self._fc_ready()
        ):
            if self.adapter_id not in (None, "microvm-fc"):
                raise RunnerProfileError(
                    "runner class hint contradicts the reviewed microvm-fc wrapper; refusing",
                    code="runner_class_hint_conflict",
                    expected="microvm-fc-compatible selection or no hint",
                    found=self.adapter_id,
                    action="remove the conflicting class hint or select the reviewed microvm-fc wrapper",
                )
            self.profile_id = PROFILE_ID_FC
            self.profile_status = "locally_qualified"
            self.sandbox_class = "microvm-fc"
            self._observed_adapter_id = self.adapter_id
            self._observed_class = self.sandbox_class
            self._observed_profile_id = self.profile_id
            self._observed_profile_status = self.profile_status

    def _resolve_fc_bin(self) -> str | None:
        candidate = os.environ.get("MANDALA_FC_BIN") or shutil.which("firecracker")
        if not candidate:
            return None
        path = Path(candidate)
        if not path.is_file() or not os.access(path, os.X_OK):
            return None
        return str(path.resolve())

    def _digest_stat_cached(self, path: str) -> str:
        st = os.stat(path)
        key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        cached = self._digest_cache.get(path)
        if cached is not None and cached[0] == key:
            return cached[1]
        digest = stat_cached_sha256_file(path, digest_fn=self._digest)
        self._digest_cache[path] = (key, digest)
        return digest

    def _vm_image_digests(self) -> dict[str, str] | None:
        if not self._fc_snapshot_dir or not self._expected_image_digests:
            return None
        if set(self._expected_image_digests) != set(FC_REQUIRED_ARTIFACTS):
            return None
        root = Path(self._fc_snapshot_dir)
        if not root.is_dir():
            return None
        observed = {}
        for name in FC_REQUIRED_ARTIFACTS:
            artifact = root / name
            try:
                if not artifact.is_file():
                    return None
                observed[name] = self._digest_stat_cached(str(artifact))
            except OSError:
                return None
        return observed

    def _fc_ready(self) -> bool:
        fc_bin = self._resolve_fc_bin()
        if not fc_bin:
            return False
        if self._expected_firecracker_sha256:
            try:
                if self._digest_stat_cached(fc_bin) != self._expected_firecracker_sha256:
                    return False
            except OSError:
                return False
        self._fc_bin = fc_bin
        jq_path = shutil.which("jq")
        if not jq_path:
            return False
        try:
            if not self._dep_digest_allowed("jq", self._digest_stat_cached(jq_path), PROFILE_JQ_SHA256):
                return False
        except OSError:
            return False
        observed = self._vm_image_digests()
        return observed is not None and observed == self._expected_image_digests

    def side_channel_posture(self) -> dict | None:
        if self._cpuset is None and not self._smt_isolated:
            return None
        return {
            "cpuset": self._cpuset,
            "smt_isolated": self._smt_isolated,
        }

    def vm_image_metadata(self) -> dict | None:
        observed = self._vm_image_digests()
        if observed is None:
            return None
        meta = {
            "snapshot_dir_name": Path(self._fc_snapshot_dir).name if self._fc_snapshot_dir else "unknown",
            "artifacts": observed,
        }
        if self._fc_snapshot_dir:
            tc_path = Path(self._fc_snapshot_dir) / "toolchain.ext4"
            if tc_path.is_file():
                try:
                    meta["toolchain_ro_sha256"] = self._digest_stat_cached(str(tc_path))
                except OSError:
                    pass
        posture = self.side_channel_posture()
        if posture is not None:
            meta["side_channel_posture"] = posture
        return meta

    def _require_profile(self) -> None:
        super()._require_profile()
        if self.profile_id != PROFILE_ID_FC:
            return
        fc_bin = self._resolve_fc_bin()
        if not fc_bin:
            raise RunnerProfileError(
                "runner dependency identity mismatch: firecracker",
                code="runner_dependency_mismatch",
                expected=self._expected_firecracker_sha256 or "firecracker executable",
                found="missing",
                action="install a reviewed firecracker binary and retry",
            )
        if self._expected_firecracker_sha256:
            fc_digest = self._digest(fc_bin)
            if fc_digest != self._expected_firecracker_sha256:
                raise RunnerProfileError(
                    "runner dependency identity mismatch: firecracker",
                    code="runner_dependency_mismatch",
                    expected=self._expected_firecracker_sha256,
                    found=fc_digest,
                    action="install the reviewed firecracker binary and retry",
                )
        observed = self._vm_image_digests()
        if observed is None or observed != self._expected_image_digests:
            raise RunnerProfileError(
                "firecracker VM snapshot artifact identity mismatch",
                code="vm_snapshot_mismatch",
                expected=self._expected_image_digests,
                found=observed,
                action="restore reviewed kernel.bin/rootfs.ext4/mem.snap/vmstate.snap artifacts",
            )

    def profile_for(self, slot: dict, payload_ref: str) -> dict:
        plan = parse_payload(payload_ref)
        if slot.get("workspace"):
            plan["workspace"] = slot["workspace"]
        invocation = {
            "argv": self._argv(plan)[1:],
            "vm_image": self._vm_image_digests() or {},
        }
        posture = self.side_channel_posture()
        if posture is not None:
            invocation["side_channel_posture"] = posture
        return {
            "profile_id": self.profile_id,
            "executable_digest": self.runner_digest,
            "invocation_digest": sha256_prefixed(canonical_bytes(invocation)),
        }

    def _popen(self, slot: dict, plan: dict, env: dict | None = None):
        fc_env = dict(os.environ if env is None else env)
        if self._fc_snapshot_dir:
            fc_env["MANDALA_FC_SNAPSHOT_DIR"] = self._fc_snapshot_dir
        if self._fc_bin:
            fc_env["MANDALA_FC_BIN"] = self._fc_bin
        if self._cpuset:
            fc_env["MANDALA_FC_CPUSET"] = self._cpuset
        if self._smt_isolated:
            fc_env["MANDALA_FC_SMT_ISOLATED"] = "1"
        return super()._popen(slot, plan, env=fc_env)

    @staticmethod
    def _is_elf(path: str | None) -> bool:
        if not path:
            return False
        try:
            with open(path, "rb") as f:
                return f.read(4) == b"\x7fELF"
        except OSError:
            return False

    def _load_verified_fc_api_exec(self):
        api_path = Path(self.runner_path).resolve().parent / "mandala-fc-api-exec.py"
        if not api_path.is_file():
            return None
        digest = self._digest_stat_cached(str(api_path))
        if digest != PROFILE_FC_API_EXEC_SHA256:
            raise RunnerProfileError(
                "runner dependency identity mismatch: mandala-fc-api-exec.py",
                code="runner_dependency_mismatch",
                expected=PROFILE_FC_API_EXEC_SHA256,
                found=digest,
                action="restore the reviewed mandala-fc-api-exec.py sidecar and retry",
            )
        if self._fc_api_exec_mod is None:
            import importlib.util  # noqa: PLC0415

            spec = importlib.util.spec_from_file_location("_mandala_fc_api_exec", str(api_path))
            if spec is None or spec.loader is None:
                return None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self._fc_api_exec_mod = mod
        return self._fc_api_exec_mod

    def _verify_vsock_egress_proxy(self) -> None:
        gate_root = Path(self.runner_path).resolve().parents[2]
        vsock_proxy = gate_root / "tools" / "mandala-vsock-egress-proxy.py"
        if not vsock_proxy.is_file():
            raise RunnerProfileError(
                "runner dependency identity mismatch: mandala-vsock-egress-proxy.py",
                code="runner_dependency_mismatch",
                expected=PROFILE_VSOCK_EGRESS_PROXY_SHA256,
                found="missing",
                action="restore the reviewed mandala-vsock-egress-proxy.py sidecar and retry",
            )
        digest = self._digest_stat_cached(str(vsock_proxy))
        if digest != PROFILE_VSOCK_EGRESS_PROXY_SHA256:
            raise RunnerProfileError(
                "runner dependency identity mismatch: mandala-vsock-egress-proxy.py",
                code="runner_dependency_mismatch",
                expected=PROFILE_VSOCK_EGRESS_PROXY_SHA256,
                found=digest,
                action="restore the reviewed mandala-vsock-egress-proxy.py sidecar and retry",
            )
        core_proxy = gate_root / "tools" / "mandala-egress-proxy.py"
        expected_core = PROFILE_EGRESS_SIDECAR_SHA256["mandala-egress-proxy.py"]
        if not core_proxy.is_file() or self._digest_stat_cached(str(core_proxy)) != expected_core:
            raise RunnerProfileError(
                "runner dependency identity mismatch: mandala-egress-proxy.py",
                code="runner_dependency_mismatch",
                expected=expected_core,
                found=self._digest_stat_cached(str(core_proxy)) if core_proxy.is_file() else "missing",
                action="restore the reviewed mandala-egress-proxy.py sidecar and retry",
            )

    def run(self, slot: dict, payload_ref: str, on_spawn=None) -> ExecResult:
        self._require_profile()
        if (
            self.profile_id == PROFILE_ID_FC
            and self._fc_snapshot_dir
            and self._is_elf(self._fc_bin)
            and os.environ.get("MANDALA_FC_EXEC_MODE", "auto") in ("auto", "api-serial")
        ):
            mod = self._load_verified_fc_api_exec()
            if mod is not None:
                plan = parse_payload(payload_ref)
                if slot.get("workspace"):
                    plan["workspace"] = slot["workspace"]
                snap_root = Path(self._fc_snapshot_dir)
                ws_raw = plan.get("workspace")
                ws_path = Path(ws_raw) if isinstance(ws_raw, str) and ws_raw.strip() else None

                egress_allow: list[str] | None = None
                egress_log_dir: Path | None = None
                egress_log_path: Path | None = None
                if plan.get("net"):
                    declared = list(plan.get("declared") or [])
                    if not declared:
                        return self._result(
                            plan,
                            64,
                            b"",
                            b"firecracker-snap-v1: net requested without a declared egress allowlist\n",
                            egress=[
                                {
                                    "destination": "*",
                                    "bytes": 0,
                                    "allowed": False,
                                    "enforced": True,
                                    "enforcer": "vsock-proxy-allowlist",
                                    "denied_reason": "empty-allowlist",
                                }
                            ],
                        )
                    self._verify_vsock_egress_proxy()
                    egress_allow = declared
                    egress_log_dir = Path(tempfile.mkdtemp(prefix="mandala-vsock-egress-log-"))
                    egress_log_path = egress_log_dir / "egress.jsonl"
                try:
                    rc, out = mod.exec_in_snapshot(
                        fc_bin=str(self._fc_bin),
                        vmstate=snap_root / "vmstate.snap",
                        mem_snap=snap_root / "mem.snap",
                        program=str(plan["program"]),
                        args=[str(a) for a in (plan.get("args") or [])],
                        cpuset=self._cpuset,
                        timeout_s=float(self._wall_seconds(slot) + 10),
                        on_spawn=on_spawn,
                        workspace=ws_path,
                        rw=bool(plan.get("rw", True)),
                        egress_allow=egress_allow,
                        egress_log=egress_log_path,
                    )
                    egress = None
                    if egress_log_path is not None:
                        egress = _egress_outcomes_from_log(
                            plan,
                            egress_log_path,
                            enforcer="vsock-proxy-allowlist",
                        )
                        if any(entry.get("evidence_error") for entry in (egress or [])):
                            rc = 125
                    return self._result(plan, rc, out, b"", egress=egress)
                except TimeoutError:
                    egress = None
                    if egress_log_path is not None:
                        egress = _egress_outcomes_from_log(
                            plan,
                            egress_log_path,
                            enforcer="vsock-proxy-allowlist",
                        )
                    return self._result(plan, 137, b"", b"", killed_by="wall", egress=egress)
                finally:
                    if egress_log_dir is not None:
                        shutil.rmtree(egress_log_dir, ignore_errors=True)
        return super().run(slot, payload_ref, on_spawn=on_spawn)


class SliceRunner(SandboxRunner):
    """SandboxRunner under a systemd user service with cgroup quotas (G2).

    `MemoryMax` overruns become `Result=oom-kill`, `RuntimeMaxSec` overruns
    `Result=timeout`; both map to a quota kill. CPUQuota is a rate throttle,
    not a kill (documented behavior).
    """

    sandbox_class = "unknown"
    _communicate_timeout_pad: int = 15

    def __init__(self, runner_path: str, cpu_percent: int | None = None, sandbox_class: str | None = None):
        super().__init__(runner_path, sandbox_class=sandbox_class)
        self.cpu_percent = cpu_percent

    def _resources_for_proc(self, proc) -> dict | None:
        return {
            "cpu_ms": 0,
            "mem_peak_mb": getattr(proc, "mem_peak_mb", 0),
            "disk_peak_mb": 0,
        }

    def _popen(
        self,
        slot: dict,
        plan: dict,
        env: dict | None = None,
        argv_override: list[str] | None = None,
    ):
        unit = f"mandala-{slot['slot_id']}-{uuid.uuid4().hex[:6]}"
        quotas = slot["quotas"]
        cpu = self.cpu_percent or CPU_QUOTA_PERCENT.get(slot.get("slot_class", "small"), 100)
        extra_env = []
        if self.profile_id == PROFILE_ID_EGRESS and env and "MANDALA_EGRESS_LOG" in env:
            # A transient service gets the manager's environment, not that of
            # its systemd-run client. Forward only this per-run evidence path.
            extra_env.append(f"--setenv=MANDALA_EGRESS_LOG={env['MANDALA_EGRESS_LOG']}")
        if env and "TMPDIR" in env:
            extra_env.append(f"--setenv=TMPDIR={env['TMPDIR']}")
        argv = [
            "systemd-run",
            "--user",
            "--unit",
            unit,
            "--wait",
            "--pipe",
            "--quiet",
            "-p",
            f"MemoryMax={max(int(quotas.get('mem_mb', 1024)), 16)}M",
            "-p",
            "MemorySwapMax=0",
            "-p",
            f"CPUQuota={cpu}%",
            "-p",
            f"RuntimeMaxSec={self._wall_seconds(slot)}s",
            "-p",
            "TimeoutStopSec=5s",
            *extra_env,
            *(argv_override if argv_override is not None else self._argv(plan)),
        ]
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
            start_new_session=True,
            env=env,
        )
        proc.unit = unit
        return proc

    def _terminate(self, proc) -> None:
        try:
            subprocess.run(
                ["systemctl", "--user", "kill", "--kill-whom=all", "-s", "SIGKILL", proc.unit],
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    def _inspect_kill(self, slot: dict, proc) -> str | None:
        show_stdout = ""
        try:
            show = subprocess.run(
                ["systemctl", "--user", "show", proc.unit, "-p", "Result", "-p", "MemoryPeak", "--value"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            show_stdout = show.stdout
        except (OSError, subprocess.TimeoutExpired):
            show_stdout = ""
        try:
            subprocess.run(["systemctl", "--user", "reset-failed", proc.unit], capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
        lines = [line.strip() for line in show_stdout.splitlines() if line.strip()]
        result = lines[0] if lines else ""
        if len(lines) > 1 and lines[1].isdigit():
            bytes_peak = int(lines[1])
            proc.mem_peak_mb = bytes_peak // (1024 * 1024)
        if result == "oom-kill":
            return "memory_max"
        if result == "timeout":
            return "wall"
        return None


def build_runner(runner_path: str | None, slice_mode: bool = False, sandbox_class: str | None = None):
    profile_names = (
        "WM_GATELITE_PROFILE", "WM_GATELITE_RUNNER_PROFILE",
        "GATE_LITE_RUNNER_PROFILE", "WM_MESH_PROFILE",
    )
    reviewed_profiles = (
        PROFILE_ID, "bwrap-v1",
        PROFILE_ID_EGRESS, "bwrap-egress-v1",
        PROFILE_ID_LANDLOCK, "landlock-wm-v1",
        PROFILE_ID_LANDLOCK_DIRECT, "landlock-wm-direct-v1",
        PROFILE_ID_BWRAP_LANDLOCK, "bwrap-landlock-v1",
        PROFILE_ID_FC, "firecracker-snap-v1",
    )
    mesh_request = next((
        (name, os.environ[name]) for name in ("WM_MESH_PORT", "WM_MESH_ALLOW_REMOTE")
        if os.environ.get(name)
    ), None)
    for name in profile_names:
        requested_profile = os.environ.get(name)
        if requested_profile and requested_profile not in reviewed_profiles:
            raise RunnerProfileError(
                "requested runner profile has no executable reviewed adapter",
                expected=[
                    PROFILE_ID,
                    PROFILE_ID_EGRESS,
                    PROFILE_ID_LANDLOCK,
                    PROFILE_ID_LANDLOCK_DIRECT,
                    PROFILE_ID_BWRAP_LANDLOCK,
                    PROFILE_ID_FC,
                ],
                found=requested_profile,
                action="select a reviewed runner profile or omit the profile request",
            )
    if mesh_request:
        name, value = mesh_request
        raise RunnerProfileError(
            "requested mesh settings have no executable reviewed adapter",
            expected=[
                PROFILE_ID,
                PROFILE_ID_EGRESS,
                PROFILE_ID_LANDLOCK,
                PROFILE_ID_LANDLOCK_DIRECT,
                PROFILE_ID_BWRAP_LANDLOCK,
                PROFILE_ID_FC,
            ],
            found=f"{name}={value}",
            action="remove mesh settings until a reviewed mesh adapter is available",
        )
    if not runner_path:
        return None
    runner_name = Path(runner_path).name
    cls = sandbox_class or os.environ.get("WM_MANDALA_SANDBOX_CLASS") or os.environ.get("WM_SANDBOX_CLASS")
    if cls is None:
        if "bwrap-landlock" in runner_name:
            cls = "bwrap-landlock"
        elif "firecracker" in runner_name:
            cls = "microvm-fc"
        elif "landrun" in runner_name or "landlock" in runner_name or "wm-sandbox" in runner_name:
            cls = "landlock"
    if slice_mode:
        return SliceRunner(runner_path, sandbox_class=cls)
    if cls == "microvm-fc":
        return FirecrackerSnapRunner(runner_path, sandbox_class=cls)
    if cls in ("landlock", "landlock-v5"):
        return LandlockRunner(runner_path, sandbox_class=cls)
    return SandboxRunner(runner_path, sandbox_class=cls)


class Orchestrator:
    def __init__(
        self,
        state_dir,
        gate_id: str = "gate-lite-1",
        gate_key=None,
        gate_did: str | None = None,
        runner=None,
        gnosis_path: str | Path | None = None,
        kekkai_sock_path: str | Path | None = None,
        kekkai_stats_path: str | Path | None = None,
        karma_quarantine_enabled: bool | None = None,
        karma_quarantine_cooldown_s: float = 300.0,
    ):
        if RECEIPT_IMPORT_ERROR is not None:
            raise PreflightError(
                "dependency_missing", "continuity-receipt runtime is unavailable",
                expected=f"continuity-receipt=={RECEIPT_PACKAGE_VERSION}", found="missing",
                action="install gate-lite with its pinned dependencies",
            ) from RECEIPT_IMPORT_ERROR
        try:
            receipt_version = importlib.metadata.version("continuity-receipt")
        except importlib.metadata.PackageNotFoundError as exc:
            raise PreflightError(
                "dependency_missing", "continuity-receipt is not installed",
                expected=f"continuity-receipt=={RECEIPT_PACKAGE_VERSION}", found="missing",
                action="install gate-lite with its pinned dependencies",
            ) from exc
        if receipt_version != RECEIPT_PACKAGE_VERSION:
            raise PreflightError(
                "dependency_version_mismatch",
                f"gate-lite emits Continuity Receipt {RECEIPT_SPEC}; expected "
                f"continuity-receipt=={RECEIPT_PACKAGE_VERSION}, found {receipt_version}",
                expected=f"continuity-receipt=={RECEIPT_PACKAGE_VERSION}", found=receipt_version,
                action="install continuity-receipt==0.5.0",
            )
        if RECEIPT_RUNTIME_VERSION != receipt_version:
            raise PreflightError(
                "dependency_runtime_mismatch",
                f"imported continuity-receipt version {RECEIPT_RUNTIME_VERSION} "
                f"does not match installed distribution {receipt_version}",
                expected=f"continuity-receipt=={RECEIPT_PACKAGE_VERSION}",
                found=RECEIPT_RUNTIME_VERSION,
                action="remove shadowed receipt modules and reinstall continuity-receipt==0.5.0",
            )
        if RECEIPT_SPEC not in records.SUPPORTED_SPECS:
            raise PreflightError(
                "dependency_spec_unsupported",
                f"imported continuity-receipt {RECEIPT_RUNTIME_VERSION} does not support "
                f"gate-lite's pinned spec {RECEIPT_SPEC}",
                expected=RECEIPT_SPEC, found=list(records.SUPPORTED_SPECS),
                action="install the published receipt runtime that supports continuity-receipt/0.5",
            )
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.receipts_dir = self.state_dir / "receipts"
        self.receipts_dir.mkdir(exist_ok=True)
        self.runs_dir = self.state_dir / "runs"
        self.runs_dir.mkdir(exist_ok=True)
        self.kills_dir = self.state_dir / "kills"
        self.kills_dir.mkdir(exist_ok=True)
        self.workspaces_dir = self.state_dir / "workspaces"
        self.workspaces_dir.mkdir(exist_ok=True)
        self.snapshots_dir = self.state_dir / "snapshots"
        self.snapshots_dir.mkdir(exist_ok=True)
        self.quarantine_dir = self.state_dir / "quarantine"
        self.quarantine_dir.mkdir(exist_ok=True)
        self.registry = Registry(self.state_dir / "registry.db")

        key_path = self.state_dir / "gate.key"
        if gate_key is None and key_path.exists():
            gate_key = keys.private_from_raw(key_path.read_bytes())
            os.chmod(key_path, 0o600)
        if gate_key is None:
            gate_did, gate_key = keys.generate()
            key_path.write_bytes(keys.private_raw(gate_key))
            os.chmod(key_path, 0o600)
        if gate_did is None:
            gate_did = keys.pubkey_to_did_key(gate_key.public_key())

        self.gate_id = gate_id
        self.gate_did = gate_did
        self.gate_key = gate_key
        self.runner = runner or StubRunner()
        self.policy_version = POLICY_VERSION
        self._chains: dict[str, TaskChain] = {}
        self._last_exec: dict[str, ExecResult] = {}
        self._exec_lock = threading.Lock()
        self._active_runs_by_tenant: dict[str, dict[str, list[bool]]] = {}
        self.gnosis = GnosisTelemetry(
            self.state_dir / "gnosis_gate.json",
            gate_id=self.gate_id,
            gate_did=self.gate_did,
            policy_version=self.policy_version,
            receipt_spec=RECEIPT_SPEC,
            mirror_path=gnosis_path,
        )
        self._kekkai_sock_path = Path(kekkai_sock_path) if kekkai_sock_path is not None else None
        self.kekkai_stats = KekkaiStatsMirror(
            kekkai_stats_path
            if kekkai_stats_path is not None
            else (os.environ.get("MANDALA_KEKKAI_STATS_PATH") or None)
        )
        self.karma_quarantine_enabled = (
            bool(karma_quarantine_enabled)
            if karma_quarantine_enabled is not None
            else (os.environ.get("WM_KARMA_QUARANTINE", "").strip().lower() in ("1", "true", "yes", "on"))
        )
        self.karma_quarantine_cooldown_s = max(0.0, float(karma_quarantine_cooldown_s))

    def _slot_counts(self) -> dict[str, int]:
        counts = {
            "total": 0,
            "placed": 0,
            "active": 0,
            "frozen": 0,
            "terminated": 0,
            "expired": 0,
            "denied": 0,
            "receipt_incomplete": 0,
        }
        for s in self.registry.all_slots():
            counts["total"] += 1
            st = str(s.get("state") or "")
            if st in counts:
                counts[st] += 1
        return counts

    def gnosis_snapshot(self, *, flush: bool = False) -> dict:
        if flush:
            return self.gnosis.flush(runner=self.runner, slot_counts=self._slot_counts())
        return self.gnosis.snapshot(runner=self.runner, slot_counts=self._slot_counts())

    @staticmethod
    def _karma_quarantine_key(tenant_id: str, slot_id: str | None = None) -> str:
        return f"slot:{tenant_id}:{slot_id}" if slot_id else f"tenant:{tenant_id}"

    def _active_karma_quarantine(self, key: str) -> dict | None:
        rec = self.registry.recall(f"karma_quarantine:{key}")
        if not isinstance(rec, dict) or not rec.get("active"):
            return None
        exp = rec.get("expires_at_ms")
        if exp is not None and int(time.time() * 1000) >= int(exp):
            self.registry.remember(
                f"karma_quarantine:{key}",
                {"active": False, "expired_at_ms": int(time.time() * 1000)},
            )
            self.gnosis.clear_quarantine((key,), runner=self.runner, slot_counts=self._slot_counts())
            return None
        return rec

    def reset_karma_quarantine(self, tenant_id: str, slot_id: str | None = None) -> dict:
        """Clear active karmic circuit-breaker quarantine for a tenant (and optional slot)."""
        keys = [self._karma_quarantine_key(tenant_id)]
        if slot_id is not None:
            keys.append(self._karma_quarantine_key(tenant_id, slot_id))
        now_ms = int(time.time() * 1000)
        for qkey in keys:
            self.registry.remember(f"karma_quarantine:{qkey}", {"active": False, "reset_at_ms": now_ms})
        self.gnosis.clear_quarantine(tuple(keys), runner=self.runner, slot_counts=self._slot_counts())
        return {"reset": True, "keys": keys}

    def _enforce_karma_quarantine(
        self,
        tenant_id: str,
        slot_id: str | None = None,
        *,
        for_pass: bool = False,
    ) -> None:
        if not self.karma_quarantine_enabled or not karma_actuation_armed():
            return
        keys = [self._karma_quarantine_key(tenant_id)]
        if slot_id is not None:
            keys.insert(0, self._karma_quarantine_key(tenant_id, slot_id))
        for qkey in keys:
            rec = self._active_karma_quarantine(qkey)
            if rec is None:
                continue
            detail = f"karmic circuit-breaker quarantine active for {qkey} (debt={rec.get('debt', '0.0000')})"
            self.gnosis.record_denial(
                rule="karma_quarantine_open",
                scope=qkey,
                property_name="KarmicEffectConfinement",
                runner=self.runner,
                slot_counts=self._slot_counts(),
            )
            if for_pass:
                raise PassError("karma_quarantine_open", detail)
            raise PolicyError(
                detail,
                rule="karma_quarantine_open",
                target=qkey,
                trace_step={"type": "effect_check", "rule": "karma_quarantine_open", "target": qkey},
            )

    # -- registry helpers -------------------------------------------------
    def add_tenant(self, tenant_id: str, agents: list[str], **kwargs) -> dict:
        tenant = Tenant(tenant_id=tenant_id, agents=agents, **kwargs)
        record = dict(tenant.__dict__)
        self.registry.put_tenant(record)
        return record

    # -- run journal (operator kill seam) ---------------------------------
    def _run_path(self, slot_id: str) -> Path:
        return self.runs_dir / f"{slot_id}.json"

    def _kill_path(self, slot_id: str) -> Path:
        return self.kills_dir / f"{slot_id}.json"

    def _journal_run(
        self, slot_id: str, pid: int, pgid: int, unit: str | None, run_generation: int
    ) -> None:
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._run_path(slot_id).write_text(
            json.dumps(
                {
                    "slot_id": slot_id,
                    "pid": pid,
                    "pgid": pgid,
                    "unit": unit,
                    "run_generation": run_generation,
                    "started_at_ms": int(time.time() * 1000),
                }
            ),
            encoding="utf-8",
        )

    def active_run(self, slot_id: str) -> dict | None:
        path = self._run_path(slot_id)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def _consume_kill_request(self, slot_id: str) -> dict | None:
        path = self._kill_path(slot_id)
        if not path.exists():
            return None
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            request = {}
        path.unlink(missing_ok=True)
        return request

    def _write_kill_request(
        self, slot_id: str, signal_name: str, run_generation: int | None
    ) -> dict:
        """Bind an operator kill request to a specific run generation.

        The generation binding is what stops a late start from consuming an
        old request (gate-lite issue #1): `exec_` only honors a request whose
        generation matches the run it just started.
        """
        request = {
            "slot_id": slot_id,
            "signal": signal_name,
            "run_generation": run_generation,
            "requested_at_ms": int(time.time() * 1000),
            "requested_by": "operator",
        }
        self.kills_dir.mkdir(parents=True, exist_ok=True)
        self._kill_path(slot_id).write_text(json.dumps(request), encoding="utf-8")
        return request

    def _terminal_kill_result(self, slot: dict) -> dict:
        receipt = self._last_receipt(slot, "task.termination")
        return {
            "slot_id": slot["slot_id"],
            "state": slot["state"],
            "kill_signal": "operator"
            if receipt and receipt.get("body", {}).get("kill_signal")
            else None,
            "receipt_id": receipt.get("receipt_id") if receipt else None,
            "exec_active": False,
        }

    def _kill_live_run(
        self, slot_id: str, run: dict, signal_name: str, wait_s: float
    ) -> dict:
        """Signal a live run and wait for its terminal receipt.

        The request stays on disk if the run does not finish within `wait_s`
        (bound to the run generation) so `exec_` consumes it when the run
        ends — a kill never seals a run that is still in flight.
        """
        generation = run.get("run_generation")
        self._write_kill_request(slot_id, signal_name, generation)
        self._signal_run(run, signal_name)

        def finished():
            fresh = self.registry.get_slot(slot_id)
            if fresh and fresh["state"] == "terminated":
                receipt = self._last_receipt(fresh, "task.termination")
                return {
                    "slot_id": slot_id,
                    "state": "terminated",
                    "kill_signal": "operator",
                    "receipt_id": receipt.get("receipt_id") if receipt else None,
                    "exec_active": True,
                }
            return None

        total_deadline = time.time() + wait_s
        grace_deadline = time.time() + min(1.0, max(wait_s, 0.0))
        result = None
        while time.time() < grace_deadline and result is None:
            result = finished()
            if result is None:
                time.sleep(0.05)
        if result is None:
            self._signal_run(run, "SIGKILL")
            while time.time() < total_deadline and result is None:
                result = finished()
                if result is None:
                    time.sleep(0.05)
        if result is not None:
            return result
        return {
            "slot_id": slot_id,
            "state": (self.registry.get_slot(slot_id) or {}).get("state", "unknown"),
            "outcome": "deferred",
            "kill_signal": "operator",
            "receipt_id": None,
            "exec_active": True,
            "hint": "run did not reach a terminal receipt within wait_s; the kill request is bound to the run generation and will be consumed when the run ends",
        }

    @staticmethod
    def _pid_alive(pid: int | None) -> bool:
        if not pid:
            return False
        try:
            os.kill(int(pid), 0)
            return True
        except (ProcessLookupError, PermissionError, ValueError, TypeError):
            return False

    def _signal_run(self, run: dict, signal_name: str) -> None:
        """Use systemd when available; fall back to the journaled POSIX group.

        macOS has no `systemctl`, and containers can have a systemctl client
        that cannot reach a user session (or raises on the call). In either
        case the run's recorded process group remains the termination target.
        """
        unit = run.get("unit")
        if unit and shutil.which("systemctl"):
            try:
                completed = subprocess.run(
                    ["systemctl", "--user", "kill", "--kill-whom=all", "-s", signal_name, unit],
                    capture_output=True,
                    timeout=10,
                )
                if completed.returncode == 0:
                    return
            except (OSError, subprocess.TimeoutExpired):
                pass
        sig = getattr(signal_mod, signal_name)
        pgid, pid = run.get("pgid"), run.get("pid")
        try:
            if pgid:
                os.killpg(int(pgid), sig)
            elif pid:
                os.kill(int(pid), sig)
        except (ProcessLookupError, PermissionError, ValueError, TypeError):
            pass

    # -- receipt emission -------------------------------------------------
    def _chain(self, slot: dict) -> TaskChain:
        chain = self._chains.get(slot["slot_id"])
        if chain is not None:
            return chain
        task_id = slot.get("task_id")
        if task_id:
            path = self.receipts_dir / f"{task_id}.json"
            if path.exists():
                bundle = json.loads(path.read_text(encoding="utf-8"))
                # Preserve the stored bundle's spec so resumed chains stay
                # homogeneous (0.1-era bundles keep appending 0.1 receipts).
                chain = TaskChain(task_id=task_id, spec=bundle.get("spec"))
                chain.receipts = bundle.get("receipts", [])
                self._chains[slot["slot_id"]] = chain
                return chain
        chain = TaskChain(task_id=task_id, spec=RECEIPT_SPEC)
        self._chains[slot["slot_id"]] = chain
        return chain

    def _emit(self, slot: dict, record_type: str, body: dict) -> dict:
        chain = self._chain(slot)
        receipt = chain.add(record_type, "gate", self.gate_did, self.gate_key, body)
        bundle = chain.bundle()
        if chain.receipts and bundle.get("spec") in (
            "continuity-receipt/0.5",
            "continuity-receipt/0.6",
        ):
            last = chain.receipts[-1]
            bundle["chain_head"] = {
                "seq": last["seq"],
                "receipt_id": last["receipt_id"],
                "digest": receipt_digest(last),
            }
        path = self.receipts_dir / f"{chain.task_id}.json"
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(
                json.dumps(bundle, indent=2, sort_keys=False) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp, path)
        except OSError as exc:
            chain.receipts.pop()
            raise EmitterError(f"receipt emitter unavailable: {exc}") from exc
        return receipt

    def _state_commitment(self) -> dict:
        """Commitment over the orchestrator registry state (0.5 §state.commitment).

        The count and head digest are taken from the same `Registry.reload()`
        snapshot a verifier can recompute from the state directory; the digest
        is never taken over raw SQLite file bytes.
        """
        state = self.registry.reload()
        return {
            "state_kind": "gate-lite.registry-head",
            "scope": "gate-lite.registry",
            "count": sum(len(section) for section in state.values()),
            "head_digest": sha256_prefixed(canonical_bytes(state)),
        }

    def task_id_for(self, slot_id: str) -> str | None:
        chain = self._chains.get(slot_id)
        return chain.task_id if chain else None

    def receipt(self, task_id: str) -> dict:
        return json.loads((self.receipts_dir / f"{task_id}.json").read_text(encoding="utf-8"))

    def _last_receipt(self, slot: dict, record_type: str) -> dict | None:
        task_id = slot.get("task_id") or self.task_id_for(slot["slot_id"])
        if not task_id:
            return None
        path = self.receipts_dir / f"{task_id}.json"
        if not path.exists():
            return None
        bundle = json.loads(path.read_text(encoding="utf-8"))
        for receipt in reversed(bundle.get("receipts", [])):
            if receipt.get("type") == record_type:
                return receipt
        return None

    def _termination_body(
        self,
        slot: dict,
        reason: str,
        kill_signal: str | None = None,
        killed_by: str | None = None,
        latency_ms: int | None = None,
    ) -> dict:
        quotas = slot.get("quotas", {})
        body = {
            "reason": reason,
            "limits_at_stop": {
                "cpu_ms": quotas.get("cpu_ms", 0),
                "wall_ms": quotas.get("wall_ms", 0),
                "spend_minor": 0,
                "currency": "USD",
            },
            "remaining": {
                "cpu_ms": 0,
                "wall_ms": max(slot.get("expires_at", now_epoch()) - now_epoch(), 0) * 1000,
                "spend_minor": 0,
                "currency": "USD",
            },
        }
        if kill_signal:
            body["kill_signal"] = kill_signal
        if killed_by:
            body["killed_by"] = killed_by
        if latency_ms is not None:
            body["operator_kill_latency_ms"] = latency_ms
        last = self._last_exec.get(slot["slot_id"])
        if last is not None:
            body["observed"] = {"exit": last.exit_code, "stdout_hash": last.stdout_hash}
        return body

    # -- lifecycle --------------------------------------------------------
    def pass_(
        self,
        tenant_id: str,
        agent_did: str,
        minutes: int = 90,
        slot_class: str = "small",
        spend_cap: dict | None = None,
        principal_id: str | None = None,
        idempotency_key: str | None = None,
        vfs: list[dict] | None = None,
        policy: dict | None = None,
        declared_effects: dict | None = None,
    ) -> dict:
        # Authorization precedes the idempotency cache: membership is checked
        # before a cached pass (and its token) can be returned. Cache keys are
        # tenant+agent scoped, and a key cannot be reused with different
        # request parameters.
        tenant = self.registry.get_tenant(tenant_id)
        if tenant is None:
            raise KeyError(f"unknown tenant {tenant_id}")
        if agent_did not in (tenant.get("agents") or []):
            raise PassError(
                "agent_not_registered",
                f"agent {agent_did} is not registered to tenant {tenant_id}",
            )
        self._enforce_karma_quarantine(tenant_id, for_pass=True)
        if slot_class not in SLOT_CLASSES:
            raise ValueError(f"unknown slot class {slot_class}")
        public_vfs = private_vfs = None
        if vfs is not None:
            public_vfs, private_vfs = validate_vfs(vfs)
        norm_policy = p_digest = None
        if policy is not None:
            norm_policy = validate_policy(policy)
            p_digest = policy_digest(norm_policy)
        norm_effects = effects_sha256 = None
        if declared_effects is not None:
            norm_effects, effects_sha256 = validate_declared_effects(declared_effects)
        request = {
            "minutes": minutes,
            "slot_class": slot_class,
            "spend_cap": spend_cap,
            "principal_id": principal_id,
        }
        if public_vfs is not None:
            request["vfs"] = public_vfs
        if p_digest is not None:
            request["policy_digest"] = p_digest
        if effects_sha256 is not None:
            request["declared_effect_sha256"] = effects_sha256
        cache_key = (
            f"pass:{tenant_id}:{agent_did}:{idempotency_key}" if idempotency_key else None
        )
        if cache_key:
            cached = self.registry.recall(cache_key)
            if cached is not None:
                if cached.get("request") != request:
                    raise ValueError("idempotency key reused with a different request")
                return cached["result"]

        quotas = dict(SLOT_CLASSES[slot_class])
        quotas["wall_ms"] = minutes * 60000
        now = now_epoch()
        expires_at = now + minutes * 60
        slot_id = "slot-" + uuid.uuid4().hex[:12]
        pass_id = "pass-" + uuid.uuid4().hex[:12]
        jti = str(records.uuid7())
        mandate_ref = sha256_prefixed(f"mandate:{pass_id}".encode())

        claims = {
            "iss": f"gate:{self.gate_id}",
            "sub": agent_did,
            "aud": GATE_CLASS,
            "mandala": {"class": GATE_CLASS, "slot_class": slot_class, "quotas": quotas},
            "budget": spend_cap or {"minor": 0, "currency": "USD"},
            "policy_version": self.policy_version,
            "exp": expires_at,
            "jti": jti,
            # S2b binding claims (2026-09-22): pass/slot identity and the
            # mandate reference, so a relying party can bind its own receipts
            # to this pass without asking the gate (offline join key).
            "pass_id": pass_id,
            "slot_id": slot_id,
            "mandate_ref": mandate_ref,
        }
        if principal_id:
            claims["principal_id"] = principal_id
        if public_vfs is not None:
            claims["vfs"] = public_vfs
        if p_digest is not None:
            claims["policy_digest"] = p_digest
        if effects_sha256 is not None:
            claims["declared_effect_sha256"] = effects_sha256
        token = issue_pass(
            self.gate_did,
            self.gate_key,
            claims,
            declared_effect_sha256=effects_sha256,
        )

        body = {
            "gate_id": self.gate_id,
            "tenant_id": tenant_id,
            "mandala_class": GATE_CLASS,
            "quotas": quotas,
            "expires_at": rfc3339(expires_at),
            "policy_version": self.policy_version,
            "mandate_ref": mandate_ref,
            "agent_id": agent_did,
            # S2b: token commitment — the join key a relying party records in
            # its own receipts (spec §4.1 `pass_token_id`).
            "pass_token_id": sha256_prefixed(token.encode("ascii")),
        }
        if spend_cap:
            body["spend_cap"] = spend_cap
        if public_vfs is not None:
            body["vfs"] = public_vfs
        if p_digest is not None:
            body["policy_digest"] = p_digest
        if effects_sha256 is not None:
            body["declared_effect_sha256"] = effects_sha256

        slot = dict(
            Slot(
                slot_id=slot_id,
                tenant_id=tenant_id,
                state="placed",
                slot_class=slot_class,
                quotas=quotas,
                created_at=now,
                expires_at=expires_at,
                pass_id=pass_id,
            ).__dict__
        )
        receipt = self._emit(slot, "session.pass.created", body)
        slot["task_id"] = self.task_id_for(slot_id)
        self.registry.put_slot(slot)
        pass_record = {
            "pass_id": pass_id,
            "slot_id": slot_id,
            "agent_id": agent_did,
            "principal_id": principal_id,
            "expires_at": expires_at,
            "spend_cap": spend_cap,
            "jti": jti,
        }
        if private_vfs is not None:
            pass_record["vfs"] = private_vfs
        if norm_policy is not None:
            pass_record["policy"] = norm_policy
        if norm_effects is not None and effects_sha256 is not None:
            pass_record["declared_effects"] = norm_effects
            pass_record["declared_effect_sha256"] = effects_sha256
        self.registry.put_pass(pass_record)
        (self.workspaces_dir / slot_id).mkdir(parents=True, exist_ok=True)
        result = {
            "pass_id": pass_id,
            "slot_id": slot_id,
            "endpoint": f"gate://{self.gate_id}/{slot_id}",
            "token": token,
            "quotas": quotas,
            "expires_at": rfc3339(expires_at),
            "receipt_id": receipt["receipt_id"],
        }
        if cache_key:
            self.registry.remember(cache_key, {"request": request, "result": result})
        self.gnosis.record_pass(runner=self.runner, slot_counts=self._slot_counts())
        return result

    def _authorized_slot(self, tenant_id: str, slot_id: str) -> dict:
        slot = self.registry.get_slot(slot_id)
        if slot is None:
            raise KeyError(f"unknown slot {slot_id}")
        if slot["tenant_id"] != tenant_id:
            raise PermissionError("cross-tenant access denied")
        return slot

    def _verify_exec_token(self, slot: dict, token: str | None, agent_id: str | None) -> dict:
        """Verify the exec token and its bindings; returns the claims.

        No side effects: consumption is a separate, explicit step
        (`_consume_exec_jti`), so idempotent-replay hits can verify without
        re-consuming and rejected attempts never burn a token.
        """
        if not token:
            raise PassError(
                "token_required",
                "exec requires a pass token bound to this agent and slot",
            )
        try:
            claims = verify_pass(token, self.gate_did)
        except ValueError as exc:
            raise PassError("token_invalid", str(exc)) from exc
        if int(claims.get("exp", 0)) < now_epoch():
            raise PassError("pass_expired", "pass token expired")
        if agent_id and claims.get("sub") != agent_id:
            raise PassError("token_subject_mismatch", "token is bound to another agent")
        if claims.get("slot_id") != slot["slot_id"] or claims.get("pass_id") != slot.get("pass_id"):
            raise PassError("token_slot_mismatch", "pass token is bound to another slot")
        pass_record = self.registry.get_pass(slot.get("pass_id") or "")
        if pass_record is None:
            raise PassError("token_invalid", "pass record not found")
        if pass_record.get("agent_id") != claims.get("sub"):
            raise PassError("token_subject_mismatch", "token subject is not the pass agent")
        expected_effect_sha = pass_record.get("declared_effect_sha256")
        if expected_effect_sha is not None and claims.get("declared_effect_sha256") != expected_effect_sha:
            raise PassError("token_invalid", "declared_effect_sha256 mismatch")
        if not claims.get("jti"):
            raise PassError("token_invalid", "pass token has no jti")
        return claims

    def _consume_exec_jti(self, claims: dict, slot_id: str) -> str:
        """Atomically consume the jti; durable replay rejection. Returns the jti."""
        jti = claims["jti"]
        if not self.registry.consume_jti(jti, slot_id):
            raise PassError("pass_replayed", "pass token was already used")
        return jti

    def _trace_guard(self, trace_path: str) -> dict:
        """Evaluate an operator-supplied agent trace and bind its bytes by hash.

        The verdict is evidence, not enforcement: it is recorded inside the
        task.execution receipt so relying parties can audit PEB-23 property
        violations without trusting a mutable log file.
        """
        path = Path(trace_path)
        digest = None
        try:
            raw = path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            data = json.loads(raw.decode("utf-8"))
            steps = data.get("steps", data.get("trace", [])) if isinstance(data, dict) else data
            result = trace_guard.guard_trace(steps)
        except Exception as exc:  # noqa: BLE001 - receipt boundary records the failure
            return {
                "ok": False,
                "error": f"trace guard could not load {path}: {exc}",
                "trace_sha256": digest,
            }
        return {
            "ok": bool(result.get("ok")),
            "violations": result.get("violations", []),
            "original_len": result.get("original_len", 0),
            "shrunk_len": result.get("shrunk_len", 0),
            "compression_x1000": (
                int(round(result["compression"] * 1000))
                if result.get("compression") is not None
                else None
            ),
            "replay_sha256": result.get("replay_sha256"),
            "trace_sha256": digest,
        }

    def _capture_git_checkpoint(self, slot_id: str, tag: str) -> dict:
        """Capture an internal bare-repo git checkpoint for Vishnu auto-rollback."""
        workspace = self.workspaces_dir / slot_id
        workspace.mkdir(parents=True, exist_ok=True)
        archive_dir = self.snapshots_dir / slot_id
        archive_dir.mkdir(parents=True, exist_ok=True)
        bare_repo = archive_dir / "workspace.git"
        if not bare_repo.exists():
            subprocess.run(
                ["git", "init", "--bare", str(bare_repo)],
                check=True,
                capture_output=True,
                text=True,
            )
        baseline_hash = tree_hash(workspace)
        with tempfile.TemporaryDirectory(prefix="mandala-git-chk-") as idx_dir:
            git_env = self._git_env(bare_repo, workspace, Path(idx_dir) / "index")
            subprocess.run(["git", "add", "-A"], env=git_env, check=True, capture_output=True, text=True)
            tree_id = subprocess.check_output(["git", "write-tree"], env=git_env, text=True).strip()
            commit_sha = subprocess.check_output(
                ["git", "commit-tree", tree_id, "-m", f"mandala checkpoint {tag}"],
                env=git_env,
                text=True,
            ).strip()
            subprocess.run(
                ["git", "update-ref", f"refs/mandala/{tag}", commit_sha],
                env=git_env,
                check=True,
                capture_output=True,
                text=True,
            )
        return {
            "repo": bare_repo,
            "commit_sha": commit_sha,
            "baseline_hash": baseline_hash,
        }

    def _vishnu_quarantine_and_restore(self, slot_id: str, generation: int, checkpoint: dict, reason: str) -> dict:
        """Quarantine dirty workspace on Metsu and deterministically restore pre-exec git baseline."""
        workspace = self.workspaces_dir / slot_id
        q_dir = self.quarantine_dir / f"{slot_id}-gen{generation}"
        if q_dir.exists():
            shutil.rmtree(q_dir)
        shutil.copytree(workspace, q_dir)
        quarantine_hash = tree_hash(q_dir)

        for entry in list(workspace.iterdir()):
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()

        bare_repo = Path(checkpoint["repo"])
        commit_sha = checkpoint["commit_sha"]
        has_entries = bool(
            subprocess.check_output(
                ["git", "ls-tree", commit_sha],
                env={"GIT_DIR": str(bare_repo)},
            ).strip()
        )
        if has_entries:
            archive_bytes = subprocess.check_output(
                ["git", "archive", "--format=tar", commit_sha],
                env={"GIT_DIR": str(bare_repo)},
            )
            with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as tar:
                _safe_extract(tar, workspace)
        restored_hash = tree_hash(workspace)
        return {
            "triggered": True,
            "reason": reason,
            "baseline_hash": checkpoint["baseline_hash"],
            "quarantine_hash": quarantine_hash,
            "quarantine_slot": q_dir.name,
            "restored_hash": restored_hash,
            "integrity_ok": restored_hash == checkpoint["baseline_hash"],
        }

    def exec_(
        self,
        tenant_id: str,
        slot_id: str,
        payload_ref: str,
        idempotency_key: str | None = None,
        token: str | None = None,
        agent_id: str | None = None,
        trace_path: str | None = None,
        auto_rollback: bool = False,
        audit_read_set: bool = False,
        declared_effects: dict | None = None,
        read_set_observer: str | None = None,
        strict_assurance: bool = False,
    ) -> dict:
        if read_set_observer is not None:
            obs_req = str(read_set_observer).strip()
            if obs_req not in ("none", "ptrace-strace", "fanotify-fid", "ebpf-tetragon"):
                raise ValueError(f"Unsupported read_set_observer: {obs_req!r}")
            if audit_read_set and obs_req == "none":
                raise ValueError("audit_read_set=True conflicts with read_set_observer='none'")
            read_set_observer = obs_req
        # Authorization precedes the idempotency cache on every path: a cached
        # result is only returned to a caller that passes the tenant check and
        # presents a valid token bound to this slot/pass/agent, and only for
        # the original payload. Cache keys are tenant+slot scoped.
        slot = self._authorized_slot(tenant_id, slot_id)
        claims = self._verify_exec_token(slot, token, agent_id)
        self._enforce_karma_quarantine(tenant_id, slot_id, for_pass=False)
        if isinstance(self.runner, SandboxRunner):
            # An old idempotency result must not make an unqualified runner
            # appear ready. This also precedes reservation, token burn, and
            # all paths that could spawn a new process.
            self.runner._require_profile()
        cache_key = (
            f"exec:{tenant_id}:{slot_id}:{idempotency_key}" if idempotency_key else None
        )
        if cache_key:
            cached = self.registry.recall(cache_key)
            if cached is not None:
                if cached.get("request", {}).get("payload_ref") != payload_ref:
                    raise ValueError("idempotency key reused with a different request")
                return cached["result"]
        if self._expire_if_needed(slot):
            raise ValueError("slot is expired")
        if slot["state"] in BLOCKED_STATES:
            raise ValueError(f"slot is {slot['state']}")
        pass_record = self.registry.get_pass(slot.get("pass_id") or "") or {}
        slot_vfs = pass_record.get("vfs")
        slot_policy = pass_record.get("policy")
        effective_declared_effects = pass_record.get("declared_effects")
        if declared_effects is not None:
            try:
                exec_effects, exec_effects_sha256 = validate_declared_effects(declared_effects)
            except (ValueError, TypeError) as exc:
                raise PolicyError(
                    f"pre-command policy rejected invalid declared_effects: {exc}",
                    rule="invalid_declared_effects",
                    target="declared_effects",
                    trace_step={
                        "type": "effect_check",
                        "target": "declared_effects",
                        "ok": False,
                        "property": "EffectPurity",
                        "detail": str(exc),
                    },
                ) from exc
            pinned_sha = pass_record.get("declared_effect_sha256")
            if pinned_sha is not None and exec_effects_sha256 != pinned_sha:
                raise PassError("token_invalid", "declared_effect_sha256 mismatch")
            effective_declared_effects = exec_effects
        pre_cmd_result = None
        kekkai_result = None
        if slot_vfs is not None or slot_policy is not None or effective_declared_effects is not None:
            plan = parse_payload(payload_ref)
            try:
                pre_cmd_result = evaluate_pre_command(
                    plan,
                    workspace=str(self.workspaces_dir / slot_id),
                    vfs=slot_vfs,
                    policy=slot_policy,
                    declared_effects=effective_declared_effects,
                )
            except PolicyError as exc:
                self.gnosis.record_denial(
                    rule=exc.rule,
                    scope=exc.trace_step.get("scope"),
                    runner=self.runner,
                    slot_counts=self._slot_counts(),
                )
                raise
            if isinstance(slot_policy, dict) and (
                slot_policy.get("kekkai_advisory") or slot_policy.get("kekkai_enforce_veto")
            ):
                kekkai_result = classify_command_plan(
                    plan,
                    sock_path=self._kekkai_sock_path,
                )
                self.kekkai_stats.record(kekkai_result)
                enforced_v = kekkai_result.get("calibrated_verdict") or kekkai_result.get("verdict")
                if slot_policy.get("kekkai_enforce_veto") and enforced_v == "veto":
                    trace_step = {
                        "type": "exec",
                        "target": plan.get("program", "unknown"),
                        "ok": False,
                        "out_of_scope": True,
                        "scope": "kekkai_neural_veto",
                        "detail": kekkai_result.get("output_preview", "neural kekkai veto"),
                        "evidence_sha256": kekkai_result.get("rationale_sha256"),
                    }
                    self.gnosis.record_denial(
                        rule="kekkai_neural_veto",
                        scope="kekkai_neural_veto",
                        runner=self.runner,
                        slot_counts=self._slot_counts(),
                    )
                    raise PolicyError(
                        "local Kekkai neural gate vetoed command plan",
                        rule="kekkai_neural_veto",
                        target=str(plan.get("program", "unknown")),
                        trace_step=trace_step,
                    )
        strict_mode = bool(
            strict_assurance
            or (isinstance(slot_policy, dict) and slot_policy.get("strict_assurance"))
        )
        auto_observer_incomplete_reasons: list[str] = []
        auto_selected_fanotify = False
        ws_dir = self.workspaces_dir / slot_id
        if (
            read_set_observer is None
            and not audit_read_set
            and effective_declared_effects is not None
            and type(self.runner) in (SandboxRunner, LandlockRunner)
        ):
            probe_dir = ws_dir if ws_dir.is_dir() else self.workspaces_dir
            if fanotify_available(probe_dir):
                read_set_observer = "fanotify-fid"
                auto_selected_fanotify = True
            elif strict_mode:
                self.gnosis.record_denial(
                    rule="observer_unavailable",
                    scope="read_set_observer",
                    runner=self.runner,
                    slot_counts=self._slot_counts(),
                )
                raise PolicyError(
                    "fanotify-fid observer unavailable under strict_assurance",
                    rule="observer_unavailable",
                    target="read_set_observer",
                    trace_step={
                        "type": "effect_check",
                        "target": "read_set_observer",
                        "ok": False,
                        "property": "EffectObservability",
                        "detail": "fanotify_unavailable",
                    },
                )
            else:
                read_set_observer = "none"
                auto_observer_incomplete_reasons.append("fanotify_unavailable")
        elif read_set_observer == "ebpf-tetragon":
            tet_events_raw = (os.environ.get("MANDALA_TETRAGON_EVENTS_JSONL") or "").strip()
            if not (tet_events_raw and Path(tet_events_raw).is_file()):
                tet_cap = detect_tetragon_capability()
                if not tet_cap.available and strict_mode:
                    self.gnosis.record_denial(
                        rule="observer_unavailable",
                        scope="read_set_observer",
                        runner=self.runner,
                        slot_counts=self._slot_counts(),
                    )
                    raise PolicyError(
                        f"ebpf-tetragon observer unavailable under strict_assurance: {tet_cap.reason}",
                        rule="observer_unavailable",
                        target="read_set_observer",
                        trace_step={
                            "type": "effect_check",
                            "target": "read_set_observer",
                            "ok": False,
                            "property": "EffectObservability",
                            "detail": f"tetragon_unavailable:{tet_cap.reason}",
                        },
                    )
                if strict_mode:
                    self.gnosis.record_denial(
                        rule="observer_unavailable",
                        scope="read_set_observer",
                        runner=self.runner,
                        slot_counts=self._slot_counts(),
                    )
                    raise PolicyError(
                        "ebpf-tetragon observer event stream missing under strict_assurance",
                        rule="observer_unavailable",
                        target="read_set_observer",
                        trace_step={
                            "type": "effect_check",
                            "target": "read_set_observer",
                            "ok": False,
                            "property": "EffectObservability",
                            "detail": "tetragon_events_missing",
                        },
                    )
        previous_state = slot["state"]
        jti = self._consume_exec_jti(claims, slot_id)

        # Atomic start (issue #1): reserve the slot with a run generation
        # before any receipt or side effect, so a concurrent kill/expiry can
        # never seal a terminal state and then watch a process start. The
        # expiry predicate is part of the same transaction, so a slot that
        # expires between the read above and this CAS cannot start either.
        generation = int(slot.get("run_generation") or 0) + 1
        started = self.registry.cas_slot(
            slot_id,
            PRE_START_STATES,
            {
                "state": STARTING_STATE,
                "run_generation": generation,
                "starting_at_ms": int(time.time() * 1000),
            },
            require=lambda s: s.get("expires_at", 0) > now_epoch(),
        )
        if started is None:
            # No work ran; the token is not burned.
            self.registry.release_jti(jti)
            fresh = self.registry.get_slot(slot_id) or slot
            raise ValueError(
                f"start rejected: slot is {fresh['state']} — no process started"
            )
        slot = started

        try:
            decision = self._emit(
                slot,
                "task.decision",
                {
                    "action": "mandala.exec",
                    "action_args_hash": sha256_prefixed(payload_ref.encode()),
                    "model": {"provider": "gate", "id": "sandbox"},
                    "input_provenance": {
                        "policy_id": "gate.egress.default",
                        "allowed_sources": ["gate"],
                        "observed_sources_hash": sha256_prefixed(b"gate"),
                    },
                    "decision": "allow",
                    "policy_version": self.policy_version,
                },
            )
        except EmitterError:
            # No receipt, no start: release the reservation so the slot is not
            # wedged in `starting`, and release the token (no work ran).
            self.registry.cas_slot(
                slot_id, (STARTING_STATE,), {"state": previous_state}
            )
            self.registry.release_jti(jti)
            raise

        def on_spawn(pid: int, pgid: int, unit: str | None):
            self._journal_run(slot_id, pid, pgid, unit, generation)

        run_slot = dict(slot)
        run_slot["workspace"] = str(ws_dir)
        vishnu_checkpoint = (
            self._capture_git_checkpoint(slot_id, f"pre-gen{generation}")
            if auto_rollback
            else None
        )
        track_fs_delta = (
            effective_declared_effects is not None
            or audit_read_set
            or (read_set_observer is not None and read_set_observer != "none")
        )
        before_snap = snapshot_workspace(ws_dir) if track_fs_delta else {}
        runner_tmpdir = getattr(self.runner, "writable_tmpdir", None)
        before_runner_tmp_snap = (
            snapshot_workspace(runner_tmpdir)
            if (track_fs_delta and runner_tmpdir is not None)
            else {}
        )
        run_token = uuid.uuid4().hex
        overlap_flag = [False]
        with self._exec_lock:
            active_map = self._active_runs_by_tenant.setdefault(tenant_id, {})
            if active_map:
                overlap_flag[0] = True
                for other_flag in active_map.values():
                    other_flag[0] = True
            active_map[run_token] = overlap_flag
        try:
            # Planning can reject malformed payloads before a process exists;
            # use the same reservation/token cleanup as runner pre-start errors.
            runner_profile = self.runner.profile_for(run_slot, payload_ref) if isinstance(self.runner, SandboxRunner) else None
            if type(self.runner) in (SandboxRunner, LandlockRunner):
                try:
                    result = self.runner.run(
                        run_slot,
                        payload_ref,
                        on_spawn=on_spawn,
                        audit_read_set=audit_read_set,
                        read_set_observer=read_set_observer,
                        track_tmpdir_writes=track_fs_delta,
                    )
                except OSError as exc:
                    if not auto_selected_fanotify or self.active_run(slot_id) is not None:
                        raise
                    if strict_mode:
                        if self.active_run(slot_id) is None:
                            self.registry.cas_slot(
                                slot_id, (STARTING_STATE,), {"state": previous_state}
                            )
                            self.registry.release_jti(jti)
                        self.gnosis.record_denial(
                            rule="observer_unavailable",
                            scope="read_set_observer",
                            runner=self.runner,
                            slot_counts=self._slot_counts(),
                        )
                        raise PolicyError(
                            f"fanotify-fid observer failed under strict_assurance: {exc}",
                            rule="observer_unavailable",
                            target="read_set_observer",
                            trace_step={
                                "type": "effect_check",
                                "target": "read_set_observer",
                                "ok": False,
                                "property": "EffectObservability",
                                "detail": "fanotify_unavailable",
                            },
                        ) from exc
                    auto_observer_incomplete_reasons.append("fanotify_unavailable")
                    result = self.runner.run(
                        run_slot,
                        payload_ref,
                        on_spawn=on_spawn,
                        audit_read_set=audit_read_set,
                        read_set_observer="none",
                        track_tmpdir_writes=track_fs_delta,
                    )
            elif audit_read_set:
                result = self.runner.run(
                    run_slot,
                    payload_ref,
                    on_spawn=on_spawn,
                    audit_read_set=True,
                )
            else:
                result = self.runner.run(run_slot, payload_ref, on_spawn=on_spawn)
        except Exception:
            # The runner failed before any process of record exists; release
            # the reservation so the slot can be retried, and the token with it.
            if self.active_run(slot_id) is None:
                self.registry.cas_slot(
                    slot_id, (STARTING_STATE,), {"state": previous_state}
                )
                self.registry.release_jti(jti)
            raise
        finally:
            with self._exec_lock:
                active_map = self._active_runs_by_tenant.get(tenant_id)
                if active_map is not None:
                    active_map.pop(run_token, None)
                    if not active_map:
                        self._active_runs_by_tenant.pop(tenant_id, None)

        if track_fs_delta:
            fanotify_complete = (
                getattr(result, "read_set_observer", None) == "fanotify-fid"
                and not getattr(result, "observer_incomplete", False)
                and not getattr(result, "incomplete_reasons", ())
            )
            snap_writes: set[str] = set()
            if not fanotify_complete:
                after_snap = snapshot_workspace(ws_dir)
                snap_writes.update(diff_workspace_snapshots(before_snap, after_snap))
            if runner_tmpdir is not None:
                after_runner_tmp_snap = snapshot_workspace(runner_tmpdir)
                snap_writes.update(
                    diff_workspace_snapshots(
                        before_runner_tmp_snap, after_runner_tmp_snap, prefix="/tmp/"
                    )
                )
            if snap_writes:
                result.write_paths = tuple(
                    sorted(set(getattr(result, "write_paths", ()) or ()) | snap_writes)
                )
        if overlap_flag[0]:
            result.concurrent_overlap = True
        self._last_exec[slot_id] = result
        self._run_path(slot_id).unlink(missing_ok=True)

        trace_guard_result = self._trace_guard(trace_path) if trace_path else None
        vishnu_rebirth = None
        if vishnu_checkpoint is not None:
            metsu_reason = None
            if result.killed_by:
                metsu_reason = f"quota:{result.killed_by}"
            elif trace_guard_result is not None and not trace_guard_result.get("ok"):
                metsu_reason = "trace_guard_violation"
            elif result.exit_code != 0:
                metsu_reason = f"exit_code:{result.exit_code}"
            if metsu_reason is not None:
                vishnu_rebirth = self._vishnu_quarantine_and_restore(
                    slot_id, generation, vishnu_checkpoint, metsu_reason
                )
            else:
                vishnu_rebirth = {
                    "triggered": False,
                    "baseline_hash": vishnu_checkpoint["baseline_hash"],
                }
        egress_evidence_incomplete = any(
            entry.get("evidence_error") for entry in (result.egress or [])
        )
        sandbox_cls = getattr(self.runner, "sandbox_class", "unknown")
        enforcer_by_class = {
            "bwrap": "bwrap --unshare-all",
            "landlock": "landlock-abi8 zero-egress",
            "bwrap-landlock": "bwrap --unshare-all + landlock-abi8",
            "microvm-fc": "firecracker microvm (no net iface)",
        }
        default_enforcer = enforcer_by_class.get(sandbox_cls, "bwrap --unshare-all")
        execution_body = {
            "tool_calls": [
                {
                    "name": "mandala.exec",
                    "args_hash": sha256_prefixed(payload_ref.encode()),
                    "result_hash": result.stdout_hash,
                }
            ],
            "egress": result.egress or [
                {
                    "destination": "none",
                    "bytes": 0,
                    "allowed": True,
                    "enforcer": default_enforcer,
                    "enforced": True,
                }
            ],
            "resources": result.resources,
            "sandbox_class": sandbox_cls,
            "enforcer_tier": enforcer_tier_for_class(sandbox_cls),
            "read_set_observer": getattr(result, "read_set_observer", "none") or "none",
            "exit_code": result.exit_code,
            "egress_evidence_complete": not egress_evidence_incomplete,
        }
        if getattr(result, "read_set_sha256", None) is not None:
            execution_body["read_set_sha256"] = result.read_set_sha256
            execution_body["read_set_count"] = int(getattr(result, "read_set_count", 0) or 0)
        if runner_profile is not None:
            execution_body["runner_profile"] = runner_profile
        vm_image = self.runner.vm_image_metadata() if isinstance(self.runner, FirecrackerSnapRunner) else None
        if vm_image is not None:
            execution_body["vm_image"] = vm_image
        if pre_cmd_result is not None and pre_cmd_result.get("mode") != "legacy":
            execution_body["pre_command"] = pre_cmd_result
        if trace_guard_result is not None:
            execution_body["trace_guard"] = trace_guard_result
        if effective_declared_effects is not None:
            declared_sig = EffectSignature.from_dict(effective_declared_effects)
            obs_tier = execution_body["read_set_observer"]
            if obs_tier not in VALID_OBSERVERS:
                obs_tier = "none"
            strict_mode = bool(
                strict_assurance
                or (isinstance(slot_policy, dict) and slot_policy.get("strict_assurance"))
            )
            observed_effects = ObservedEffects(
                read_paths=tuple(getattr(result, "read_paths", ()) or ()),
                write_paths=tuple(getattr(result, "write_paths", ()) or ()),
                egress_events=tuple(execution_body["egress"]),
                concurrent_overlap=bool(getattr(result, "concurrent_overlap", False)),
                observer=obs_tier,
                enforcer_tier=execution_body["enforcer_tier"],
                declared_effect_sha256=claims.get("declared_effect_sha256"),
                strict_assurance=strict_mode,
                observer_incomplete=bool(getattr(result, "observer_incomplete", False)) or bool(auto_observer_incomplete_reasons),
                incomplete_reasons=tuple(getattr(result, "incomplete_reasons", ()) or ()) + tuple(auto_observer_incomplete_reasons),
            )
            effect_check = build_effect_check_envelope(
                declared_sig, observed_effects
            )
            # Continuity Receipt v0 forbids floats in canonical_bytes; encode
            # debt and violation weights uniformly as fixed-point decimal strings.
            effect_check["debt"] = f"{float(effect_check['debt']):.4f}"
            for v in effect_check.get("violations", ()):
                if isinstance(v, dict) and v.get("weight") is not None:
                    v["weight"] = f"{float(v['weight']):.4f}"
            execution_body["effect_check"] = effect_check
            circuit_action = str(effect_check.get("circuit_action") or "ALLOW")
            debt_str = str(effect_check.get("debt") or "0.0000")
            try:
                debt_val = float(debt_str)
            except ValueError:
                debt_val = 0.0
            if circuit_action == "CB_OPEN" or debt_val > 0.0:
                quarantined = False
                qkeys: tuple[str, ...] = ()
                qrec: dict[str, Any] | None = None
                if (
                    circuit_action == "CB_OPEN"
                    and self.karma_quarantine_enabled
                    and karma_actuation_armed()
                ):
                    now_ms = int(time.time() * 1000)
                    exp_ms = (
                        now_ms + int(self.karma_quarantine_cooldown_s * 1000)
                        if self.karma_quarantine_cooldown_s > 0
                        else None
                    )
                    qkeys = (
                        self._karma_quarantine_key(tenant_id, slot_id),
                        self._karma_quarantine_key(tenant_id),
                    )
                    qrec = {
                        "active": True,
                        "reason": "effect_cb_open",
                        "debt": debt_str,
                        "tripped_at_ms": now_ms,
                        "expires_at_ms": exp_ms,
                    }
                    for qk in qkeys:
                        self.registry.remember(f"karma_quarantine:{qk}", {**qrec, "key": qk})
                    quarantined = True
                self.gnosis.record_effect_check(
                    slot_id=slot_id,
                    circuit_action=circuit_action,
                    debt=debt_str,
                    strict_assurance=strict_mode,
                    quarantined=quarantined,
                    quarantine_keys=qkeys,
                    quarantine_record=qrec,
                    runner=self.runner,
                    slot_counts=self._slot_counts(),
                )
        execution = self._emit(
            slot,
            "task.execution",
            execution_body,
        )
        try:
            commitment = self._emit(slot, "state.commitment", self._state_commitment())
        except Exception:
            # The payload and task.execution are already durable. Do not leave
            # the slot retryable or report a successful exec without its
            # required state commitment. This terminal hold is intentionally
            # visible in status; recovery requires operator review of the
            # incomplete bundle rather than rerunning the payload.
            self.registry.cas_slot(
                slot_id, (STARTING_STATE,), {"state": "receipt_incomplete"}
            )
            raise

        kill_request = self._consume_kill_request(slot_id)
        if kill_request is not None and kill_request.get("run_generation") not in (
            None,
            generation,
        ):
            # A request bound to an older run must never terminate this one —
            # a late start cannot consume an old request (issue #1).
            kill_request = None
        response = {
            "slot_id": slot_id,
            "exit": result.exit_code,
            "stdout_hash": result.stdout_hash,
            "receipt_ids": [
                decision["receipt_id"],
                execution["receipt_id"],
                commitment["receipt_id"],
            ],
        }
        if result.stderr_hash:
            response["stderr_hash"] = result.stderr_hash
        if pre_cmd_result is not None and pre_cmd_result.get("mode") != "legacy":
            response["pre_command"] = pre_cmd_result
        if kekkai_result is not None:
            response["kekkai_advisory"] = kekkai_result
        if trace_guard_result is not None:
            response["trace_guard"] = trace_guard_result
        if vishnu_rebirth is not None:
            response["vishnu_rebirth"] = vishnu_rebirth

        termination = None
        final_state = "terminated"
        fresh_slot = self.registry.get_slot(slot_id) or slot
        if egress_evidence_incomplete:
            response["egress_evidence_incomplete"] = True
            response["reason"] = "egress_evidence_incomplete"
            final_state = "receipt_incomplete"
        elif kill_request is not None:
            latency_ms = max(int(time.time() * 1000) - int(kill_request.get("requested_at_ms", 0)), 0)
            termination = self._emit(
                slot,
                "task.termination",
                self._termination_body(
                    slot, "killed", kill_signal="operator", latency_ms=latency_ms
                ),
            )
            response["kill_signal"] = "operator"
            response["operator_kill_latency_ms"] = latency_ms
        elif result.killed_by:
            termination = self._emit(
                slot,
                "task.termination",
                self._termination_body(slot, "quota", kill_signal="quota", killed_by=result.killed_by),
            )
            response["kill_signal"] = "quota"
            response["reason"] = "quota"
        elif int(fresh_slot.get("expires_at", 0)) <= now_epoch():
            # Expiry landed while the run was live; the seal is deferred to
            # here so receipts stay monotonic (decision → execution →
            # termination) instead of sealing mid-run.
            termination = self._emit(
                slot,
                "task.termination",
                self._termination_body(slot, "time_expired"),
            )
            response["reason"] = "time_expired"
            final_state = "expired"

        if termination is not None:
            response["receipt_ids"].append(termination["receipt_id"])
            self.registry.cas_slot(
                slot_id, (STARTING_STATE,), {"state": final_state}
            )
        else:
            self.registry.cas_slot(slot_id, (STARTING_STATE,), {"state": (
                "receipt_incomplete" if egress_evidence_incomplete else "active"
            )})

        if cache_key:
            self.registry.remember(
                cache_key, {"request": {"payload_ref": payload_ref}, "result": response}
            )
        egress_entries = execution_body.get("egress") or []
        egress_enforced = all(bool(e.get("enforced", False)) for e in egress_entries) if egress_entries else True
        self.gnosis.record_exec(
            slot_id=slot_id,
            exit_code=result.exit_code,
            sandbox_class=sandbox_cls,
            egress_enforced=egress_enforced,
            egress_evidence_complete=not egress_evidence_incomplete,
            receipt_id=execution["receipt_id"],
            pre_command_allowed=(
                bool(pre_cmd_result.get("allowed"))
                if pre_cmd_result is not None and pre_cmd_result.get("mode") != "legacy"
                else None
            ),
            trace_guard_ok=(
                bool(trace_guard_result.get("ok")) if trace_guard_result is not None else None
            ),
            runner=self.runner,
            slot_counts=self._slot_counts(),
        )
        return response

    def settle(
        self,
        tenant_id: str,
        slot_id: str,
        rail: str,
        rail_ref: str,
        minor: int,
        currency: str = "USD",
        gated_on_delivery: bool = True,
    ) -> dict:
        slot = self._authorized_slot(tenant_id, slot_id)
        pass_record = self.registry.get_pass(slot["pass_id"]) or {}
        cap = pass_record.get("spend_cap")
        if cap:
            cap_currency = cap.get("currency")
            cap_minor = int(cap.get("minor", 0))
            if currency != cap_currency:
                raise ValueError(f"spend cap currency mismatch: {currency} != {cap_currency}")
            prior_settled = 0
            task_id = slot.get("task_id") or self.task_id_for(slot_id)
            receipt_path = self.receipts_dir / f"{task_id}.json" if task_id else None
            prior_receipts = (
                json.loads(receipt_path.read_text(encoding="utf-8")).get("receipts", [])
                if receipt_path is not None and receipt_path.exists()
                else []
            )
            for rec in prior_receipts:
                if rec.get("type") == "settlement":
                    amt = rec.get("body", {}).get("amount", {})
                    if amt.get("currency") == currency:
                        prior_settled += int(amt.get("minor", 0))
            if minor < 0 or (prior_settled + minor) > cap_minor:
                raise ValueError(
                    f"spend cap exceeded: {prior_settled + minor} {currency} (prior={prior_settled} + {minor}) > {cap}"
                )

        if gated_on_delivery:
            # Settlement may run in a fresh CLI process. Recover the latest
            # execution result from its durable signed receipt instead of the
            # process-local cache. When no execution exists, retain the
            # established explicit `none` sentinel for pre-execution settles.
            execution = self._last_receipt(slot, "task.execution")
            result_hash = None
            if execution:
                calls = execution.get("body", {}).get("tool_calls", [])
                for call in reversed(calls):
                    if call.get("name") == "mandala.exec" and call.get("result_hash"):
                        result_hash = call["result_hash"]
                        break
            self._emit(
                slot,
                "delivery.attestation",
                {
                    "request_hash": sha256_prefixed(f"request:{slot_id}".encode()),
                    "response_hash": result_hash or sha256_prefixed(b"none"),
                    "counterparty": {"id": self.gate_did},
                    "spec_ref": RECEIPT_SPEC,
                },
            )
        return self._emit(
            slot,
            "settlement",
            {
                "rail": rail,
                "rail_ref": rail_ref,
                "amount": {"minor": minor, "currency": currency},
                "gated_on_delivery": gated_on_delivery,
                "settled_at": rfc3339(now_epoch()),
            },
        )

    def terminate(
        self,
        tenant_id: str,
        slot_id: str,
        reason: str = "completed",
        kill_signal: str | None = None,
    ) -> dict:
        slot = self._authorized_slot(tenant_id, slot_id)
        # Reserve the terminal transition atomically (issue #1): an in-flight
        # start must never be sealed, and an idle slot must not be sealed
        # between the read and the write.
        reserved = self.registry.cas_slot(
            slot_id, IDLE_SEALABLE_STATES, {"state": TERMINATING_STATE}
        )
        if reserved is None:
            fresh = self.registry.get_slot(slot_id) or slot
            if fresh["state"] in TERMINAL_STATES:
                receipt = self._last_receipt(fresh, "task.termination")
                return {
                    "slot_id": slot_id,
                    "task_id": fresh.get("task_id") or self.task_id_for(slot_id),
                    "receipt_id": receipt.get("receipt_id") if receipt else None,
                }
            raise ValueError(
                f"terminate rejected: slot is {fresh['state']} — a start is in flight"
            )
        receipt = self._emit(
            reserved,
            "task.termination",
            self._termination_body(reserved, reason, kill_signal=kill_signal),
        )
        self.registry.cas_slot(slot_id, (TERMINATING_STATE,), {"state": "terminated"})
        self.gnosis.flush(runner=self.runner, slot_counts=self._slot_counts())
        return {"slot_id": slot_id, "task_id": self.task_id_for(slot_id), "receipt_id": receipt["receipt_id"]}

    def kill(self, tenant_id: str, slot_id: str, signal_name: str = "SIGTERM", wait_s: float = 5.0) -> dict:
        """Operator kill: terminates a live run within `wait_s` seconds (escalates to SIGKILL)."""
        slot = self._authorized_slot(tenant_id, slot_id)
        if self._expire_if_needed(slot):
            raise ValueError("slot is expired")
        if slot["state"] in TERMINAL_STATES:
            raise ValueError(f"slot is {slot['state']}")

        for _ in range(2):
            run = self.active_run(slot_id)
            if run and self._pid_alive(run.get("pid")):
                return self._kill_live_run(slot_id, run, signal_name, wait_s)

            if slot["state"] == STARTING_STATE:
                # Start in flight, no pid journaled yet (issue #1): bind the
                # request to this generation and wait for the journal or the
                # run to finish. Never seal mid-start.
                generation = int(slot.get("run_generation") or 0)
                self._write_kill_request(slot_id, signal_name, generation)
                deadline = time.time() + wait_s
                while time.time() < deadline:
                    run = self.active_run(slot_id)
                    if run and self._pid_alive(run.get("pid")):
                        return self._kill_live_run(
                            slot_id, run, signal_name, max(deadline - time.time(), 0.1)
                        )
                    fresh = self.registry.get_slot(slot_id) or slot
                    if fresh["state"] in TERMINAL_STATES:
                        return self._terminal_kill_result(fresh)
                    if fresh["state"] != STARTING_STATE:
                        slot = fresh
                        break
                    time.sleep(0.05)
                else:
                    fresh = self.registry.get_slot(slot_id) or slot
                    if fresh["state"] in TERMINAL_STATES:
                        return self._terminal_kill_result(fresh)
                    return {
                        "slot_id": slot_id,
                        "state": fresh["state"],
                        "outcome": "deferred",
                        "kill_signal": "operator",
                        "receipt_id": None,
                        "exec_active": False,
                        "hint": f"start in flight (generation {generation}); the kill request is bound to that generation and will be consumed when the run starts",
                    }
                continue

            # Idle slot: reserve the terminal transition atomically so a
            # concurrent start cannot slip between the read and the seal.
            reserved = self.registry.cas_slot(
                slot_id, IDLE_SEALABLE_STATES, {"state": TERMINATING_STATE}
            )
            if reserved is None:
                slot = self.registry.get_slot(slot_id) or slot
                if slot["state"] in TERMINAL_STATES:
                    return self._terminal_kill_result(slot)
                continue  # a start raced in; the next iteration handles it
            receipt = self._emit(
                reserved,
                "task.termination",
                self._termination_body(reserved, "killed", kill_signal="operator"),
            )
            self.registry.cas_slot(
                slot_id, (TERMINATING_STATE,), {"state": "terminated"}
            )
            return {
                "slot_id": slot_id,
                "state": "terminated",
                "kill_signal": "operator",
                "receipt_id": receipt["receipt_id"],
                "exec_active": False,
            }

        fresh = self.registry.get_slot(slot_id) or slot
        if fresh["state"] in TERMINAL_STATES:
            return self._terminal_kill_result(fresh)
        return {
            "slot_id": slot_id,
            "state": fresh["state"],
            "outcome": "unknown",
            "kill_signal": "operator",
            "receipt_id": None,
            "exec_active": False,
            "hint": "kill could not be bound to a run or an idle slot; retry",
        }

    def _git_env(self, bare_repo: Path, workspace: Path, index_path: Path) -> dict[str, str]:
        return {
            **os.environ,
            "GIT_DIR": str(bare_repo),
            "GIT_WORK_TREE": str(workspace),
            "GIT_INDEX_FILE": str(index_path),
            "GIT_AUTHOR_NAME": "mandala",
            "GIT_AUTHOR_EMAIL": "mandala@local",
            "GIT_COMMITTER_NAME": "mandala",
            "GIT_COMMITTER_EMAIL": "mandala@local",
            "GIT_AUTHOR_DATE": "1970-01-01T00:00:00Z",
            "GIT_COMMITTER_DATE": "1970-01-01T00:00:00Z",
        }

    def snapshot(self, tenant_id: str, slot_id: str, mode: str = "tar") -> dict:
        """Filesystem snapshot of the slot workspace (`tar` or `git` bare-repo ref)."""
        if mode not in ("tar", "git"):
            raise ValueError(f"unknown snapshot mode {mode}")
        slot = self._authorized_slot(tenant_id, slot_id)
        if self._expire_if_needed(slot):
            raise ValueError("slot is expired")
        if slot["state"] in TERMINAL_STATES:
            raise ValueError(f"slot is {slot['state']}")
        workspace = self.workspaces_dir / slot_id
        workspace.mkdir(parents=True, exist_ok=True)
        snapshot_id = "snap-" + uuid.uuid4().hex[:12]
        archive_dir = self.snapshots_dir / slot_id
        archive_dir.mkdir(parents=True, exist_ok=True)
        workspace_hash = tree_hash(workspace)

        if mode == "git":
            bare_repo = archive_dir / "workspace.git"
            if not bare_repo.exists():
                subprocess.run(
                    ["git", "init", "--bare", str(bare_repo)],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            with tempfile.TemporaryDirectory(prefix="mandala-git-idx-") as idx_dir:
                git_env = self._git_env(bare_repo, workspace, Path(idx_dir) / "index")
                subprocess.run(
                    ["git", "add", "-A"],
                    env=git_env,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                tree_id = subprocess.check_output(
                    ["git", "write-tree"], env=git_env, text=True
                ).strip()
                commit_sha = subprocess.check_output(
                    ["git", "commit-tree", tree_id, "-m", f"mandala snapshot {snapshot_id}"],
                    env=git_env,
                    text=True,
                ).strip()
                subprocess.run(
                    ["git", "update-ref", f"refs/mandala/{snapshot_id}", commit_sha],
                    env=git_env,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                archive_bytes = subprocess.check_output(
                    ["git", "archive", "--format=tar", commit_sha],
                    env={"GIT_DIR": str(bare_repo)},
                )
            digest = sha256_prefixed(archive_bytes)
            byte_len = len(archive_bytes)
            receipt = self._emit(
                slot,
                "delivery.attestation",
                {
                    "request_hash": sha256_prefixed(f"snapshot:{slot_id}:{snapshot_id}".encode()),
                    "response_hash": digest,
                    "counterparty": {"id": self.gate_did},
                    "spec_ref": RECEIPT_SPEC,
                    "artifact": {
                        "snapshot_id": snapshot_id,
                        "kind": "filesystem-git",
                        "commit_sha": commit_sha,
                        "tree_hash": workspace_hash,
                        "bytes": byte_len,
                        "sha256": digest,
                    },
                },
            )
            self.registry.put_snapshot(
                {
                    "snapshot_id": snapshot_id,
                    "slot_id": slot_id,
                    "tenant_id": tenant_id,
                    "mode": "git",
                    "repo": str(bare_repo),
                    "commit_sha": commit_sha,
                    "ref": f"refs/mandala/{snapshot_id}",
                    "sha256": digest,
                    "bytes": byte_len,
                    "tree_hash": workspace_hash,
                    "created_at": now_epoch(),
                }
            )
            fresh = self.registry.get_slot(slot_id) or slot
            if fresh["state"] not in TERMINAL_STATES:
                fresh["state"] = "frozen"
                self.registry.put_slot(fresh)
            return {
                "slot_id": slot_id,
                "snapshot_id": snapshot_id,
                "mode": "git",
                "commit_sha": commit_sha,
                "receipt_id": receipt["receipt_id"],
                "state": fresh["state"],
                "tree_hash": workspace_hash,
                "artifact": {
                    "repo": str(bare_repo),
                    "commit_sha": commit_sha,
                    "sha256": digest,
                    "bytes": byte_len,
                },
            }

        archive_path = archive_dir / f"{snapshot_id}.tar.gz"
        with tarfile.open(archive_path, "w:gz") as tar:
            for child in sorted(workspace.iterdir()):
                tar.add(child, arcname=child.name, recursive=True)
        payload = archive_path.read_bytes()
        digest = sha256_prefixed(payload)
        receipt = self._emit(
            slot,
            "delivery.attestation",
            {
                "request_hash": sha256_prefixed(f"snapshot:{slot_id}:{snapshot_id}".encode()),
                "response_hash": digest,
                "counterparty": {"id": self.gate_did},
                "spec_ref": RECEIPT_SPEC,
                "artifact": {
                    "snapshot_id": snapshot_id,
                    "kind": "filesystem-tar.gz",
                    "bytes": len(payload),
                    "sha256": digest,
                },
            },
        )
        self.registry.put_snapshot(
            {
                "snapshot_id": snapshot_id,
                "slot_id": slot_id,
                "tenant_id": tenant_id,
                "mode": "tar",
                "artifact": str(archive_path),
                "sha256": digest,
                "bytes": len(payload),
                "tree_hash": workspace_hash,
                "created_at": now_epoch(),
            }
        )
        fresh = self.registry.get_slot(slot_id) or slot
        if fresh["state"] not in TERMINAL_STATES:
            fresh["state"] = "frozen"
            self.registry.put_slot(fresh)
        return {
            "slot_id": slot_id,
            "snapshot_id": snapshot_id,
            "receipt_id": receipt["receipt_id"],
            "state": fresh["state"],
            "tree_hash": workspace_hash,
            "artifact": {"path": str(archive_path), "sha256": digest, "bytes": len(payload)},
        }

    def restore(self, tenant_id: str, slot_id: str, snapshot_id: str) -> dict:
        """Materialize a snapshot into a placed slot (G7 lane; filesystem only)."""
        slot = self._authorized_slot(tenant_id, slot_id)
        if self._expire_if_needed(slot):
            raise ValueError("slot is expired")
        if slot["state"] != "placed":
            raise ValueError(f"slot is {slot['state']}; restore needs a placed slot")
        record = self.registry.get_snapshot(snapshot_id)
        if record is None:
            raise KeyError(f"unknown snapshot {snapshot_id}")
        if record["tenant_id"] != tenant_id:
            raise PermissionError("cross-tenant snapshot access denied")

        mode = record.get("mode", "tar")
        workspace = self.workspaces_dir / slot_id
        if mode == "git":
            bare_repo = Path(record["repo"])
            commit_sha = record["commit_sha"]
            if not bare_repo.is_dir():
                raise KeyError(f"snapshot repository missing: {bare_repo}")
            try:
                subprocess.run(
                    ["git", "rev-parse", "--verify", f"{commit_sha}^{{commit}}"],
                    env={"GIT_DIR": str(bare_repo)},
                    check=True,
                    capture_output=True,
                    text=True,
                )
                archive_bytes = subprocess.check_output(
                    ["git", "archive", "--format=tar", commit_sha],
                    env={"GIT_DIR": str(bare_repo)},
                )
            except subprocess.CalledProcessError as exc:
                raise ValueError(f"git snapshot commit missing or corrupt: {commit_sha}") from exc
            digest = sha256_prefixed(archive_bytes)
            if digest != record["sha256"]:
                raise ValueError("snapshot integrity check failed")
            if workspace.exists() and any(workspace.iterdir()):
                raise ValueError("workspace is not empty")
            workspace.mkdir(parents=True, exist_ok=True)
            has_entries = bool(
                subprocess.check_output(
                    ["git", "ls-tree", commit_sha],
                    env={"GIT_DIR": str(bare_repo)},
                ).strip()
            )
            if has_entries:
                with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as tar:
                    _safe_extract(tar, workspace)
            restored = tree_hash(workspace)
            if restored != record["tree_hash"]:
                raise ValueError("restored git workspace tree_hash mismatch")
            receipt = self._emit(
                slot,
                "delivery.attestation",
                {
                    "request_hash": record["sha256"],
                    "response_hash": restored,
                    "counterparty": {"id": self.gate_did},
                    "spec_ref": RECEIPT_SPEC,
                    "artifact": {
                        "snapshot_id": snapshot_id,
                        "kind": "filesystem-git-restore",
                        "commit_sha": commit_sha,
                        "sha256": record["sha256"],
                        "restored_into": slot_id,
                    },
                },
            )
            return {
                "slot_id": slot_id,
                "snapshot_id": snapshot_id,
                "mode": "git",
                "commit_sha": commit_sha,
                "workspace": str(workspace),
                "restored_hash": restored,
                "receipt_id": receipt["receipt_id"],
            }

        archive = Path(record["artifact"])
        if not archive.exists():
            raise KeyError(f"snapshot artifact missing: {archive}")
        payload = archive.read_bytes()
        digest = sha256_prefixed(payload)
        if digest != record["sha256"]:
            raise ValueError("snapshot integrity check failed")

        if workspace.exists() and any(workspace.iterdir()):
            raise ValueError("workspace is not empty")
        workspace.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive) as tar:
            _safe_extract(tar, workspace)

        restored = tree_hash(workspace)
        receipt = self._emit(
            slot,
            "delivery.attestation",
            {
                "request_hash": record["sha256"],
                "response_hash": restored,
                "counterparty": {"id": self.gate_did},
                "spec_ref": RECEIPT_SPEC,
                "artifact": {
                    "snapshot_id": snapshot_id,
                    "kind": "filesystem-restore",
                    "sha256": record["sha256"],
                    "restored_into": slot_id,
                },
            },
        )
        return {
            "slot_id": slot_id,
            "snapshot_id": snapshot_id,
            "workspace": str(workspace),
            "restored_hash": restored,
            "receipt_id": receipt["receipt_id"],
        }

    def _expire_if_needed(self, slot: dict) -> bool:
        if slot["state"] in TERMINAL_STATES or slot.get("expires_at", 0) > now_epoch():
            return False
        if slot["state"] in (STARTING_STATE, TERMINATING_STATE):
            # A start/terminate is in flight; sealing here would break receipt
            # monotonicity and could seal before a process starts (issue #1).
            # exec_ applies the expiry after the run, as a termination receipt
            # that follows task.execution.
            return False
        if self.active_run(slot["slot_id"]):
            # Live run: expiry is applied by exec_ after execution.
            return False
        reserved = self.registry.cas_slot(
            slot["slot_id"], IDLE_SEALABLE_STATES, {"state": TERMINATING_STATE}
        )
        if reserved is None:
            return False
        self._emit(
            reserved,
            "task.termination",
            self._termination_body(reserved, "time_expired"),
        )
        self.registry.cas_slot(
            slot["slot_id"], (TERMINATING_STATE,), {"state": "expired"}
        )
        return True

    def sweep_expired(self, tenant_id: str | None = None) -> dict:
        """Seal every past-expiry slot with a time_expired termination receipt."""
        sealed = []
        for slot in self.registry.all_slots(tenant_id):
            if slot["state"] in TERMINAL_STATES:
                continue
            if slot["state"] in (STARTING_STATE, TERMINATING_STATE):
                # In-flight transitions seal themselves; never mid-start.
                continue
            if self.active_run(slot["slot_id"]):
                # Live run: exec_ applies the expiry after execution.
                continue
            if self._expire_if_needed(slot):
                sealed.append(
                    {
                        "slot_id": slot["slot_id"],
                        "tenant_id": slot["tenant_id"],
                        "receipt_id": self._last_receipt(slot, "task.termination").get("receipt_id"),
                    }
                )
        return {"expired": sealed, "count": len(sealed)}

    def runner_info(self) -> dict:
        runner = self.runner
        info = {
            "class": getattr(runner, "sandbox_class", "unknown"),
            "simulated": isinstance(runner, StubRunner),
        }
        path = getattr(runner, "runner_path", None)
        if path:
            info["path"] = path
        digest = getattr(runner, "runner_digest", None)
        if digest:
            info["executable_sha256"] = digest
        adapter_id = getattr(runner, "adapter_id", None)
        if adapter_id:
            info["adapter_id"] = adapter_id
        profile_id = getattr(runner, "profile_id", None)
        if profile_id:
            info["profile_id"] = profile_id
        info["profile_status"] = getattr(
            runner, "profile_status", "simulated" if isinstance(runner, StubRunner) else "unqualified"
        )
        info["receipt_spec"] = RECEIPT_SPEC
        info["receipt_dependency"] = RECEIPT_PACKAGE_VERSION
        info["receipt_runtime_version"] = RECEIPT_RUNTIME_VERSION
        return info

    def status(self, tenant_id: str, slot_id: str) -> dict:
        slot = self._authorized_slot(tenant_id, slot_id)
        return {"slot": slot, "runner": self.runner_info()}

    def list_(self, tenant_id: str) -> list[dict]:
        return self.registry.slots_for(tenant_id)
