"""Tests for gate_lite.pqc_readiness (honest probing, FIPS specs, HKDF-SHA384, dual signing)."""

from __future__ import annotations

import base64
import hashlib
import hmac
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from gate_lite import pqc_readiness as pqc


class _MockMLDSA87Provider:
    """Deterministic mock ML-DSA-87 provider for testing dual-signing plumbing."""

    name = "mock-mldsa87-test-provider"
    is_fips_validated = False

    def __init__(self, *, available: bool = True) -> None:
        self._available = available

    @staticmethod
    def keypair(seed: bytes = b"gate-lite-mldsa87-seed") -> tuple[bytes, bytes]:
        pk_tag = hashlib.sha384(b"pk:" + seed).digest()
        sk_tag = hashlib.sha384(b"sk:" + seed).digest()
        pk = (pk_tag * ((pqc.ML_DSA_87_SPEC.public_key_bytes // len(pk_tag)) + 1))[
            : pqc.ML_DSA_87_SPEC.public_key_bytes
        ]
        sk_body = pk_tag + sk_tag
        sk = (sk_body * ((pqc.ML_DSA_87_SPEC.secret_key_bytes // len(sk_body)) + 1))[
            : pqc.ML_DSA_87_SPEC.secret_key_bytes
        ]
        return pk, sk

    def is_available(self) -> bool:
        return self._available

    def sign(self, secret_key: bytes, message: bytes) -> bytes:
        pqc.validate_ml_dsa_87_artifact("sk", secret_key)
        pk_tag = secret_key[:48]
        mac = hmac.new(pk_tag, message, hashlib.sha384).digest()
        return (mac * ((pqc.ML_DSA_87_SPEC.signature_bytes // len(mac)) + 1))[
            : pqc.ML_DSA_87_SPEC.signature_bytes
        ]

    def verify(self, public_key: bytes, message: bytes, signature: bytes) -> bool:
        pqc.validate_ml_dsa_87_artifact("pk", public_key)
        pqc.validate_ml_dsa_87_artifact("sig", signature)
        pk_tag = public_key[:48]
        mac = hmac.new(pk_tag, message, hashlib.sha384).digest()
        expected = (mac * ((pqc.ML_DSA_87_SPEC.signature_bytes // len(mac)) + 1))[
            : pqc.ML_DSA_87_SPEC.signature_bytes
        ]
        return hmac.compare_digest(signature, expected)


def test_probe_pqc_backends_is_honest_on_host() -> None:
    probe = pqc.probe_pqc_backends()
    assert probe["cryptography"]["available"] is True
    assert probe["cryptography"]["ed25519"] is True
    assert probe["cryptography"]["x25519"] is True
    assert probe["cryptography"]["hkdf_sha384"] is True
    assert probe["classical_hybrid_primitives_ready"] is True

    expected_kem = bool(
        probe["oqs"]["ml_kem_1024"]
        or probe["pqcrypto"]["ml_kem_1024"]
        or probe["openssl"]["ml_kem_1024"]
    )
    expected_dsa = bool(
        probe["oqs"]["ml_dsa_87"]
        or probe["pqcrypto"]["ml_dsa_87"]
        or probe["openssl"]["ml_dsa_87"]
    )
    assert probe["fips_203_ml_kem_1024_runtime"] is expected_kem
    assert probe["fips_204_ml_dsa_87_runtime"] is expected_dsa
    if not expected_kem and not expected_dsa:
        assert probe["security_status"] == pqc.PROBE_STATUS_CLASSICAL_ONLY


def test_probe_handles_missing_oqs_and_positive_openssl() -> None:
    def _fake_find_spec(name: str):
        return object() if name in ("oqs", "pqcrypto") else None

    def _fake_import_module(name: str, package=None):
        if name == "oqs":
            raise SystemExit(1)
        raise ImportError(name)

    with (
        patch.object(pqc.shutil, "which", return_value="/usr/bin/openssl"),
        patch.object(pqc.importlib.util, "find_spec", side_effect=_fake_find_spec),
        patch.object(pqc.importlib, "import_module", side_effect=_fake_import_module),
        patch.object(
            pqc,
            "_run_openssl_query",
            side_effect=[
                (True, "OpenSSL 3.5.0"),
                (True, "ML-KEM-1024\n"),
                (True, "ML-DSA-87\n"),
            ],
        ),
    ):
        probe = pqc.probe_pqc_backends()
    assert probe["oqs"]["available"] is False
    assert probe["oqs"]["reason"] == "import_failed:SystemExit"
    assert probe["openssl"]["ml_kem_1024"] is True
    assert probe["openssl"]["ml_dsa_87"] is True
    assert probe["security_status"] == pqc.PROBE_STATUS_RUNTIME_AVAILABLE


def test_canonical_fips_203_and_204_specs_and_validators() -> None:
    assert (
        pqc.ML_KEM_1024_SPEC.encapsulation_key_bytes,
        pqc.ML_KEM_1024_SPEC.decapsulation_key_bytes,
        pqc.ML_KEM_1024_SPEC.ciphertext_bytes,
        pqc.ML_KEM_1024_SPEC.shared_secret_bytes,
    ) == (1568, 3168, 1568, 32)
    assert (
        pqc.ML_DSA_87_SPEC.public_key_bytes,
        pqc.ML_DSA_87_SPEC.secret_key_bytes,
        pqc.ML_DSA_87_SPEC.signature_bytes,
    ) == (2592, 4896, 4627)

    assert len(pqc.validate_ml_kem_1024_artifact("ek", b"\x01" * 1568)) == 1568
    assert len(pqc.validate_ml_kem_1024_artifact("dk", b"\x02" * 3168)) == 3168
    assert len(pqc.validate_ml_kem_1024_artifact("ct", b"\x03" * 1568)) == 1568
    assert len(pqc.validate_ml_kem_1024_artifact("ss", b"\x04" * 32)) == 32

    assert len(pqc.validate_ml_dsa_87_artifact("pk", b"\x05" * 2592)) == 2592
    assert len(pqc.validate_ml_dsa_87_artifact("sk", b"\x06" * 4896)) == 4896
    assert len(pqc.validate_ml_dsa_87_artifact("sig", b"\x07" * 4627)) == 4627

    with pytest.raises(pqc.PQCValidationError):
        pqc.validate_ml_kem_1024_artifact("ek", b"\x00" * 1568)
    with pytest.raises(pqc.PQCValidationError):
        pqc.validate_ml_dsa_87_artifact("sig", b"\x01" * 4626)
    with pytest.raises(pqc.PQCAlgorithmDowngradeError):
        pqc.validate_ml_dsa_87_artifact("pk", b"\x01" * 2592, algorithm="ML-DSA-44")


def test_hybrid_transcript_and_hkdf_sha384_combiner() -> None:
    alice = X25519PrivateKey.generate()
    bob = X25519PrivateKey.generate()
    cl_pk = alice.public_key().public_bytes_raw()
    cl_ss = alice.exchange(bob.public_key())
    pq_ek = b"\x21" * 1568
    pq_ct = b"\x31" * 1568
    pq_ss = b"\x41" * 32

    tr_a = pqc.build_hybrid_transcript(
        classical_public_key=cl_pk,
        pq_encapsulation_key=pq_ek,
        pq_ciphertext=pq_ct,
        context=b"ctx-a",
    )
    tr_b = pqc.build_hybrid_transcript(
        classical_public_key=cl_pk,
        pq_encapsulation_key=pq_ek,
        pq_ciphertext=pq_ct,
        context=b"ctx-b",
    )
    assert len(tr_a) == 48
    assert tr_a != tr_b

    key_a1 = pqc.combine_hybrid_shared_secret(
        classical_secret=cl_ss, pq_secret=pq_ss, transcript_hash=tr_a
    )
    key_a2 = pqc.combine_hybrid_shared_secret(
        classical_secret=cl_ss, pq_secret=pq_ss, transcript_hash=tr_a
    )
    key_b = pqc.combine_hybrid_shared_secret(
        classical_secret=cl_ss, pq_secret=pq_ss, transcript_hash=tr_b
    )
    assert len(key_a1) == 32
    assert key_a1 == key_a2
    assert key_a1 != key_b

    with pytest.raises(pqc.PQCValidationError):
        pqc.combine_hybrid_shared_secret(
            classical_secret=b"", pq_secret=pq_ss, transcript_hash=tr_a
        )
    with pytest.raises(pqc.PQCValidationError):
        pqc.combine_hybrid_shared_secret(
            classical_secret=cl_ss, pq_secret=b"\x00" * 32, transcript_hash=tr_a
        )
    with pytest.raises(pqc.PQCAlgorithmDowngradeError):
        pqc.combine_hybrid_shared_secret(
            classical_secret=cl_ss,
            pq_secret=pq_ss,
            transcript_hash=tr_a,
            hybrid_mode=False,
        )


def test_dual_signing_readiness_and_fail_closed_checks() -> None:
    ed_sk = Ed25519PrivateKey.generate()
    ed_pk = ed_sk.public_key()
    provider = _MockMLDSA87Provider()
    pq_pk, pq_sk = _MockMLDSA87Provider.keypair()
    msg = b"gate-lite-pqc-readiness-payload"

    # Absent PQ backend + require_pq=True fails closed
    with pytest.raises(pqc.PQCBackendUnavailableError):
        pqc.sign_dual_readiness(msg, ed25519_private_key=ed_sk, require_pq=True)

    # Explicit classical-only fallback records honest status and fails strict verify
    cl_env = pqc.sign_dual_readiness(msg, ed25519_private_key=ed_sk, require_pq=False)
    assert cl_env.security_status == pqc.STATUS_CLASSICAL_ONLY_PQ_ABSENT
    assert not pqc.verify_dual_readiness(msg, cl_env, require_pq=True)
    assert pqc.verify_dual_readiness(
        msg, cl_env, expected_ed25519_public_key=ed_pk, require_pq=False
    )

    # Dual signing with mock ML-DSA-87 provider
    env = pqc.sign_dual_readiness(
        msg,
        ed25519_private_key=ed_sk,
        pq_secret_key=pq_sk,
        pq_public_key=pq_pk,
        pq_provider=provider,
        require_pq=True,
    )
    assert env.security_status == pqc.STATUS_DUAL_PROVIDER_NOT_FIPS_VALIDATED
    ok = pqc.verify_dual_readiness(
        msg,
        env.to_dict(),
        expected_ed25519_public_key=ed_pk,
        expected_pq_public_key=pq_pk,
        pq_provider=provider,
        require_pq=True,
    )
    assert ok.verified is True
    assert ok.classical_verified is True
    assert ok.pq_verified is True

    # Fail closed on missing provider at verify time
    assert not pqc.verify_dual_readiness(msg, env, pq_provider=None, require_pq=True)

    # Fail closed on algorithm downgrades
    for field, bad_alg in (
        ("classical_algorithm", "Ed25519-only"),
        ("pq_algorithm", "ML-DSA-44"),
        ("pq_algorithm", "X25519-only"),
    ):
        tampered = env.to_dict()
        tampered[field] = bad_alg
        assert not pqc.verify_dual_readiness(msg, tampered, pq_provider=provider)

    # Fail closed on wrong PQ signature length
    tampered_sig_len = env.to_dict()
    tampered_sig_len["pq_signature_b64"] = base64.b64encode(b"\x01" * 64).decode("ascii")
    assert not pqc.verify_dual_readiness(msg, tampered_sig_len, pq_provider=provider)

    # Fail closed on transcript mismatch
    tampered_tr = env.to_dict()
    tampered_tr["transcript_sha384"] = "ff" * 48
    assert not pqc.verify_dual_readiness(msg, tampered_tr, pq_provider=provider)

    # Fail closed on tampered PQ signature
    pq_sig = bytearray(base64.b64decode(env.pq_signature_b64 or ""))
    pq_sig[0] ^= 0x01
    tampered_pq = env.to_dict()
    tampered_pq["pq_signature_b64"] = base64.b64encode(bytes(pq_sig)).decode("ascii")
    assert not pqc.verify_dual_readiness(msg, tampered_pq, pq_provider=provider)

    # Fail closed on tampered Ed25519 signature
    cl_sig = bytearray(base64.b64decode(env.classical_signature_b64))
    cl_sig[-1] ^= 0x01
    tampered_cl = env.to_dict()
    tampered_cl["classical_signature_b64"] = base64.b64encode(bytes(cl_sig)).decode("ascii")
    assert not pqc.verify_dual_readiness(msg, tampered_cl, pq_provider=provider)
