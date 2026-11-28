"""Ed25519 AgentIdentityToken & attenuated DelegationProof verification (`DIR-02` §3).

Enforces strictly attenuating capability chains across multi-hop agent delegations:
  - Depth 0 (`AgentIdentityToken`): signed by a trusted Sovereign Root DID.
  - Depth 1..3 (`DelegationProof`): signed by parent subject DID, chained via
    `parent_digest`, with `depth <= MAX_DELEGATION_DEPTH (3)`, monotonic expiry
    (`child.expires_at <= parent.expires_at`), and non-escalating capabilities
    (`child.capabilities ⊆ parent.capabilities`).
"""
from __future__ import annotations

import posixpath
import time
import uuid
from typing import Any

from continuity_receipt import keys
from continuity_receipt.canon import canonical_bytes, sha256_prefixed

IDENTITY_SCHEMA = "mandala.identity.v1"
DELEGATION_SCHEMA = "mandala.delegation.v1"
MAX_DELEGATION_DEPTH = 3


class DelegationError(PermissionError):
    """Fail-closed identity or capability delegation verification error."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _norm_fs_path(path: str) -> str:
    cleaned = str(path or "").strip().replace("\\", "/")
    if not cleaned or "\x00" in cleaned or ".." in cleaned.split("/"):
        raise DelegationError("invalid_capability", f"invalid filesystem capability path: {path!r}")
    norm = posixpath.normpath(cleaned)
    return norm if norm.startswith("/") else "/" + norm.lstrip("/")


def _path_within(child: str, parent: str) -> bool:
    c = _norm_fs_path(child)
    p = _norm_fs_path(parent)
    if p == "/":
        return True
    return c == p or c.startswith(p + "/")


def capability_permitted_by(child_cap: str, parent_cap: str) -> bool:
    """Return True iff `child_cap` is equal to or strictly attenuated from `parent_cap`."""
    if not isinstance(child_cap, str) or not isinstance(parent_cap, str):
        return False
    c = child_cap.strip()
    p = parent_cap.strip()
    if not c or not p:
        return False
    if c == p:
        return True

    # Filesystem capabilities: fs:rw:<path> permits fs:rw:<subpath> and fs:ro:<subpath>;
    # fs:ro:<path> permits ONLY fs:ro:<subpath> (never escalates to rw).
    if c.startswith("fs:") and p.startswith("fs:"):
        c_parts = c.split(":", 2)
        p_parts = p.split(":", 2)
        if len(c_parts) == 3 and len(p_parts) == 3:
            _, c_mode, c_path = c_parts
            _, p_mode, p_path = p_parts
            if c_mode not in ("ro", "rw") or p_mode not in ("ro", "rw"):
                return False
            if p_mode == "ro" and c_mode == "rw":
                return False
            try:
                return _path_within(c_path, p_path)
            except DelegationError:
                return False

    # Network capabilities: net:allow:* permits net:allow:<host> and net:deny;
    # net:allow:<host> permits net:deny; net:deny never widens.
    if c.startswith("net:") and p.startswith("net:"):
        if c == "net:deny":
            return True
        if p == "net:allow:*" and c.startswith("net:allow:"):
            return True
        return False

    # Action capabilities: action:mandala.* permits action:mandala.<op>; action:* permits any action:*.
    if c.startswith("action:") and p.startswith("action:"):
        if p == "action:*":
            return True
        if p.endswith(".*"):
            prefix = p[:-1]  # keep trailing dot
            return c.startswith(prefix) and len(c) > len(prefix)
        return False

    return False


def capabilities_subset(child_caps: list[str], parent_caps: list[str]) -> bool:
    """Return True iff every capability in `child_caps` is permitted by at least one parent capability."""
    if not isinstance(child_caps, list) or not isinstance(parent_caps, list):
        return False
    if not child_caps:
        return False
    return all(any(capability_permitted_by(c, p) for p in parent_caps) for c in child_caps)


def _unsigned_body(link: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in link.items() if k != "signature"}


def link_digest(link: dict[str, Any]) -> str:
    return sha256_prefixed(canonical_bytes(link))


def mint_identity_token(
    root_did: str,
    root_key,
    subject_did: str,
    capabilities: list[str],
    expires_at: int,
    *,
    nonce: str | None = None,
) -> dict[str, Any]:
    """Mint a Depth-0 `AgentIdentityToken` signed by the Sovereign Root key."""
    if not capabilities or not all(isinstance(c, str) and c.strip() for c in capabilities):
        raise DelegationError("invalid_capability", "capabilities must be a non-empty list of strings")
    body = {
        "schema": IDENTITY_SCHEMA,
        "depth": 0,
        "issuer": root_did,
        "subject": subject_did,
        "capabilities": list(capabilities),
        "expires_at": int(expires_at),
        "nonce": nonce or uuid.uuid4().hex,
    }
    sig = keys.sign(root_key, canonical_bytes(body))
    return {**body, "signature": sig}


def delegate_token(
    parent_chain: list[dict[str, Any]],
    parent_key,
    child_did: str,
    capabilities: list[str],
    expires_at: int,
    *,
    nonce: str | None = None,
) -> list[dict[str, Any]]:
    """Append an attenuated `DelegationProof` link signed by `parent_chain[-1].subject`."""
    if not isinstance(parent_chain, list) or not parent_chain:
        raise DelegationError("empty_chain", "parent_chain must be a non-empty list")
    parent = parent_chain[-1]
    parent_depth = int(parent.get("depth", -1))
    next_depth = parent_depth + 1
    if next_depth > MAX_DELEGATION_DEPTH:
        raise DelegationError(
            "delegation_depth_exceeded",
            f"delegation depth {next_depth} exceeds maximum {MAX_DELEGATION_DEPTH}",
        )
    if int(expires_at) > int(parent.get("expires_at", 0)):
        raise DelegationError(
            "expiry_escalation",
            "delegated expiry cannot exceed parent expiry",
        )
    if not capabilities_subset(list(capabilities), list(parent.get("capabilities") or [])):
        raise DelegationError(
            "capability_escalation",
            "delegated capabilities must be a subset of parent capabilities",
        )
    body = {
        "schema": DELEGATION_SCHEMA,
        "depth": next_depth,
        "issuer": parent["subject"],
        "subject": child_did,
        "parent_digest": link_digest(parent),
        "capabilities": list(capabilities),
        "expires_at": int(expires_at),
        "nonce": nonce or uuid.uuid4().hex,
    }
    sig = keys.sign(parent_key, canonical_bytes(body))
    return [*parent_chain, {**body, "signature": sig}]


def verify_delegation_chain(
    chain: Any,
    *,
    trusted_roots: set[str] | list[str] | tuple[str, ...] | None = None,
    required_capability: str | None = None,
    expected_subject: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Verify an Ed25519 identity + delegation chain fail-closed.

    Returns `{root_did, subject_did, depth, effective_capabilities, expires_at, leaf_digest}`.
    """
    if not isinstance(chain, list) or not chain:
        raise DelegationError("empty_chain", "delegation chain must be a non-empty list")
    if len(chain) - 1 > MAX_DELEGATION_DEPTH:
        raise DelegationError(
            "delegation_depth_exceeded",
            f"chain depth {len(chain) - 1} exceeds maximum {MAX_DELEGATION_DEPTH}",
        )
    now_ts = int(time.time()) if now is None else int(now)
    trusted = set(trusted_roots) if trusted_roots is not None else None

    prev_link: dict[str, Any] | None = None
    seen_nonces: set[str] = set()

    for idx, link in enumerate(chain):
        if not isinstance(link, dict):
            raise DelegationError("malformed_link", f"link[{idx}] must be an object")
        expected_schema = IDENTITY_SCHEMA if idx == 0 else DELEGATION_SCHEMA
        if link.get("schema") != expected_schema:
            raise DelegationError("invalid_schema", f"link[{idx}] expected schema {expected_schema!r}")
        if link.get("depth") != idx:
            raise DelegationError("invalid_depth", f"link[{idx}] depth must equal {idx}")

        issuer = link.get("issuer")
        subject = link.get("subject")
        caps = link.get("capabilities")
        exp = link.get("expires_at")
        nonce = link.get("nonce")
        sig = link.get("signature")

        if not all(isinstance(x, str) and x for x in (issuer, subject, nonce, sig)):
            raise DelegationError("malformed_link", f"link[{idx}] missing required string fields")
        if not isinstance(exp, int):
            raise DelegationError("malformed_link", f"link[{idx}] expires_at must be an integer")
        if exp <= now_ts:
            raise DelegationError("token_expired", f"link[{idx}] expired at {exp} <= {now_ts}")
        if nonce in seen_nonces:
            raise DelegationError("nonce_reused", f"duplicate nonce in chain at link[{idx}]")
        seen_nonces.add(nonce)
        if not isinstance(caps, list) or not caps or not all(isinstance(c, str) and c for c in caps):
            raise DelegationError("invalid_capability", f"link[{idx}] capabilities must be non-empty strings")

        if idx == 0:
            if trusted is not None and issuer not in trusted:
                raise DelegationError("untrusted_root", f"root issuer {issuer!r} is not trusted")
        else:
            assert prev_link is not None
            if issuer != prev_link["subject"]:
                raise DelegationError("broken_chain", f"link[{idx}] issuer does not match parent subject")
            if link.get("parent_digest") != link_digest(prev_link):
                raise DelegationError("broken_parent_digest", f"link[{idx}] parent_digest mismatch")
            if exp > int(prev_link["expires_at"]):
                raise DelegationError("expiry_escalation", f"link[{idx}] expiry exceeds parent expiry")
            if not capabilities_subset(caps, prev_link["capabilities"]):
                raise DelegationError(
                    "capability_escalation",
                    f"link[{idx}] escalated capabilities beyond parent",
                )

        try:
            ok = keys.verify(issuer, canonical_bytes(_unsigned_body(link)), sig)
        except Exception as exc:  # noqa: BLE001 - fail closed on malformed key/signature
            raise DelegationError("bad_signature", f"link[{idx}] signature check failed: {exc}") from exc
        if not ok:
            raise DelegationError("bad_signature", f"link[{idx}] Ed25519 signature invalid")

        prev_link = link

    assert prev_link is not None
    if expected_subject is not None and prev_link["subject"] != expected_subject:
        raise DelegationError(
            "subject_mismatch",
            f"leaf subject {prev_link['subject']!r} != expected {expected_subject!r}",
        )
    if required_capability is not None and not any(
        capability_permitted_by(required_capability, c) for c in prev_link["capabilities"]
    ):
        raise DelegationError(
            "capability_denied",
            f"required capability {required_capability!r} not granted by leaf chain",
        )

    return {
        "root_did": chain[0]["issuer"],
        "subject_did": prev_link["subject"],
        "depth": len(chain) - 1,
        "effective_capabilities": list(prev_link["capabilities"]),
        "expires_at": int(prev_link["expires_at"]),
        "leaf_digest": link_digest(prev_link),
    }
