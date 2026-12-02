"""Independent dual-kernel CPR bundle verifier (`NanoDa` assurance pattern).

Runs the Python `continuity_receipt.verify_bundle` verifier alongside an
independent compiled Rust `continuity-receipt-verify` binary (when available)
and fails closed on any verdict disagreement.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from continuity_receipt import verify_bundle as _py_verify_bundle


def discover_rust_verifier(explicit_path: str | Path | None = None) -> Path | None:
    """Locate an independent Rust `continuity-receipt-verify` executable if present."""
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path).expanduser())
    env_bin = (os.environ.get("MANDALA_CR_RUST_VERIFIER") or "").strip()
    if env_bin:
        candidates.append(Path(env_bin).expanduser())
    # Durable user-installed native ELF paths (immune to cargo clean / disk hygiene)
    candidates.append(Path.home() / ".local" / "share" / "mandala" / "bin" / "continuity-receipt-verify")
    candidates.append(Path.home() / ".local" / "bin" / "continuity-receipt-verify-rs")
    # Sibling repo checkout (e.g., repos/continuity-receipt/rust/target/release/continuity-receipt-verify)
    repo_root = Path(__file__).resolve().parents[3]
    candidates.append(
        repo_root / "continuity-receipt" / "rust" / "target" / "release" / "continuity-receipt-verify"
    )
    candidates.append(Path.home() / ".local" / "bin" / "continuity-receipt-verify")
    candidates.append(Path("/usr/local/bin/continuity-receipt-verify"))
    for cand in candidates:
        try:
            if cand.is_file() and os.access(cand, os.X_OK):
                # Reject Python wrapper scripts; require a compiled native ELF/Mach-O binary
                with cand.open("rb") as fh:
                    magic = fh.read(4)
                if magic in (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf"):
                    return cand.resolve()
        except OSError:
            continue
    return None


def _run_rust_verifier(rust_bin: Path, bundle: dict[str, Any], *, timeout_s: float = 15.0) -> dict[str, Any]:
    with tempfile.NamedTemporaryFile(
        mode="w", prefix="mandala-dual-verify-", suffix=".json", encoding="utf-8", delete=False
    ) as tmp:
        json.dump(bundle, tmp, separators=(",", ":"), sort_keys=True)
        tmp_path = Path(tmp.name)
    try:
        proc = subprocess.run(
            [str(rust_bin), str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    finally:
        tmp_path.unlink(missing_ok=True)
    stdout = (proc.stdout or "").strip()
    try:
        parsed = json.loads(stdout) if stdout else {}
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "verdict": "ERROR",
            "exit_code": proc.returncode,
            "error": f"rust verifier emitted invalid JSON: {exc}",
            "stderr": (proc.stderr or "")[:300],
        }
    verdict = str(parsed.get("verdict") or ("TRUSTED" if proc.returncode == 0 else "UNTRUSTED"))
    return {
        "ok": True,
        "verdict": verdict,
        "exit_code": proc.returncode,
        "errors": parsed.get("errors", []),
        "receipt_count": parsed.get("receipt_count"),
    }


def verify_bundle_dual(
    bundle: dict[str, Any],
    *,
    rust_verifier_bin: str | Path | None = None,
    require_rust: bool = False,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Verify a CPR 0.5 bundle with Python and (when available) independent Rust verifiers.

    Returns:
      - `verdict`: `"TRUSTED"`, `"UNTRUSTED"`, `"DISAGREEMENT"`, or `"UNAVAILABLE"`
      - `trusted`: `True` iff all active verifiers agree on `"TRUSTED"`
      - `dual_verified`: `True` iff both Python and Rust executed cleanly and agreed
      - `agreement`: `True` / `False` / `None` (when Rust unavailable)
    """
    py_dict = _py_verify_bundle(bundle).as_dict()
    py_verdict = str(py_dict.get("verdict") or "UNTRUSTED")

    rust_bin = discover_rust_verifier(rust_verifier_bin)
    if rust_bin is None:
        if require_rust:
            return {
                "verdict": "UNAVAILABLE",
                "trusted": False,
                "dual_verified": False,
                "agreement": None,
                "python": py_dict,
                "rust": {"status": "unavailable", "error": "independent Rust verifier binary not found"},
            }
        return {
            "verdict": py_verdict,
            "trusted": py_verdict == "TRUSTED",
            "dual_verified": False,
            "agreement": None,
            "python": py_dict,
            "rust": {"status": "unavailable"},
        }

    rust_res = _run_rust_verifier(rust_bin, bundle, timeout_s=timeout_s)
    rust_verdict = str(rust_res.get("verdict") or "ERROR")
    if not rust_res.get("ok"):
        return {
            "verdict": "DISAGREEMENT",
            "trusted": False,
            "dual_verified": False,
            "agreement": False,
            "python": py_dict,
            "rust": {"status": "error", **rust_res},
        }

    agreed = py_verdict == rust_verdict
    if not agreed:
        return {
            "verdict": "DISAGREEMENT",
            "trusted": False,
            "dual_verified": False,
            "agreement": False,
            "python": py_dict,
            "rust": {"status": "ok", **rust_res},
        }
    return {
        "verdict": py_verdict,
        "trusted": py_verdict == "TRUSTED",
        "dual_verified": True,
        "agreement": True,
        "python": py_dict,
        "rust": {"status": "ok", **rust_res},
    }
