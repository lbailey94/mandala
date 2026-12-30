"""Pass tokens (compact JWS, Ed25519) for gate-lite v0."""
import json
import re
from typing import Any

from continuity_receipt import keys
from continuity_receipt.canon import canonical_bytes

_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def validate_declared_effect_sha256(digest: Any) -> str:
    """Validate `sha256:<64-lowercase-hex>` format for pinned effect claims."""
    if not isinstance(digest, str) or not _SHA256_DIGEST_RE.match(digest):
        raise ValueError("malformed declared_effect_sha256")
    return digest


def _segments(header: dict, payload: dict) -> tuple[str, str, bytes]:
    signing_input = (
        keys.b64u(canonical_bytes(header)) + "." + keys.b64u(canonical_bytes(payload))
    )
    return signing_input


def issue_pass(
    gate_did: str,
    gate_key,
    claims: dict,
    *,
    declared_effect_sha256: str | None = None,
) -> str:
    effective_claims = claims
    if declared_effect_sha256 is not None:
        validate_declared_effect_sha256(declared_effect_sha256)
        existing = claims.get("declared_effect_sha256")
        if existing is not None and existing != declared_effect_sha256:
            raise ValueError("declared_effect_sha256 mismatch in claims")
        effective_claims = {**claims, "declared_effect_sha256": declared_effect_sha256}
    elif claims.get("declared_effect_sha256") is not None:
        validate_declared_effect_sha256(claims["declared_effect_sha256"])

    header = {"alg": "EdDSA", "typ": "JWT", "kid": gate_did}
    signing_input = _segments(header, effective_claims)
    signature = keys.sign(gate_key, signing_input.encode("ascii"))
    return signing_input + "." + signature


def verify_pass(
    token: str,
    gate_did: str,
    jti_cache: set | None = None,
    *,
    expected_declared_effect_sha256: str | None = None,
) -> dict:
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("malformed pass token")
    signing_input = parts[0] + "." + parts[1]
    if not keys.verify(gate_did, signing_input.encode("ascii"), parts[2]):
        raise ValueError("bad pass signature")
    header = json.loads(keys.b64u_decode(parts[0]))
    if header.get("kid") != gate_did:
        raise ValueError("pass issued by a different gate")
    claims = json.loads(keys.b64u_decode(parts[1]))
    pinned_digest = claims.get("declared_effect_sha256")
    if pinned_digest is not None:
        validate_declared_effect_sha256(pinned_digest)
    if expected_declared_effect_sha256 is not None:
        validate_declared_effect_sha256(expected_declared_effect_sha256)
        if pinned_digest != expected_declared_effect_sha256:
            raise ValueError("declared_effect_sha256 mismatch")
    if jti_cache is not None:
        jti = claims.get("jti")
        if jti in jti_cache:
            raise ValueError("pass token replay")
        jti_cache.add(jti)
    return claims
