"""Sangha Occupied-Sign lease to Landlock & VFS policy compiler.

Translates active Sangha cooperative concurrency leases into:
  1. Fail-closed `OccupiedScopeError` semantics when another agent holds an
     overlapping writable lease (replacing raw kernel `EACCES` retry loops),
  2. `gate-lite` `pre_command` VFS mount tables (`rw` for caller-owned scopes,
     `ro` for peer-occupied scopes), and
  3. Deterministic Linux Landlock (`wm-sandbox`) CLI flags (`--ro`, `--rw`).
"""
from __future__ import annotations

import posixpath
import time
from typing import Any


def _norm_scope(path: str) -> str:
    cleaned = str(path or "").strip().replace("\\", "/")
    if not cleaned or "\x00" in cleaned:
        raise ValueError("scope path must be a non-empty string without NUL")
    norm = posixpath.normpath(cleaned)
    if norm in ("", ".") or ".." in norm.split("/"):
        raise ValueError(f"invalid or traversing scope path: {path!r}")
    if not norm.startswith("/"):
        norm = "/" + norm.lstrip("/")
    return norm


def _paths_overlap(a: str, b: str) -> bool:
    if a == b:
        return True
    if a == "/" or b == "/":
        return True
    return a.startswith(b + "/") or b.startswith(a + "/")


class OccupiedScopeError(PermissionError):
    """Semantic Mandala Kekkai 'Occupied Sign' concurrency semaphore refusal."""

    code = "scope_occupied"

    def __init__(
        self,
        *,
        requested_scope: str,
        occupant: str,
        claim_id: str,
        held_scope: str,
        intent: str = "",
        remaining_s: int = 0,
    ):
        self.requested_scope = requested_scope
        self.occupant = occupant
        self.claim_id = claim_id
        self.held_scope = held_scope
        self.intent = intent
        self.remaining_s = max(0, int(remaining_s))
        super().__init__(
            f"OCCUPIED (MANDALA KEKKAI): scope {requested_scope!r} overlaps active claim "
            f"{claim_id!r} by {occupant!r} on {held_scope!r} ({self.remaining_s}s remaining)"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "error": self.code,
            "requested_scope": self.requested_scope,
            "held_scope": self.held_scope,
            "occupant": self.occupant,
            "claim_id": self.claim_id,
            "intent": self.intent,
            "remaining_s": self.remaining_s,
            "actions": [
                {"id": "wait", "cmd": f"sangha claim --scope {self.held_scope} --wait"},
                {"id": "ping", "cmd": f"sangha post --target {self.occupant} --title Sync"},
                {"id": "fork", "cmd": "git worktree add <shadow-dir>"},
            ],
        }


def compile_sangha_leases(
    claims: list[dict[str, Any]],
    *,
    agent_id: str,
    requested_write_scopes: list[str] | tuple[str, ...] = (),
    requested_read_scopes: list[str] | tuple[str, ...] = (),
    base_ro_paths: tuple[str, ...] = (
        "/usr",
        "/lib",
        "/lib64",
        "/bin",
        "/sbin",
        "/etc/ssl",
        "/etc/resolv.conf",
    ),
    allow_net: bool = False,
    now: int | None = None,
) -> dict[str, Any]:
    """Compile active Sangha claims into VFS mounts + Landlock (`wm-sandbox`) flags.

    Raises `OccupiedScopeError` if any requested write scope overlaps a live,
    non-expired writable claim held by a different occupant.
    """
    if not agent_id or not isinstance(agent_id, str):
        raise ValueError("agent_id must be a non-empty string")
    now_epoch = int(time.time()) if now is None else int(now)

    active_claims: list[dict[str, Any]] = []
    for raw in claims or ():
        if not isinstance(raw, dict):
            continue
        exp = raw.get("expires_at")
        if isinstance(exp, (int, float)) and int(exp) <= now_epoch:
            continue
        scope = _norm_scope(str(raw.get("scope") or ""))
        active_claims.append(
            {
                "claim_id": str(raw.get("claim_id") or "claim-unknown"),
                "scope": scope,
                "occupant": str(raw.get("occupant") or ""),
                "mode": str(raw.get("mode") or "rw").lower(),
                "intent": str(raw.get("intent") or ""),
                "expires_at": int(exp) if isinstance(exp, (int, float)) else None,
            }
        )

    req_rw = [_norm_scope(s) for s in requested_write_scopes]
    req_ro = [_norm_scope(s) for s in requested_read_scopes]

    # 1. Enforce Occupied Sign semaphore: reject overlapping peer write leases
    for target in req_rw:
        for claim in active_claims:
            if claim["occupant"] == agent_id:
                continue
            if claim["mode"] != "rw":
                continue
            if _paths_overlap(target, claim["scope"]):
                rem = (claim["expires_at"] - now_epoch) if claim["expires_at"] is not None else 0
                raise OccupiedScopeError(
                    requested_scope=target,
                    occupant=claim["occupant"],
                    claim_id=claim["claim_id"],
                    held_scope=claim["scope"],
                    intent=claim["intent"],
                    remaining_s=rem,
                )

    # 2. Compute deterministic RW and RO path sets
    rw_paths: list[str] = []
    ro_paths: list[str] = list(base_ro_paths)

    for scope in req_rw:
        if scope not in rw_paths:
            rw_paths.append(scope)
    for claim in active_claims:
        if claim["occupant"] == agent_id and claim["mode"] == "rw":
            if claim["scope"] not in rw_paths:
                rw_paths.append(claim["scope"])
        else:
            # Peer claims are read-only so concurrent reads succeed without write collisions
            if claim["scope"] not in ro_paths and claim["scope"] not in rw_paths:
                ro_paths.append(claim["scope"])
    for scope in req_ro:
        if scope not in ro_paths and scope not in rw_paths:
            ro_paths.append(scope)

    # 3. Synthesize `gate-lite` VFS table (host_handle separated from public claims by validate_vfs)
    vfs_mounts: list[dict[str, str]] = []
    for idx, p in enumerate(rw_paths):
        vfs_mounts.append({"cap": f"sangha-rw-{idx}", "virt": p, "host_handle": f"host://{p}", "mode": "rw"})
    for idx, p in enumerate(ro_paths):
        if p in base_ro_paths:
            continue
        vfs_mounts.append({"cap": f"sangha-ro-{idx}", "virt": p, "host_handle": f"host://{p}", "mode": "ro"})

    # 4. Synthesize Landlock (`wm-sandbox`) CLI flags
    landlock_args: list[str] = []
    if ro_paths:
        landlock_args.extend(["--ro", ":".join(ro_paths)])
    if rw_paths:
        landlock_args.extend(["--rw", ":".join(rw_paths)])
    if allow_net:
        landlock_args.append("--net")

    return {
        "schema": "mandala.sangha_landlock.v1",
        "agent_id": agent_id,
        "rw_paths": rw_paths,
        "ro_paths": ro_paths,
        "vfs": vfs_mounts,
        "policy": {"mode": "strict", "block_credentials": True},
        "wm_sandbox_args": landlock_args,
        "active_peer_claims": [c for c in active_claims if c["occupant"] != agent_id],
    }
