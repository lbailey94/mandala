"""One-shot zero-NIC Firecracker KVM executor with allowlisted vsock:5253 egress and dual-verified CPR 0.5.3 receipts."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from continuity_receipt import canonical_bytes, sha256_prefixed

from gate_lite.dual_verify import discover_rust_verifier, verify_bundle_dual
from gate_lite.orchestrator import FirecrackerSnapRunner, Orchestrator, stat_cached_sha256_file

KVM_EXEC_SCHEMA = "mandala.kvm_exec.v1"
GATE_LITE_ROOT = Path(__file__).resolve().parents[1]
FC_WRAPPER = GATE_LITE_ROOT / "runners" / "firecracker-snap-v1" / "mandala-sandbox-firecracker"
REQUIRED_SNAP_FILES = ("kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap")


def default_snapshot_dir() -> Path:
    explicit = (os.environ.get("MANDALA_FC_SNAPSHOT_DIR") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".local" / "share" / "mandala" / "fc-snapshots" / "minimal-v1"


def resolve_firecracker_bin() -> Path | None:
    explicit = (os.environ.get("MANDALA_FC_BIN") or "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return p.resolve()
        return None
    found = shutil.which("firecracker")
    if found:
        return Path(found).resolve()
    local_bin = Path.home() / ".local" / "bin" / "firecracker"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return local_bin.resolve()
    return None


def normalize_egress_allow(values: list[str] | None) -> list[str]:
    """Flatten repeatable / comma-separated host:port allowlist entries, deduplicated in order."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in values or []:
        for part in str(raw).split(","):
            item = part.strip()
            if not item:
                continue
            if any(ch.isspace() or ord(ch) < 32 for ch in item):
                raise ValueError(f"invalid egress allowlist destination: {item!r}")
            if item not in seen:
                seen.add(item)
                out.append(item)
    return out


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return f"sha256:{h.hexdigest()}"


def _stage_workspace(src: Path, dst: Path) -> int:
    """Copy regular non-symlink files (excluding .git) from host workspace into slot workspace."""
    src_resolved = src.resolve()
    if not src_resolved.is_dir():
        raise ValueError(f"workspace is not a directory: {src}")
    dst.mkdir(parents=True, exist_ok=True)
    copied = 0
    for root, dirs, filenames in os.walk(src_resolved, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != ".git" and not (Path(root) / d).is_symlink())
        for fname in sorted(filenames):
            if fname == ".git":
                continue
            fpath = Path(root) / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            rel = fpath.relative_to(src_resolved)
            target = dst / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(fpath, target)
            copied += 1
    return copied


class _CapturingFirecrackerSnapRunner(FirecrackerSnapRunner):
    """FirecrackerSnapRunner subclass that preserves guest stdout/stderr bytes for CLI callers."""

    def __init__(self, *args, wall_timeout_s: float = 60.0, **kwargs):
        super().__init__(*args, **kwargs)
        self._wall_timeout_s = max(float(wall_timeout_s), 1.0)
        self.last_stdout: bytes = b""
        self.last_stderr: bytes = b""

    def _wall_seconds(self, slot: dict) -> int:
        return max(int(self._wall_timeout_s), 1)

    def _result(
        self,
        plan: dict,
        exit_code: int,
        stdout: bytes,
        stderr: bytes,
        killed_by: str | None = None,
        resources: dict | None = None,
        egress: list | None = None,
    ):
        self.last_stdout = bytes(stdout or b"")
        self.last_stderr = bytes(stderr or b"")
        return super()._result(
            plan,
            exit_code,
            stdout,
            stderr,
            killed_by=killed_by,
            resources=resources,
            egress=egress,
        )


def _save_atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run_kvm_exec(
    *,
    program: str,
    args: list[str],
    workspace: Path | None = None,
    egress_allow: list[str] | None = None,
    rw: bool = False,
    timeout_s: float = 60.0,
    tenant: str = "sangha-army",
    agent: str = "did:key:zSanghaArmy",
    gate_id: str = "mandala-kvm-exec",
    snapshot_dir: Path | None = None,
    receipt_out: Path | None = None,
    require_rust: bool = False,
    rust_verifier_bin: str | None = None,
) -> dict[str, Any]:
    """Run a command inside zero-NIC Firecracker KVM via Orchestrator and dual-verify its CPR 0.5.3 bundle."""
    t0 = time.perf_counter()
    allow = normalize_egress_allow(egress_allow)

    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        return {
            "schema": KVM_EXEC_SCHEMA,
            "ok": False,
            "exit_code": 126,
            "guest_exit_code": 126,
            "error": "kvm_unavailable",
            "detail": "/dev/kvm is not readable/writable on this host",
            "stdout": "",
            "stderr": "",
            "wall_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "egress_allow": allow,
            "egress": [],
            "cpr_dual_verified": False,
        }

    fc_bin = resolve_firecracker_bin()
    if fc_bin is None:
        return {
            "schema": KVM_EXEC_SCHEMA,
            "ok": False,
            "exit_code": 127,
            "guest_exit_code": 127,
            "error": "firecracker_missing",
            "detail": "firecracker binary not found (set MANDALA_FC_BIN or install firecracker)",
            "stdout": "",
            "stderr": "",
            "wall_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "egress_allow": allow,
            "egress": [],
            "cpr_dual_verified": False,
        }

    snap_dir = (snapshot_dir or default_snapshot_dir()).expanduser()
    missing = [name for name in REQUIRED_SNAP_FILES if not (snap_dir / name).is_file()]
    if missing:
        return {
            "schema": KVM_EXEC_SCHEMA,
            "ok": False,
            "exit_code": 126,
            "guest_exit_code": 126,
            "error": "snapshot_missing",
            "detail": f"missing Firecracker snapshot artifact(s) under {snap_dir}: {', '.join(missing)}",
            "stdout": "",
            "stderr": "",
            "wall_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "egress_allow": allow,
            "egress": [],
            "cpr_dual_verified": False,
        }

    if require_rust and not (rust_verifier_bin or discover_rust_verifier()):
        return {
            "schema": KVM_EXEC_SCHEMA,
            "ok": False,
            "exit_code": 125,
            "guest_exit_code": 125,
            "error": "rust_verifier_missing",
            "detail": "independent Rust continuity-receipt-verify binary not found (--require-rust)",
            "stdout": "",
            "stderr": "",
            "wall_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "egress_allow": allow,
            "egress": [],
            "cpr_dual_verified": False,
        }

    if not os.environ.get("MANDALA_FC_BIN") and not shutil.which("firecracker"):
        os.environ["MANDALA_FC_BIN"] = str(fc_bin)
    digests = {
        name: stat_cached_sha256_file(snap_dir / name, digest_fn=lambda p: _sha256_file(Path(p)))
        for name in REQUIRED_SNAP_FILES
    }
    runner = _CapturingFirecrackerSnapRunner(
        str(FC_WRAPPER),
        snapshot_dir=snap_dir,
        expected_image_digests=digests,
        expected_firecracker_sha256=stat_cached_sha256_file(fc_bin, digest_fn=lambda p: _sha256_file(Path(p))),
        wall_timeout_s=timeout_s,
    )

    with tempfile.TemporaryDirectory(prefix="mandala-kvm-exec-") as td:
        state_dir = Path(td) / "state"
        orch = Orchestrator(state_dir, gate_id=gate_id, runner=runner)
        try:
            orch.add_tenant(tenant, [agent])
            policy: dict[str, Any] = {"mode": "default"}
            if allow:
                policy["egress"] = allow
            pass_res = orch.pass_(tenant, agent, policy=policy)
            slot_id = pass_res["slot_id"]
            staged_files = 0
            if workspace is not None:
                ws_dst = orch.workspaces_dir / slot_id
                staged_files = _stage_workspace(workspace, ws_dst)

            payload_obj: dict[str, Any] = {
                "program": program,
                "args": list(args),
                "rw": bool(rw),
            }
            if allow:
                payload_obj["net"] = True
                payload_obj["egress"] = allow
            else:
                payload_obj["net"] = False

            t_exec = time.perf_counter()
            exec_res = orch.exec_(tenant, slot_id, json.dumps(payload_obj), token=pass_res["token"])
            exec_ms = (time.perf_counter() - t_exec) * 1000.0

            term = orch.terminate(tenant, slot_id)
            bundle = orch.receipt(term["task_id"])

            t_verify = time.perf_counter()
            dual = verify_bundle_dual(
                bundle,
                rust_verifier_bin=rust_verifier_bin,
                require_rust=require_rust,
            )
            verify_ms = (time.perf_counter() - t_verify) * 1000.0

            bundle_sha256 = sha256_prefixed(canonical_bytes(bundle))
            saved_path: str | None = None
            if receipt_out is not None:
                out_p = Path(receipt_out).expanduser()
                _save_atomic_json(out_p, bundle)
                saved_path = str(out_p)

            exec_recs = [r for r in bundle.get("receipts", []) if r.get("type") == "task.execution"]
            egress_events = list(exec_recs[0]["body"].get("egress") or []) if exec_recs else []
            guest_rc = int(exec_res.get("exit", 1))
            trusted = bool(dual.get("trusted"))
            final_rc = guest_rc if trusted else 125

            result = {
                "schema": KVM_EXEC_SCHEMA,
                "ok": guest_rc == 0 and trusted,
                "exit_code": final_rc,
                "guest_exit_code": guest_rc,
                "stdout": runner.last_stdout.decode("utf-8", errors="replace"),
                "stderr": runner.last_stderr.decode("utf-8", errors="replace"),
                "wall_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "exec_ms": round(exec_ms, 2),
                "verify_ms": round(verify_ms, 2),
                "staged_files": staged_files,
                "tenant": tenant,
                "agent": agent,
                "task_id": term["task_id"],
                "profile_status": runner.profile_status,
                "egress_allow": allow,
                "egress": egress_events,
                "cpr_dual_verified": bool(dual.get("dual_verified")) if require_rust else trusted,
                "cpr_python_verified": (dual.get("python") or {}).get("verdict") == "TRUSTED",
                "cpr_rust_verified": (dual.get("rust") or {}).get("verdict") == "TRUSTED",
                "cpr_bundle_sha256": bundle_sha256,
                "cpr_receipt_path": saved_path,
                "dual_verify": dual,
            }
            _emit_ganying_verify_best_effort(result)
            return result
        finally:
            if hasattr(orch, "registry") and hasattr(orch.registry, "close"):
                orch.registry.close()


def _emit_ganying_verify_best_effort(result: dict[str, Any]) -> None:
    """Fire-and-forget Gan Ying v2 `verify` resonance frame (0ms overhead, CI-safe)."""
    import sys as _sys

    if (
        os.environ.get("WM_GANYING_DISABLE") == "1"
        or os.environ.get("PYTEST_CURRENT_TEST")
        or "unittest" in _sys.modules
    ):
        return
    fast_bin = shutil.which("wm-ganying-emit")
    if not fast_bin:
        cand_fast = Path.home() / ".local" / "bin" / "wm-ganying-emit"
        if cand_fast.is_file() and os.access(cand_fast, os.X_OK):
            fast_bin = str(cand_fast)
    if fast_bin:
        cmd_prefix = [fast_bin]
    else:
        gy_bin = shutil.which("wm-ganying")
        if not gy_bin:
            cand = Path.home() / ".local" / "bin" / "wm-ganying"
            if cand.is_file() and os.access(cand, os.X_OK):
                gy_bin = str(cand)
        if not gy_bin:
            return
        cmd_prefix = [gy_bin, "emit"]
    sha16 = str(result.get("cpr_bundle_sha256") or "").replace("sha256:", "")[:16]
    verdict = "pass" if (result.get("ok") and result.get("cpr_dual_verified")) else "fail"
    cpr_ref = f"{sha16}:{verdict}" if len(sha16) == 16 else ""
    msg = (
        f"kvm-exec ok={result.get('ok')} rc={result.get('exit_code')} "
        f"ms={result.get('wall_ms')} dual={result.get('cpr_dual_verified')} "
        f"egress={len(result.get('egress') or [])}"
    )
    cmd = [
        *cmd_prefix,
        "--topic",
        "verify",
        "--src",
        "mandala-ctl",
        "--sutra",
        "證",
        "--prov",
        "computed",
        "--truncate",
        "--msg",
        msg,
    ]
    if cpr_ref:
        cmd.extend(["--cpr", cpr_ref])
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass
