"""Qualified Agent Airlock v1 — Landlock errno, policy, and attestation controls.

Kernel denial is classified only from an explicit ``EACCES`` or ``EROFS``
errno. A nonzero process exit, including exit codes 13 and 30, is not treated
as a Landlock or read-only-filesystem block.

``--net=none`` is the airlock's default-deny network argument. It is constructed
here for unit tests and is not spliced into the hashed ``mandala-sandbox*``
wrappers.
"""
from __future__ import annotations

import ctypes
import errno
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

RECEIPT_SPEC = "continuity-receipt/0.5"
POLICY_SCHEMA = "mandala.airlock.landlock_policy.v1"
AIRLOCK_SANDBOX_CLASSES = frozenset({"landlock", "bwrap"})
AIRLOCK_PROFILE_IDS = {
    "landlock": frozenset({
        "urn:mandala:runner-profile:landlock-wm-v1",
        "urn:mandala:runner-profile:landlock-wm-direct-v1",
    }),
    "bwrap": frozenset({
        "urn:mandala:runner-profile:bwrap-v1",
        "urn:mandala:runner-profile:bwrap-egress-v1",
    }),
}
RUNNER_PROFILE_KEYS = frozenset({"profile_id", "executable_digest", "invocation_digest"})
MAX_LANDLOCK_ABI = 8

# Linux uapi/linux/landlock.h (ABI 1 through the ABI 6 ruleset tail). ABI 7 and
# ABI 8 on this kernel add no further filesystem or network bits.
LANDLOCK_ACCESS_FS_EXECUTE = 1 << 0
LANDLOCK_ACCESS_FS_WRITE_FILE = 1 << 1
LANDLOCK_ACCESS_FS_READ_FILE = 1 << 2
LANDLOCK_ACCESS_FS_READ_DIR = 1 << 3
LANDLOCK_ACCESS_FS_REMOVE_DIR = 1 << 4
LANDLOCK_ACCESS_FS_REMOVE_FILE = 1 << 5
LANDLOCK_ACCESS_FS_MAKE_CHAR = 1 << 6
LANDLOCK_ACCESS_FS_MAKE_DIR = 1 << 7
LANDLOCK_ACCESS_FS_MAKE_REG = 1 << 8
LANDLOCK_ACCESS_FS_MAKE_SOCK = 1 << 9
LANDLOCK_ACCESS_FS_MAKE_FIFO = 1 << 10
LANDLOCK_ACCESS_FS_MAKE_BLOCK = 1 << 11
LANDLOCK_ACCESS_FS_MAKE_SYM = 1 << 12
LANDLOCK_ACCESS_FS_REFER = 1 << 13
LANDLOCK_ACCESS_FS_TRUNCATE = 1 << 14
LANDLOCK_ACCESS_FS_IOCTL_DEV = 1 << 15
LANDLOCK_ACCESS_NET_BIND_TCP = 1 << 0
LANDLOCK_ACCESS_NET_CONNECT_TCP = 1 << 1
LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET = 1 << 0
LANDLOCK_SCOPE_SIGNAL = 1 << 1

_FS_ABI1 = (
    LANDLOCK_ACCESS_FS_EXECUTE
    | LANDLOCK_ACCESS_FS_WRITE_FILE
    | LANDLOCK_ACCESS_FS_READ_FILE
    | LANDLOCK_ACCESS_FS_READ_DIR
    | LANDLOCK_ACCESS_FS_REMOVE_DIR
    | LANDLOCK_ACCESS_FS_REMOVE_FILE
    | LANDLOCK_ACCESS_FS_MAKE_CHAR
    | LANDLOCK_ACCESS_FS_MAKE_DIR
    | LANDLOCK_ACCESS_FS_MAKE_REG
    | LANDLOCK_ACCESS_FS_MAKE_SOCK
    | LANDLOCK_ACCESS_FS_MAKE_FIFO
    | LANDLOCK_ACCESS_FS_MAKE_BLOCK
    | LANDLOCK_ACCESS_FS_MAKE_SYM
)
_RO_ACCESS = LANDLOCK_ACCESS_FS_READ_FILE | LANDLOCK_ACCESS_FS_READ_DIR
_WRITE_BITS = (
    LANDLOCK_ACCESS_FS_WRITE_FILE
    | LANDLOCK_ACCESS_FS_TRUNCATE
    | LANDLOCK_ACCESS_FS_MAKE_REG
    | LANDLOCK_ACCESS_FS_MAKE_DIR
    | LANDLOCK_ACCESS_FS_REMOVE_FILE
    | LANDLOCK_ACCESS_FS_REMOVE_DIR
    | LANDLOCK_ACCESS_FS_MAKE_CHAR
    | LANDLOCK_ACCESS_FS_MAKE_SOCK
    | LANDLOCK_ACCESS_FS_MAKE_FIFO
    | LANDLOCK_ACCESS_FS_MAKE_BLOCK
    | LANDLOCK_ACCESS_FS_MAKE_SYM
)

SYS_LANDLOCK_CREATE_RULESET = 444
SYS_LANDLOCK_ADD_RULE = 445
SYS_LANDLOCK_RESTRICT_SELF = 446
LANDLOCK_CREATE_RULESET_VERSION = 1
LANDLOCK_RULE_PATH_BENEATH = 1
PR_SET_NO_NEW_PRIVS = 38
_NESTED_RESTRICT_ERRNOS = frozenset({
    errno.ENOSYS,
    errno.EOPNOTSUPP,
    errno.EPERM,
    errno.EACCES,
    errno.EINVAL,
})

_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_PROFILE_RE = re.compile(r"^urn:mandala:runner-profile:[a-z0-9][a-z0-9._-]*$")
_ERRNO_NAME_RE = re.compile(r"\b(EACCES|EROFS)\b")
_ERRNO_BRACKET_RE = re.compile(r"\[Errno\s+(\d+)\]")
_ERRNO_EQ_RE = re.compile(r"\berrno\s*[=:]\s*(\d+)\b")
_TOKEN_VALUE_RE = re.compile(
    r"^(?:ghp_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}"
    r"|sk-(?:ant-)?[A-Za-z0-9_\-]{10,}|AKIA[0-9A-Z]{16}"
    r"|hf_[A-Za-z0-9]{10,}|xox[baprs]-[A-Za-z0-9-]{10,})$"
)
_URL_USERINFO_RE = re.compile(r"[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@", re.IGNORECASE)

_SECRET_EXACT = frozenset({
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GITLAB_TOKEN",
    "NPM_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "SECRET",
    "SECRET_KEY",
    "TOKEN",
    "PASSWORD",
    "API_KEY",
    "DATABASE_URL",
})
_SECRET_SUFFIXES = (
    "_SECRET",
    "_TOKEN",
    "_PASSWORD",
    "_PASSWD",
    "_API_KEY",
    "_ACCESS_KEY",
    "_PRIVATE_KEY",
    "_CREDENTIAL",
    "_CREDENTIALS",
    "_SESSION_TOKEN",
)
_SECRET_PREFIXES = ("SECRET_",)
_OPERATIONAL_ENV = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "LC_MESSAGES",
    "TZ",
    "TMPDIR",
    "PWD",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "WM_SANDBOXED",
    "PYTHONPATH",
    "PYTHONNOUSERSITE",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONHASHSEED",
})

_KERNEL_BLOCK_ERRNOS = {
    errno.EACCES: "EACCES",
    errno.EROFS: "EROFS",
}


class AirlockError(ValueError):
    """Fail-closed airlock construction or attestation error."""


class LandlockUnavailable(AirlockError):
    """The kernel or a parent sandbox refused a nested Landlock domain."""

    def __init__(self, message: str, *, errno_value: int | None = None):
        super().__init__(message)
        self.errno = errno_value


class AttestationSchemaError(AirlockError):
    """A continuity-receipt/0.5 airlock attestation failed schema checks."""

    def __init__(self, message: str, *, field: str):
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class ConfinementClassification:
    kernel_blocked: bool
    errno: int | None
    errno_name: str | None
    reason: str


@dataclass(frozen=True)
class AirlockInvocation:
    argv: tuple[str, ...]
    env: dict[str, str]
    sandbox_class: str
    net: str


@dataclass(frozen=True)
class ControlOutcome:
    created: bool
    exit_code: int
    errno: int | None
    stderr: str


@dataclass(frozen=True)
class PairedControlReport:
    abi_version: int
    unconfined: ControlOutcome
    confined: ControlOutcome
    policy: dict


def _require_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AirlockError(f"{name} must be an int")
    return value


def _parse_explicit_errno(stderr: str) -> int | None:
    """Return one explicit EACCES/EROFS errno, or None when the text is not one."""
    found: set[int] = set()
    name_to_errno = {"EACCES": errno.EACCES, "EROFS": errno.EROFS}
    for match in _ERRNO_NAME_RE.finditer(stderr):
        found.add(name_to_errno[match.group(1)])
    number_to_errno = {errno.EACCES: errno.EACCES, errno.EROFS: errno.EROFS}
    for pattern in (_ERRNO_BRACKET_RE, _ERRNO_EQ_RE):
        for match in pattern.finditer(stderr):
            number = int(match.group(1))
            if number in number_to_errno:
                found.add(number)
    if len(found) == 1:
        return found.pop()
    if len(found) > 1:
        return -1
    return None


def classify_confinement_errno(
    *,
    exit_code: int,
    errno_value: int | None = None,
    stderr: str | bytes = "",
) -> ConfinementClassification:
    """Classify a confinement probe from an explicit errno, never from exit status.

    ``exit_code`` is recorded only so callers can show that a generic nonzero
    status (or an exit status numerically equal to 13 or 30) is not a kernel
    block. ``kernel_blocked`` is true only for errno ``EACCES`` or ``EROFS``.
    """
    exit_code = _require_int("exit_code", exit_code)
    if errno_value is not None:
        errno_value = _require_int("errno_value", errno_value)
        if errno_value < 0:
            raise AirlockError("errno_value must be >= 0")
    if isinstance(stderr, bytes):
        text = stderr.decode("utf-8", "replace")
    elif isinstance(stderr, str):
        text = stderr
    else:
        raise AirlockError("stderr must be str or bytes")

    parsed = _parse_explicit_errno(text) if text else None
    if parsed == -1 or (
        errno_value is not None and parsed is not None and parsed != errno_value
    ):
        return ConfinementClassification(False, None, None, "conflicting-errno-evidence")

    chosen = errno_value if errno_value is not None else parsed
    if chosen in _KERNEL_BLOCK_ERRNOS:
        name = _KERNEL_BLOCK_ERRNOS[chosen]
        return ConfinementClassification(True, chosen, name, f"explicit-{name}")
    if chosen is None:
        reason = "success-without-errno" if exit_code == 0 else "generic-nonzero-exit"
        return ConfinementClassification(False, None, None, reason)
    if chosen == 0:
        return ConfinementClassification(False, 0, None, "success-without-errno")
    return ConfinementClassification(False, chosen, errno.errorcode.get(chosen), "non-blocking-errno")


def _fs_handled_mask(abi: int) -> int:
    mask = _FS_ABI1
    if abi >= 2:
        mask |= LANDLOCK_ACCESS_FS_REFER
    if abi >= 3:
        mask |= LANDLOCK_ACCESS_FS_TRUNCATE
    if abi >= 5:
        mask |= LANDLOCK_ACCESS_FS_IOCTL_DEV
    return mask


def _rw_allowed_mask(abi: int) -> int:
    mask = (
        _RO_ACCESS
        | LANDLOCK_ACCESS_FS_WRITE_FILE
        | LANDLOCK_ACCESS_FS_REMOVE_FILE
        | LANDLOCK_ACCESS_FS_REMOVE_DIR
        | LANDLOCK_ACCESS_FS_MAKE_REG
        | LANDLOCK_ACCESS_FS_MAKE_DIR
    )
    if abi >= 2:
        mask |= LANDLOCK_ACCESS_FS_REFER
    if abi >= 3:
        mask |= LANDLOCK_ACCESS_FS_TRUNCATE
    return mask


def _ruleset_attr_size(abi: int) -> int:
    if abi >= 6:
        return 24
    if abi >= 4:
        return 16
    return 8


def _check_path(path: object) -> str:
    if not isinstance(path, str) or not path or "\x00" in path:
        raise AirlockError("landlock path must be a nonempty string without NUL")
    if not path.startswith("/") or path.startswith("//"):
        raise AirlockError(f"landlock path must be absolute: {path!r}")
    return path


def build_landlock_policy(
    *,
    abi_version: int,
    read_only: Sequence[str] = (),
    read_write: Sequence[str] = (),
    net_none: bool = True,
) -> dict:
    """Build a deny-by-default Landlock ruleset description.

    Read-only hierarchies receive only ``READ_FILE|READ_DIR``. ``net_none``
    handles TCP bind and connect and adds no port rules, which is what makes
    ``--net=none`` enforceable. ABI versions below 4 cannot express that, so
    the builder refuses rather than emitting an unenforced network claim.
    """
    abi = _require_int("abi_version", abi_version)
    if not isinstance(net_none, bool):
        raise AirlockError("net_none must be a bool")
    if abi < 1 or abi > MAX_LANDLOCK_ABI:
        raise AirlockError(f"unsupported Landlock ABI {abi}; supported range is 1..{MAX_LANDLOCK_ABI}")
    if net_none and abi < 4:
        raise AirlockError(
            "Landlock ABI < 4 cannot express --net=none; refusing a policy that would leave TCP unhandled"
        )

    handled_fs = _fs_handled_mask(abi)
    ro_allowed = _RO_ACCESS
    rw_allowed = _rw_allowed_mask(abi)
    if ro_allowed & _WRITE_BITS:
        raise AirlockError("read-only mask includes a write bit")
    if (ro_allowed | rw_allowed) & ~handled_fs:
        raise AirlockError("allowed access is not a subset of handled access")

    seen: set[str] = set()
    rules: list[dict] = []
    for mode, paths, allowed in (
        ("ro", read_only, ro_allowed),
        ("rw", read_write, rw_allowed),
    ):
        for raw in paths:
            path = _check_path(raw)
            if path in seen:
                raise AirlockError(f"duplicate landlock path: {path}")
            seen.add(path)
            rules.append({
                "path": path,
                "mode": mode,
                "allowed_access_fs": allowed,
            })

    handled_net = 0
    net = "unhandled"
    if net_none:
        handled_net = LANDLOCK_ACCESS_NET_BIND_TCP | LANDLOCK_ACCESS_NET_CONNECT_TCP
        net = "none"
    scoped = 0
    if abi >= 6:
        scoped = LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET | LANDLOCK_SCOPE_SIGNAL

    return {
        "schema": POLICY_SCHEMA,
        "abi_version": abi,
        "handled_access_fs": handled_fs,
        "handled_access_net": handled_net,
        "scoped": scoped,
        "ruleset_attr_size": _ruleset_attr_size(abi),
        "net": net,
        "net_rules": [],
        "rules": rules,
        "no_new_privs": True,
    }


def _is_secret_name(name: str) -> bool:
    upper = name.upper()
    if upper in _SECRET_EXACT:
        return True
    if upper.startswith(_SECRET_PREFIXES) or upper.endswith(_SECRET_SUFFIXES):
        return True
    return False


def _is_secret_value(value: str) -> bool:
    return _TOKEN_VALUE_RE.fullmatch(value) is not None or _URL_USERINFO_RE.search(value) is not None


def scrub_secret_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """Return a new environment with secret names and token-shaped values removed.

    Operational names such as ``PATH`` and ``LANG`` are kept unless the value
    itself is a token or a URL with embedded userinfo. Other non-secret
    names are kept too. The input mapping is not modified. Secret values are
    never copied into the result or into errors.
    """
    if env is None:
        return {}
    if not isinstance(env, Mapping):
        raise AirlockError("env must be a mapping")
    cleaned: dict[str, str] = {}
    for key, value in env.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise AirlockError("environment keys and values must be strings")
        if key in _OPERATIONAL_ENV and _is_secret_name(key):
            raise AirlockError("operational environment name collides with the secret denylist")
        if _is_secret_name(key) or _is_secret_value(value):
            continue
        cleaned[key] = value
    return cleaned


def _check_argv_text(label: str, value: object) -> str:
    if not isinstance(value, str) or value == "" or "\x00" in value:
        raise AirlockError(f"{label} must be a nonempty string without NUL")
    return value


def build_airlock_invocation(
    *,
    sandbox_class: str,
    program: str,
    args: Sequence[str] = (),
    workspace: str,
    rw: bool = False,
    net: bool = False,
    env: Mapping[str, str] | None = None,
) -> AirlockInvocation:
    """Construct a default-deny airlock argv and a scrubbed environment.

    ``net=False`` places a single ``--net=none`` element in ``argv``. Arguments
    are appended as separate elements and are never joined into a shell string.
    Environment values are not copied onto ``argv``.
    """
    if sandbox_class not in AIRLOCK_SANDBOX_CLASSES:
        raise AirlockError(f"unsupported sandbox_class: {sandbox_class!r}")
    if not isinstance(rw, bool) or not isinstance(net, bool):
        raise AirlockError("rw and net must be bools")
    program = _check_argv_text("program", program)
    workspace = _check_path(workspace)
    argv_args: list[str] = []
    for index, arg in enumerate(args):
        if not isinstance(arg, str) or "\x00" in arg:
            raise AirlockError(f"args[{index}] must be a string without NUL")
        argv_args.append(arg)
    scrubbed = scrub_secret_env(env)

    if sandbox_class == "bwrap":
        bind = "--bind" if rw else "--ro-bind"
        argv = [
            "bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--share-net" if net else "--net=none",
            bind,
            workspace,
            "/workspace",
            "--",
            program,
            *argv_args,
        ]
    else:
        envelope = {
            "schema": "wm-sandbox-exec-v1",
            "program": program,
            "args": argv_args,
            "net": net,
            "workspace": workspace,
            "rw": rw,
        }
        argv = [
            "mandala-sandbox-landlock",
            "--net" if net else "--net=none",
            "--exec",
            json.dumps(envelope, separators=(",", ":"), ensure_ascii=False),
        ]
    return AirlockInvocation(
        argv=tuple(argv),
        env=scrubbed,
        sandbox_class=sandbox_class,
        net="granted" if net else "none",
    )


def _require_sha256(field: str, value: object) -> str:
    if not isinstance(value, str) or _DIGEST_RE.fullmatch(value) is None:
        raise AttestationSchemaError(
            f"{field} must be sha256:<64 lowercase hex>",
            field=field,
        )
    return value


def validate_continuity_receipt_attestation(bundle: Mapping) -> dict:
    """Assert a continuity-receipt/0.5 ``runner_profile`` and airlock class.

    Admitted ``sandbox_class`` values are ``landlock`` and ``bwrap``. The
    ``runner_profile`` object is exactly ``profile_id``, ``executable_digest``,
    and ``invocation_digest``, and the profile id must belong to that class.
    """
    if not isinstance(bundle, Mapping):
        raise AttestationSchemaError("bundle must be an object", field="bundle")
    if bundle.get("spec") != RECEIPT_SPEC:
        raise AttestationSchemaError(
            f"bundle spec must be {RECEIPT_SPEC}",
            field="spec",
        )
    receipts = bundle.get("receipts")
    if not isinstance(receipts, list) or not receipts:
        raise AttestationSchemaError("bundle receipts must be a non-empty list", field="receipts")

    executions = []
    for index, receipt in enumerate(receipts):
        if not isinstance(receipt, Mapping):
            raise AttestationSchemaError(f"receipts[{index}] must be an object", field="receipts")
        if receipt.get("spec") != RECEIPT_SPEC:
            raise AttestationSchemaError(
                f"receipts[{index}].spec must be {RECEIPT_SPEC}",
                field="receipts.spec",
            )
        if receipt.get("type") == "task.execution":
            executions.append(receipt)
    if len(executions) != 1:
        raise AttestationSchemaError(
            "bundle must contain exactly one task.execution receipt",
            field="task.execution",
        )
    body = executions[0].get("body")
    if not isinstance(body, Mapping):
        raise AttestationSchemaError("task.execution body must be an object", field="body")

    sandbox_class = body.get("sandbox_class")
    if sandbox_class not in AIRLOCK_SANDBOX_CLASSES:
        raise AttestationSchemaError(
            "sandbox_class must be landlock or bwrap",
            field="sandbox_class",
        )
    profile = body.get("runner_profile")
    if not isinstance(profile, Mapping):
        raise AttestationSchemaError("runner_profile must be an object", field="runner_profile")
    if set(profile) != RUNNER_PROFILE_KEYS:
        raise AttestationSchemaError(
            "runner_profile keys must be exactly profile_id, executable_digest, invocation_digest",
            field="runner_profile",
        )
    profile_id = profile.get("profile_id")
    if not isinstance(profile_id, str) or _PROFILE_RE.fullmatch(profile_id) is None:
        raise AttestationSchemaError("profile_id is not a mandala runner-profile URN", field="profile_id")
    if profile_id not in AIRLOCK_PROFILE_IDS[sandbox_class]:
        raise AttestationSchemaError(
            f"profile_id {profile_id} does not belong to sandbox_class {sandbox_class}",
            field="profile_id",
        )
    _require_sha256("executable_digest", profile.get("executable_digest"))
    _require_sha256("invocation_digest", profile.get("invocation_digest"))
    return {
        "spec": RECEIPT_SPEC,
        "sandbox_class": sandbox_class,
        "runner_profile": {
            "profile_id": profile_id,
            "executable_digest": profile["executable_digest"],
            "invocation_digest": profile["invocation_digest"],
        },
    }


def _libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return libc


def _syscall_result(rc: int) -> tuple[int, int | None]:
    if rc < 0:
        return -1, ctypes.get_errno() or errno.EINVAL
    return int(rc), None


def probe_landlock_abi() -> tuple[int | None, int | None]:
    """Return ``(abi, None)`` or ``(None, errno)`` from ``landlock_create_ruleset``."""
    if sys.platform != "linux":
        return None, errno.ENOSYS
    try:
        libc = _libc()
        rc = libc.syscall(
            ctypes.c_long(SYS_LANDLOCK_CREATE_RULESET),
            ctypes.c_void_p(None),
            ctypes.c_size_t(0),
            ctypes.c_uint32(LANDLOCK_CREATE_RULESET_VERSION),
        )
    except (OSError, AttributeError) as exc:
        err = getattr(exc, "errno", None) or errno.ENOSYS
        return None, int(err)
    abi, err = _syscall_result(rc)
    if err is not None:
        return None, err
    if abi < 1:
        return None, errno.EOPNOTSUPP
    return abi, None


class _PathBeneath(ctypes.Structure):
    _pack_ = 1
    _fields_ = (
        ("allowed_access", ctypes.c_uint64),
        ("parent_fd", ctypes.c_int32),
    )


def _raise_if_restricted(action: str, err: int) -> None:
    if err in _NESTED_RESTRICT_ERRNOS:
        raise LandlockUnavailable(
            f"{action} refused (errno={err} {errno.errorcode.get(err, '')}); "
            "kernel or parent sandbox restricts nested Landlock",
            errno_value=err,
        )
    raise LandlockUnavailable(f"{action} failed: errno={err}", errno_value=err)


def _apply_policy_and_write(target: str) -> tuple[int, dict]:
    abi, abi_err = probe_landlock_abi()
    if abi is None:
        raise LandlockUnavailable(
            f"landlock ABI unavailable (errno={abi_err})",
            errno_value=abi_err,
        )
    if abi > MAX_LANDLOCK_ABI:
        raise LandlockUnavailable(
            f"landlock ABI {abi} is newer than the airlock policy ceiling {MAX_LANDLOCK_ABI}",
            errno_value=errno.EINVAL,
        )
    parent = os.path.dirname(os.path.abspath(target))
    policy = build_landlock_policy(
        abi_version=abi,
        read_only=[parent],
        read_write=[],
        net_none=True,
    )
    parent_fd = os.open(parent, os.O_PATH | os.O_CLOEXEC)
    try:
        buf = (ctypes.c_uint64 * (policy["ruleset_attr_size"] // 8))()
        buf[0] = policy["handled_access_fs"]
        if policy["ruleset_attr_size"] >= 16:
            buf[1] = policy["handled_access_net"]
        if policy["ruleset_attr_size"] >= 24:
            buf[2] = policy["scoped"]
        libc = _libc()
        rc = libc.syscall(
            ctypes.c_long(SYS_LANDLOCK_CREATE_RULESET),
            ctypes.c_void_p(ctypes.addressof(buf)),
            ctypes.c_size_t(policy["ruleset_attr_size"]),
            ctypes.c_uint32(0),
        )
        ruleset_fd, err = _syscall_result(rc)
        if err is not None:
            _raise_if_restricted("landlock_create_ruleset", err)
        try:
            rule = _PathBeneath(
                allowed_access=policy["rules"][0]["allowed_access_fs"],
                parent_fd=parent_fd,
            )
            rc = libc.syscall(
                ctypes.c_long(SYS_LANDLOCK_ADD_RULE),
                ctypes.c_int(ruleset_fd),
                ctypes.c_int(LANDLOCK_RULE_PATH_BENEATH),
                ctypes.c_void_p(ctypes.addressof(rule)),
                ctypes.c_uint32(0),
            )
            _, err = _syscall_result(rc)
            if err is not None:
                _raise_if_restricted("landlock_add_rule", err)
            libc.prctl.restype = ctypes.c_int
            if libc.prctl(
                ctypes.c_int(PR_SET_NO_NEW_PRIVS),
                ctypes.c_ulong(1),
                ctypes.c_ulong(0),
                ctypes.c_ulong(0),
                ctypes.c_ulong(0),
            ) != 0:
                err = ctypes.get_errno() or errno.EPERM
                _raise_if_restricted("prctl(PR_SET_NO_NEW_PRIVS)", err)
            rc = libc.syscall(
                ctypes.c_long(SYS_LANDLOCK_RESTRICT_SELF),
                ctypes.c_int(ruleset_fd),
                ctypes.c_uint32(0),
            )
            _, err = _syscall_result(rc)
            if err is not None:
                _raise_if_restricted("landlock_restrict_self", err)
        finally:
            os.close(ruleset_fd)
    finally:
        os.close(parent_fd)

    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        return int(exc.errno or 0), policy
    os.close(fd)
    return 0, policy


def confined_probe_main(target: str) -> None:
    """Child entry: apply a read-only Landlock domain and attempt to create ``target``."""
    try:
        errno_value, policy = _apply_policy_and_write(target)
        payload: dict = {
            "skipped": False,
            "errno": errno_value,
            "abi_version": policy["abi_version"],
            "policy": policy,
        }
    except LandlockUnavailable as exc:
        payload = {"skipped": True, "errno": exc.errno, "reason": str(exc)}
    sys.stdout.write(json.dumps(payload))
    sys.stdout.flush()
    os._exit(0)


def _package_root() -> Path:
    return Path(__file__).resolve().parents[1]


def run_paired_landlock_controls(workdir: Path | str) -> PairedControlReport:
    """Positive unconfined create versus negative Landlock-confined create.

    Raises ``LandlockUnavailable`` when the kernel or a parent bwrap/Landlock
    domain refuses the nested ruleset. The confined child always exits 0 after
    writing a JSON errno report, so a generic wait status cannot be mistaken
    for ``EACCES`` or ``EROFS``.
    """
    root = Path(workdir)
    unconfined_path = root / "unconfined-pass.txt"
    try:
        unconfined_path.write_text("ok\n", encoding="utf-8")
    except OSError as exc:
        raise AirlockError(
            f"unconfined positive control could not create a file: errno={exc.errno}"
        ) from exc
    unconfined = ControlOutcome(
        created=unconfined_path.is_file(),
        exit_code=0,
        errno=None,
        stderr="",
    )

    confined_path = root / "confined-deny.txt"
    env = os.environ.copy()
    root_str = str(_package_root())
    previous = env.get("PYTHONPATH")
    env["PYTHONPATH"] = root_str if not previous else root_str + os.pathsep + previous
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from gate_lite.landlock_airlock import confined_probe_main; "
            "confined_probe_main(sys.argv[1])",
            str(confined_path),
        ],
        cwd=root_str,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise AirlockError(
            "confined probe harness failed "
            f"(exit={proc.returncode}, stderr={proc.stderr.strip()[:240]})"
        )
    try:
        report = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AirlockError("confined probe returned non-JSON stdout") from exc
    if report.get("skipped"):
        raise LandlockUnavailable(
            str(report.get("reason") or "nested Landlock restricted"),
            errno_value=report.get("errno") if isinstance(report.get("errno"), int) else None,
        )
    errno_value = report.get("errno")
    if isinstance(errno_value, bool) or not isinstance(errno_value, int):
        raise AirlockError("confined probe errno missing")
    policy = report.get("policy")
    if not isinstance(policy, dict):
        raise AirlockError("confined probe policy missing")
    return PairedControlReport(
        abi_version=int(report["abi_version"]),
        unconfined=unconfined,
        confined=ControlOutcome(
            created=confined_path.exists(),
            exit_code=proc.returncode,
            errno=errno_value,
            stderr=proc.stderr,
        ),
        policy=policy,
    )
