"""Sangha Occupied-Sign lease to Landlock & VFS policy compiler.

Translates active Sangha cooperative concurrency leases into:
  1. Fail-closed `OccupiedScopeError` semantics when another agent holds an
     overlapping writable lease (replacing raw kernel `EACCES` retry loops),
  2. `gate-lite` `pre_command` VFS mount tables (`rw` for caller-owned scopes,
     `ro` for peer-occupied scopes), and
  3. Deterministic Linux Landlock (`wm-sandbox`) CLI flags (`--ro`, `--rw`).
"""
from __future__ import annotations

import datetime
import json
import os
import posixpath
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_SANGHA_URL = os.environ.get("MANDALA_SANGHA_URL", "http://127.0.0.1:8787")
DEFAULT_SANGHA_DB = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")) / "sangha" / "ide_chat.db"
DEFAULT_REPO_ROOT = os.environ.get("MANDALA_REPOS_ROOT", str(Path.home() / "Desktop" / "front burner" / "repos"))


def _parse_expires_epoch(val: Any) -> int | None:
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, str) and val.strip():
        s = val.strip()
        if s.isdigit():
            return int(s)
        try:
            iso = s[:-1] + "+00:00" if s.endswith("Z") else s
            return int(datetime.datetime.fromisoformat(iso).timestamp())
        except ValueError:
            return None
    return None


def normalize_sangha_chat_leases(
    leases: list[dict[str, Any]],
    *,
    repo_root: str = DEFAULT_REPO_ROOT,
) -> list[dict[str, Any]]:
    """Translate Sangha Group Chat (`/api/chat/roster`) leases into `compile_sangha_leases` claims."""
    claims: list[dict[str, Any]] = []
    for idx, lease in enumerate(leases or ()):
        if not isinstance(lease, dict):
            continue
        res = str(lease.get("resource") or "").strip()
        if not res:
            continue
        scopes: list[str] = []
        if res.startswith("repo:"):
            repo_name = res.split(":", 1)[1].strip("/")
            if repo_name:
                scopes.append(posixpath.join(repo_root, repo_name))
                scopes.append(f"/repo/{repo_name}")
        elif res.startswith("path:"):
            p = res.split(":", 1)[1].strip()
            if p:
                scopes.append(p)
        elif res.startswith("/"):
            scopes.append(res)
        else:
            # Non-filesystem hardware/service leases (e.g. colab:clmc428) become virtual `/resource/<name>`
            scopes.append("/resource/" + res.replace(":", "/"))

        alias = str(lease.get("owner_alias") or "").strip()
        cid = str(lease.get("owner_cid") or "").strip()
        occupant = f"@{alias}" if alias and not alias.startswith("@") else (alias or cid or "unknown")
        exp = _parse_expires_epoch(lease.get("expires_at"))
        for s_idx, scope in enumerate(scopes):
            claims.append(
                {
                    "claim_id": f"sangha-lease-{idx}-{s_idx}:{res}",
                    "scope": scope,
                    "occupant": occupant,
                    "occupant_cid": cid,
                    "mode": "rw",
                    "intent": str(lease.get("intent") or res),
                    "expires_at": exp,
                }
            )
    return claims


def fetch_live_sangha_leases(
    base_url: str | None = None,
    *,
    timeout_s: float = 1.0,
    repo_root: str = DEFAULT_REPO_ROOT,
    db_path: Path | str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch live leases from local Sangha SQLite DB (read-only, <1ms) or HTTP `/api/chat/roster`."""
    t0 = time.perf_counter()
    # Fast path: read-only local SQLite DB when no explicit remote base_url was requested
    local_db = Path(db_path).expanduser() if db_path is not None else DEFAULT_SANGHA_DB
    if base_url is None and local_db.is_file():
        try:
            con = sqlite3.connect(f"file:{local_db}?mode=ro", uri=True, timeout=timeout_s)
            con.row_factory = sqlite3.Row
            try:
                rows = con.execute(
                    "SELECT resource, owner_cid, owner_alias, intent, expires_at FROM leases ORDER BY acquired_at DESC"
                ).fetchall()
                raw_leases = [dict(r) for r in rows]
            finally:
                con.close()
            claims = normalize_sangha_chat_leases(raw_leases, repo_root=repo_root)
            return claims, {
                "feed_ok": True,
                "source": "sqlite_ro",
                "path": str(local_db),
                "active_leases": len(raw_leases),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        except (OSError, sqlite3.Error):
            pass

    url = (base_url or DEFAULT_SANGHA_URL).rstrip("/") + "/api/chat/roster"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        raw_leases = data.get("leases") if isinstance(data, dict) else []
        sessions = data.get("sessions") if isinstance(data, dict) else []
        claims = normalize_sangha_chat_leases(raw_leases or [], repo_root=repo_root)
        return claims, {
            "feed_ok": True,
            "source": "http_roster",
            "url": url,
            "active_leases": len(raw_leases or []),
            "active_sessions": len(sessions or []),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }
    except (OSError, ValueError, urllib.error.URLError) as exc:
        return [], {
            "feed_ok": False,
            "source": "http_roster",
            "url": url,
            "active_leases": 0,
            "active_sessions": 0,
            "error": str(exc),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }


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
                "occupant_cid": str(raw.get("occupant_cid") or ""),
                "mode": str(raw.get("mode") or "rw").lower(),
                "intent": str(raw.get("intent") or ""),
                "expires_at": int(exp) if isinstance(exp, (int, float)) else None,
            }
        )

    def _is_same_agent(claim: dict[str, Any]) -> bool:
        occ = claim["occupant"]
        cid = claim.get("occupant_cid") or ""
        norm_agent = agent_id.lstrip("@")
        return (
            occ == agent_id
            or occ.lstrip("@") == norm_agent
            or (bool(cid) and (cid == agent_id or cid.startswith(norm_agent) or agent_id.startswith(cid[:8])))
        )

    req_rw = [_norm_scope(s) for s in requested_write_scopes]
    req_ro = [_norm_scope(s) for s in requested_read_scopes]

    # 1. Enforce Occupied Sign semaphore: reject overlapping peer write leases
    for target in req_rw:
        for claim in active_claims:
            if _is_same_agent(claim):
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
        if _is_same_agent(claim) and claim["mode"] == "rw":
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
