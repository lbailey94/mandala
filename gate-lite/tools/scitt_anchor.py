#!/usr/bin/env python3
"""Offline-verifiable SCITT-style append-only transparency log for CPR chain_head.

Closes the B3 host-root rollback assumption by binding:
  {schema, chain_head, spec_version, run_id, issued_at, tree_index}
into an append-only SHA-256 Merkle log (RFC 9162 domain separation) signed with
an Ed25519 log key.

Verification runs completely offline and fails closed on:
  - invalid Ed25519 log signature (or wrong pinned log DID)
  - invalid Merkle inclusion proof
  - mismatched pinned log root
  - rollback (`tree_size < min_tree_size` or stale/different `expected_head`)
  - tampered entry payload or `chain_head`
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cryptography.exceptions import InvalidSignature  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from continuity_receipt.canon import canonical_bytes  # noqa: E402
from continuity_receipt.keys import (  # noqa: E402
    b64u,
    b64u_decode,
    did_key_to_pubkey,
    private_from_raw,
    private_raw,
    pubkey_to_did_key,
)

SCITT_SCHEMA = "scitt.chain_head.v1"
STH_DOMAIN = b"scitt.sth.v1|"


def _rfc3339_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def leaf_hash(data: bytes) -> bytes:
    """RFC 9162 leaf hash: SHA-256(0x00 || data)."""
    return hashlib.sha256(b"\x00" + data).digest()


def node_hash(left: bytes, right: bytes) -> bytes:
    """RFC 9162 interior node hash: SHA-256(0x01 || left || right)."""
    return hashlib.sha256(b"\x01" + left + right).digest()


def _largest_power_of_two_less_than(n: int) -> int:
    k = 1
    while (k << 1) < n:
        k <<= 1
    return k


def merkle_root(leaves: list[bytes]) -> bytes:
    """Compute RFC 9162 Merkle tree hash (MTH) over leaf digests."""
    n = len(leaves)
    if n == 0:
        return hashlib.sha256(b"").digest()
    if n == 1:
        return leaves[0]
    k = _largest_power_of_two_less_than(n)
    return node_hash(merkle_root(leaves[:k]), merkle_root(leaves[k:]))


def merkle_inclusion_proof(leaves: list[bytes], index: int) -> list[dict[str, str]]:
    """Generate RFC 9162 audit path proving `leaves[index]` is in `merkle_root(leaves)`."""
    n = len(leaves)
    if index < 0 or index >= n:
        raise ValueError(f"leaf index {index} out of range for tree size {n}")
    if n == 1:
        return []
    k = _largest_power_of_two_less_than(n)
    if index < k:
        path = merkle_inclusion_proof(leaves[:k], index)
        sibling = merkle_root(leaves[k:])
        path.append({"pos": "right", "hash": "sha256:" + sibling.hex()})
        return path
    path = merkle_inclusion_proof(leaves[k:], index - k)
    sibling = merkle_root(leaves[:k])
    path.append({"pos": "left", "hash": "sha256:" + sibling.hex()})
    return path


def verify_merkle_inclusion(
    leaf_digest: bytes,
    index: int,
    tree_size: int,
    audit_path: list[dict[str, str]],
    expected_root_hex: str,
) -> bool:
    """Verify RFC 9162 Merkle inclusion proof against `expected_root_hex`."""
    if tree_size <= 0 or index < 0 or index >= tree_size:
        return False

    def _expected_depth(n: int, idx: int) -> int:
        if n == 1:
            return 0
        k = _largest_power_of_two_less_than(n)
        if idx < k:
            return 1 + _expected_depth(k, idx)
        return 1 + _expected_depth(n - k, idx - k)

    if len(audit_path) != _expected_depth(tree_size, index):
        return False

    current = leaf_digest
    for step in audit_path:
        if not isinstance(step, dict):
            return False
        pos = step.get("pos")
        h_str = step.get("hash")
        if pos not in ("left", "right") or not isinstance(h_str, str) or not h_str.startswith("sha256:"):
            return False
        try:
            sibling = bytes.fromhex(h_str.split(":", 1)[1])
        except ValueError:
            return False
        if len(sibling) != 32:
            return False
        current = node_hash(sibling, current) if pos == "left" else node_hash(current, sibling)

    return ("sha256:" + current.hex()) == expected_root_hex


def _normalize_head(chain_head: str | dict[str, Any]) -> str:
    if isinstance(chain_head, dict):
        digest = chain_head.get("digest")
        if isinstance(digest, str) and digest:
            return digest
        raise ValueError("chain_head object missing non-empty 'digest'")
    if isinstance(chain_head, str) and chain_head.strip():
        return chain_head.strip()
    raise ValueError("chain_head must be a non-empty string or dict with 'digest'")


def _write_json_atomic(path: Path, data: dict[str, Any], *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


class ScittLog:
    """File-backed append-only SCITT-style Ed25519 Merkle transparency log."""

    def __init__(self, log_dir: Path | str, *, log_id: str = "urn:mandala:scitt-log:local"):
        self.log_dir = Path(log_dir)
        self.log_id = log_id
        self.key_path = self.log_dir / "log_key.raw"
        self.root_path = self.log_dir / "log_root.json"
        self.entries_path = self.log_dir / "entries.jsonl"
        self.receipts_dir = self.log_dir / "receipts"

    def init(self) -> dict[str, Any]:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        if not self.key_path.exists():
            seed = secrets.token_bytes(32)
            self.key_path.write_bytes(seed)
            os.chmod(self.key_path, 0o600)
        if not self.entries_path.exists():
            self.entries_path.write_text("", encoding="utf-8")
        if not self.root_path.exists():
            return self._write_sth([])
        return json.loads(self.root_path.read_text(encoding="utf-8"))

    def _load_key(self) -> Ed25519PrivateKey:
        if not self.key_path.exists():
            self.init()
        return private_from_raw(self.key_path.read_bytes())

    @property
    def log_did(self) -> str:
        priv = self._load_key()
        return pubkey_to_did_key(priv.public_key())

    def _load_entries(self) -> list[dict[str, Any]]:
        if not self.entries_path.exists():
            return []
        out: list[dict[str, Any]] = []
        for line in self.entries_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                out.append(json.loads(line))
        return out

    def _sign_sth(self, payload: dict[str, Any], priv: Ed25519PrivateKey) -> dict[str, Any]:
        msg = STH_DOMAIN + canonical_bytes(payload)
        sig = priv.sign(msg)
        return {
            "payload": payload,
            "log_did": pubkey_to_did_key(priv.public_key()),
            "sig": b64u(sig),
        }

    def _write_sth(self, entries: list[dict[str, Any]]) -> dict[str, Any]:
        priv = self._load_key()
        leaves = [leaf_hash(canonical_bytes(e)) for e in entries]
        root_hex = "sha256:" + merkle_root(leaves).hex()
        sth_payload = {
            "schema": SCITT_SCHEMA,
            "log_id": self.log_id,
            "tree_size": len(entries),
            "merkle_root": root_hex,
            "updated_at": _rfc3339_now(),
        }
        sth = self._sign_sth(sth_payload, priv)
        _write_json_atomic(self.root_path, sth)
        return sth

    def anchor(
        self,
        *,
        chain_head: str | dict[str, Any],
        spec_version: str,
        run_id: str,
        issued_at: str | None = None,
    ) -> dict[str, Any]:
        """Append a `chain_head` commitment to the log and return an offline receipt."""
        self.init()
        head_str = _normalize_head(chain_head)
        entries = self._load_entries()

        # Anti-equivocation: refuse anchoring two different heads under the same run_id
        for existing in entries:
            if existing.get("run_id") == run_id and existing.get("chain_head") != head_str:
                raise ValueError(
                    f"equivocation refused: run_id {run_id!r} already anchored with a different chain_head"
                )

        index = len(entries)
        entry = {
            "schema": SCITT_SCHEMA,
            "chain_head": head_str,
            "spec_version": spec_version,
            "run_id": run_id,
            "issued_at": issued_at or _rfc3339_now(),
            "tree_index": index,
        }
        entries.append(entry)
        with self.entries_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, separators=(",", ":"), sort_keys=True) + "\n")

        sth = self._write_sth(entries)
        leaves = [leaf_hash(canonical_bytes(e)) for e in entries]
        audit_path = merkle_inclusion_proof(leaves, index)

        receipt = {
            "schema": SCITT_SCHEMA,
            "entry": entry,
            "inclusion_proof": {
                "tree_size": sth["payload"]["tree_size"],
                "leaf_index": index,
                "merkle_root": sth["payload"]["merkle_root"],
                "audit_path": audit_path,
            },
            "signed_tree_head": sth,
        }
        out_path = self.receipts_dir / f"{run_id}.scitt.json"
        _write_json_atomic(out_path, receipt)
        return receipt

    def current_root(self) -> dict[str, Any]:
        self.init()
        return json.loads(self.root_path.read_text(encoding="utf-8"))


def verify_scitt_receipt(
    receipt: dict[str, Any],
    *,
    pinned_log_root: str | None = None,
    pinned_log_did: str | None = None,
    expected_head: str | dict[str, Any] | None = None,
    min_tree_size: int | None = None,
) -> dict[str, Any]:
    """Verify a `scitt.chain_head.v1` receipt completely offline (fail-closed)."""
    errors: list[str] = []
    checks = {
        "schema_ok": False,
        "signature_ok": False,
        "inclusion_ok": False,
        "log_root_ok": True,
        "min_tree_size_ok": True,
        "expected_head_ok": True,
    }

    if not isinstance(receipt, dict) or receipt.get("schema") != SCITT_SCHEMA:
        errors.append(f"invalid schema: expected {SCITT_SCHEMA!r}")
        return {"ok": False, "status": "REJECTED", "checks": checks, "errors": errors}
    checks["schema_ok"] = True

    entry = receipt.get("entry")
    proof = receipt.get("inclusion_proof")
    sth = receipt.get("signed_tree_head")
    if not isinstance(entry, dict) or not isinstance(proof, dict) or not isinstance(sth, dict):
        errors.append("missing entry, inclusion_proof, or signed_tree_head")
        return {"ok": False, "status": "REJECTED", "checks": checks, "errors": errors}

    sth_payload = sth.get("payload")
    log_did = sth.get("log_did")
    sig_b64 = sth.get("sig")
    if not isinstance(sth_payload, dict) or not isinstance(log_did, str) or not isinstance(sig_b64, str):
        errors.append("malformed signed_tree_head")
        return {"ok": False, "status": "REJECTED", "checks": checks, "errors": errors}

    # (a) Verify log signature (against pinned_log_did if provided)
    if pinned_log_did is not None and log_did != pinned_log_did:
        errors.append(f"log_did mismatch: expected {pinned_log_did!r}, got {log_did!r}")
    else:
        try:
            pub = did_key_to_pubkey(log_did)
            sig = b64u_decode(sig_b64)
            msg = STH_DOMAIN + canonical_bytes(sth_payload)
            pub.verify(sig, msg)
            checks["signature_ok"] = True
        except (InvalidSignature, ValueError, TypeError) as exc:
            errors.append(f"invalid log signature: {exc}")

    # (b) Verify Merkle inclusion proof against STH merkle_root
    sth_root = sth_payload.get("merkle_root")
    sth_size = sth_payload.get("tree_size")
    proof_root = proof.get("merkle_root")
    proof_size = proof.get("tree_size")
    leaf_index = proof.get("leaf_index")
    audit_path = proof.get("audit_path")
    if (
        isinstance(sth_root, str)
        and proof_root == sth_root
        and isinstance(sth_size, int)
        and proof_size == sth_size
        and isinstance(leaf_index, int)
        and entry.get("tree_index") == leaf_index
        and isinstance(audit_path, list)
    ):
        try:
            lh = leaf_hash(canonical_bytes(entry))
            if verify_merkle_inclusion(lh, leaf_index, sth_size, audit_path, sth_root):
                checks["inclusion_ok"] = True
            else:
                errors.append("merkle inclusion proof failed")
        except Exception as exc:
            errors.append(f"merkle inclusion error: {exc}")
    else:
        errors.append("inclusion_proof metadata mismatch with signed_tree_head")

    # (b2) Verify pinned log root if provided
    if pinned_log_root is not None:
        if sth_root != pinned_log_root:
            checks["log_root_ok"] = False
            errors.append(f"pinned log root mismatch: expected {pinned_log_root!r}, got {sth_root!r}")

    # (b3) Verify anti-rollback min_tree_size if provided
    if min_tree_size is not None:
        if not isinstance(sth_size, int) or sth_size < min_tree_size:
            checks["min_tree_size_ok"] = False
            errors.append(f"rollback detected: tree_size {sth_size} < min_tree_size {min_tree_size}")

    # (c) Verify exact match with expected_head if provided
    if expected_head is not None:
        want = _normalize_head(expected_head)
        got = entry.get("chain_head")
        if got != want:
            checks["expected_head_ok"] = False
            errors.append(f"chain_head mismatch: expected {want!r}, got {got!r}")

    ok = not errors and all(checks.values())
    return {
        "ok": ok,
        "status": "VERIFIED" if ok else "REJECTED",
        "checks": checks,
        "errors": errors,
        "run_id": entry.get("run_id"),
        "chain_head": entry.get("chain_head"),
        "tree_size": sth_size,
        "merkle_root": sth_root,
        "log_did": log_did,
    }


def anchor_bundle_file(bundle_path: Path, log_dir: Path, *, run_id: str | None = None) -> dict[str, Any]:
    """Anchor a CPR 0.5/0.6 receipt bundle JSON file into `log_dir`."""
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    ch = bundle.get("chain_head")
    if not ch:
        raise ValueError(f"bundle {bundle_path} does not contain chain_head")
    rid = run_id or str(bundle.get("task_id") or bundle_path.stem)
    spec_ver = str(bundle.get("spec") or "continuity-receipt/0.5")
    log = ScittLog(log_dir)
    return log.anchor(chain_head=ch, spec_version=spec_ver, run_id=rid)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SCITT-style append-only chain_head anchor & offline verifier.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize an append-only SCITT log directory")
    p_init.add_argument("--log-dir", type=Path, required=True)

    p_anc = sub.add_parser("anchor", help="Anchor a chain_head (or receipt bundle JSON) into the log")
    p_anc.add_argument("--log-dir", type=Path, required=True)
    p_anc.add_argument("--bundle", type=Path, default=None, help="CPR 0.5/0.6 bundle JSON containing chain_head")
    p_anc.add_argument("--chain-head", default=None)
    p_anc.add_argument("--spec-version", default="continuity-receipt/0.5")
    p_anc.add_argument("--run-id", default=None)
    p_anc.add_argument("--out", type=Path, default=None)

    p_ver = sub.add_parser("verify", help="Verify a scitt.chain_head.v1 receipt offline")
    p_ver.add_argument("--receipt", type=Path, required=True)
    p_ver.add_argument("--pinned-log-root", default=None)
    p_ver.add_argument("--pinned-log-did", default=None)
    p_ver.add_argument("--expected-head", default=None)
    p_ver.add_argument("--min-tree-size", type=int, default=None)

    args = parser.parse_args(argv)
    if args.cmd == "init":
        sth = ScittLog(args.log_dir).init()
        print(json.dumps(sth, indent=2))
        return 0
    if args.cmd == "anchor":
        if args.bundle:
            rec = anchor_bundle_file(args.bundle, args.log_dir, run_id=args.run_id)
        else:
            if not args.chain_head or not args.run_id:
                parser.error("--chain-head and --run-id are required when --bundle is omitted")
            rec = ScittLog(args.log_dir).anchor(
                chain_head=args.chain_head,
                spec_version=args.spec_version,
                run_id=args.run_id,
            )
        if args.out:
            _write_json_atomic(args.out, rec)
        print(json.dumps(rec, indent=2))
        return 0
    if args.cmd == "verify":
        rec = json.loads(args.receipt.read_text(encoding="utf-8"))
        res = verify_scitt_receipt(
            rec,
            pinned_log_root=args.pinned_log_root,
            pinned_log_did=args.pinned_log_did,
            expected_head=args.expected_head,
            min_tree_size=args.min_tree_size,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["ok"] else 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
