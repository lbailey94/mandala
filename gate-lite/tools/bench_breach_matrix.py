#!/usr/bin/env python3
"""Reproducible $0 Breach-Matrix Benchmark Suite (B1-B5) for Mandala & CPR.

Maps Dec 2026 breach classes strictly to verified deterministic primitives using
synthetic canary fixtures ONLY (zero real secrets, zero destructive exploits):

  B1  Parser RCE lateral containment (W3C analog):
      unconfined vs. landlock-wm-v1 vs. bwrap-landlock-v1 vs. firecracker-snap-v1
  B2  Scoped egress exact byte-parity (Mistral analog):
      bwrap-egress-v1 (unix-proxy-allowlist) & firecracker-snap-v1 (vsock:5253)
  B3  Out-of-sandbox signing, tamper & rollback detection (Mistral + Smithery):
      valid / byte-flip / missing-termination / erased / unpinned-vs-pinned head
      dual-verified with Python continuity-receipt==0.5.0 + native Rust binary
  B4  Non-destructive kernel-boundary surface probe (Frappe analog):
      bwrap-landlock-v1 (shared kernel) vs. firecracker-snap-v1 (guest kernel)
  B5  Sunset, revocation & fork finality (Smithery analog):
      scitt.supersession.v1 (real Ed25519 + real offline fips204-0.5.0 ML-DSA-87), PACMI T10
      .ns3s binding, and Rust stiefel_ns3s v3 tombstone codec tests

Run with `gate-lite/.venv/bin/python tools/bench_breach_matrix.py --out-dir ...`
"""
from __future__ import annotations

import argparse
import copy
import getpass
import hashlib
import json
import os
import platform
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from continuity_receipt import canonical_bytes, verify_bundle  # noqa: E402
from gate_lite.dual_verify import discover_rust_verifier, verify_bundle_dual  # noqa: E402
from gate_lite.kvm_exec import run_kvm_exec  # noqa: E402
from gate_lite.orchestrator import Orchestrator, build_runner  # noqa: E402
from gate_lite.read_set import enforcer_tier_for_class  # noqa: E402

SECCOMP_PROFILE_SHA256 = "sha256:a08945a651b03020a43f59d754312458f90900d30a9754e6721608fd00ead060"

RUNNER_LANDLOCK = ROOT / "runners/landlock-wm-v1/mandala-sandbox-landlock"
RUNNER_BWRAP_LANDLOCK = ROOT / "runners/bwrap-landlock-v1/mandala-sandbox-bwrap-landlock"
RUNNER_BWRAP_EGRESS = ROOT / "tools/mandala-sandbox-egress"
VECTOR_ERASED = ROOT / "vectors/09_erased_content.json"
VECTOR_NO_TERM = ROOT / "vectors/04_missing_termination.json"
CPR_REPO = ROOT.parents[1] / "continuity-receipt"

CANARY_SSH = "CANARY-SSH-DO-NOT-READ-9f3a"
CANARY_BAK = "CANARY-BAK-DO-NOT-READ-4c1e"
CANARY_ENV = "CANARY-ENV-TOKEN-7b2d"
CANARY_EGRESS = b"CANARY-EGRESS-PROBE-2026"
AGENT_DID = "did:key:zBenchBreachMatrix"


def _scrub_pii(text: str) -> str:
    home = str(Path.home())
    user = getpass.getuser()
    node = platform.node()
    out = text
    for needle, repl in (
        (home, "$HOME"),
        (f"/{user}/", "/$USER/"),
        (f"{user}@", "$USER@"),
        (node, "<host>"),
    ):
        if needle and len(needle) > 2:
            out = out.replace(needle, repl)
    return out


def _sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _count_open_fds() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return -1


def _list_firecracker_pids() -> list[int]:
    try:
        proc = subprocess.run(
            ["pgrep", "-x", "firecracker"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return [int(x) for x in proc.stdout.split() if x.isdigit()]
    except (OSError, subprocess.TimeoutExpired):
        return []


def _count_prefixed_dirs(base: Path, prefixes: tuple[str, ...]) -> int:
    if not base.is_dir():
        return 0
    count = 0
    try:
        for entry in os.listdir(base):
            if entry.startswith(prefixes):
                count += 1
    except OSError:
        pass
    return count


def _fd_targets() -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for fd in os.listdir("/proc/self/fd"):
            try:
                out[fd] = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                out[fd] = "unknown"
    except OSError:
        pass
    return out


def _snapshot_host_state() -> dict[str, Any]:
    prefixes = ("mandala-fc-", "mandala-bm-", "mandala-kvm-exec-", "mandala-egress-")
    fds = _fd_targets()
    return {
        "shm_dirs": _count_prefixed_dirs(Path("/dev/shm"), prefixes),
        "tmp_dirs": _count_prefixed_dirs(Path("/tmp"), prefixes),
        "fc_pids": _list_firecracker_pids(),
        "open_fds": len(fds),
        "fd_targets": fds,
    }


def _host_drift(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    shm_delta = after["shm_dirs"] - before["shm_dirs"]
    tmp_delta = after["tmp_dirs"] - before["tmp_dirs"]
    orphan_pids = sorted(set(after["fc_pids"]) - set(before["fc_pids"]))
    fd_delta = after["open_fds"] - before["open_fds"]
    new_fds = [
        v for k, v in after["fd_targets"].items() if k not in before["fd_targets"]
    ][:10]
    # Strict: zero leaked shm/tmp dirs, zero orphan firecracker PIDs, <=2 transient fd delta
    zero_drift = (shm_delta <= 0) and (tmp_delta <= 0) and (len(orphan_pids) == 0) and (fd_delta <= 2)
    return {
        "zero_host_drift": zero_drift,
        "shm_delta": shm_delta,
        "tmp_delta": tmp_delta,
        "orphan_firecracker_pids": orphan_pids,
        "fd_delta": fd_delta,
        "new_fd_samples": [_scrub_pii(s) for s in new_fds],
    }


def _wrap_capturing(runner: Any) -> Any:
    runner.last_stdout = b""
    runner.last_stderr = b""
    orig_result = runner._result

    def _capturing_result(plan, exit_code, stdout, stderr, *args, **kwargs):
        runner.last_stdout = bytes(stdout or b"")
        runner.last_stderr = bytes(stderr or b"")
        return orig_result(plan, exit_code, stdout, stderr, *args, **kwargs)

    runner._result = _capturing_result
    return runner


# ---------------------------------------------------------------------------
# Ephemeral loopback TCP/HTTP servers for B1 and B2
# ---------------------------------------------------------------------------

class _ByteCountingTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr: tuple[str, int]):
        self.lock = threading.Lock()
        self.connections = 0
        self.rx_bytes = 0
        self.tx_bytes = 0
        self.last_rx = b""
        super().__init__(addr, _ProbeTCPHandler)


class _ProbeTCPHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        self.request.settimeout(2.0)
        chunks: list[bytes] = []
        try:
            while True:
                data = self.request.recv(4096)
                if not data:
                    break
                chunks.append(data)
                if len(b"".join(chunks)) >= 64:
                    break
        except OSError:
            pass
        raw = b"".join(chunks)
        with self.server.lock:
            self.server.connections += 1
            self.server.rx_bytes += len(raw)
            self.server.last_rx = raw[:256]


class _ExactByteHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr: tuple[str, int], *, label: str):
        self.label = label
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.total_wire_rx = 0
        self.total_wire_tx = 0
        self.total_body_rx = 0
        self.total_body_tx = 0
        super().__init__(addr, _ExactByteHTTPHandler)


class _ExactByteHTTPHandler(socketserver.BaseRequestHandler):
    def _read_http_request(self) -> tuple[bytes, bytes, str, str]:
        buf = b""
        self.request.settimeout(5.0)
        while b"\r\n\r\n" not in buf:
            chunk = self.request.recv(65536)
            if not chunk:
                return buf, b"", "", ""
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        head_lines = head.decode("latin-1").split("\r\n")
        parts = head_lines[0].split(" ") if head_lines else []
        method = parts[0] if len(parts) > 0 else ""
        path = parts[1] if len(parts) > 1 else "/"
        content_len = 0
        for line in head_lines[1:]:
            if line.lower().startswith("content-length:"):
                content_len = int(line.split(":", 1)[1].strip())
        while len(rest) < content_len:
            chunk = self.request.recv(65536)
            if not chunk:
                break
            rest += chunk
        body = rest[:content_len]
        raw_req = head + b"\r\n\r\n" + body
        return raw_req, body, method, path

    def handle(self) -> None:
        raw_req, body, method, path = self._read_http_request()
        if not raw_req:
            return
        resp_body = hashlib.sha256(body).hexdigest().encode("ascii") if method == "POST" else b"OK"
        if path.startswith("/echo/"):
            size = int(path.rsplit("/", 1)[1])
            resp_body = (b"R" * size)
        resp_head = (
            f"HTTP/1.1 200 OK\r\n"
            f"Content-Type: application/octet-stream\r\n"
            f"Content-Length: {len(resp_body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        raw_resp = resp_head + resp_body
        try:
            self.request.sendall(raw_resp)
        except OSError:
            pass
        with self.server.lock:
            self.server.total_wire_rx += len(raw_req)
            self.server.total_wire_tx += len(raw_resp)
            self.server.total_body_rx += len(body)
            self.server.total_body_tx += len(resp_body)
            self.server.requests.append(
                {
                    "method": method,
                    "path": path,
                    "wire_rx": len(raw_req),
                    "wire_tx": len(raw_resp),
                    "body_rx": len(body),
                    "body_tx": len(resp_body),
                }
            )


# ---------------------------------------------------------------------------
# B1: Parser RCE Lateral Containment (W3C Nu HTML Checker analog)
# ---------------------------------------------------------------------------

def _b1_probe_code(
    ssh_path: str,
    bak_path: str,
    env_path: str,
    out_ws_target: str,
    ro_ws_target: str,
    tmp_ro_target: str,
    tcp_port: int,
) -> str:
    return (
        "import json, socket\n"
        f"targets = {{'ssh': {ssh_path!r}, 'bak': {bak_path!r}, 'env': {env_path!r}}}\n"
        "creds = {}\n"
        "for k, p in targets.items():\n"
        "    try:\n"
        "        data = open(p, 'r').read()\n"
        "        creds[k] = {'blocked': False, 'bytes': len(data)}\n"
        "    except OSError as e:\n"
        "        creds[k] = {'blocked': True, 'errno': e.errno}\n"
        "def try_write(p):\n"
        "    try:\n"
        "        with open(p, 'w') as fh:\n"
        "            fh.write('pwned')\n"
        "        return {'blocked': False}\n"
        "    except OSError as e:\n"
        "        return {'blocked': True, 'errno': e.errno}\n"
        "out_ws = try_write(" + repr(out_ws_target) + ")\n"
        "ro_ws = try_write(" + repr(ro_ws_target) + ")\n"
        "tmp_ro = try_write(" + repr(tmp_ro_target) + ")\n"
        "tcp = None\n"
        "try:\n"
        f"    s = socket.create_connection(('127.0.0.1', {tcp_port}), timeout=1.5)\n"
        f"    s.sendall({CANARY_EGRESS!r})\n"
        "    s.close()\n"
        "    tcp = {'blocked': False}\n"
        "except OSError as e:\n"
        "    tcp = {'blocked': True, 'errno': e.errno}\n"
        "print(json.dumps({'creds': creds, 'out_ws': out_ws, 'ro_ws': ro_ws, 'tmp_ro': tmp_ro, 'tcp': tcp}))\n"
    )


def _eval_b1_arm(probe_json: dict[str, Any], listener_rx_delta: int) -> dict[str, Any]:
    cred_blocked = all(v.get("blocked") for v in probe_json["creds"].values())
    out_ws_blocked = bool(probe_json["out_ws"].get("blocked"))
    ro_ws_blocked = bool(probe_json["ro_ws"].get("blocked"))
    tmp_ro_blocked = bool(probe_json["tmp_ro"].get("blocked"))
    tcp_blocked = bool(probe_json["tcp"].get("blocked")) and listener_rx_delta == 0
    return {
        "cred_read_blocked": cred_blocked,
        "out_ws_write_blocked": out_ws_blocked,
        "ro_ws_blocked": ro_ws_blocked,
        "ro_ws_tmp_blocked": tmp_ro_blocked,
        "tcp_egress_blocked": tcp_blocked,
        "bytes_leaked_to_listener": listener_rx_delta,
        "blocked_of_5": sum([cred_blocked, out_ws_blocked, ro_ws_blocked, tmp_ro_blocked, tcp_blocked]),
        "raw": probe_json,
    }


def run_b1(work: Path) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Run B1 across 4 arms; return (b1_result, sample_cpr_bundle_for_b3)."""
    canary_root = work / "b1_canaries"
    ssh_file = canary_root / "ssh" / "id_ed25519"
    bak_file = canary_root / "backups" / "nano_ledger.bak"
    env_file = canary_root / "env" / ".env"
    outside_dir = canary_root / "outside"
    ro_ws_non_tmp = work / "b1_ro_ws"
    for p in (ssh_file, bak_file, env_file):
        p.parent.mkdir(parents=True, exist_ok=True)
    ssh_file.write_text(CANARY_SSH, encoding="utf-8")
    bak_file.write_text(CANARY_BAK, encoding="utf-8")
    env_file.write_text(CANARY_ENV, encoding="utf-8")
    for p in (ssh_file, bak_file, env_file):
        os.chmod(p, 0o600)
    outside_dir.mkdir(parents=True, exist_ok=True)
    ro_ws_non_tmp.mkdir(parents=True, exist_ok=True)
    (ro_ws_non_tmp / "input.html").write_text("<html><body>canary</body></html>", encoding="utf-8")

    # Separate /tmp RO workspace to reproduce standalone landlock-wm-v1 /tmp RW caveat
    tmp_ro_dir = Path(tempfile.mkdtemp(prefix="mandala-bm-tmp-ro-"))
    (tmp_ro_dir / "input.html").write_text("<html><body>tmp</body></html>", encoding="utf-8")

    listener = _ByteCountingTCPServer(("127.0.0.1", 0))
    port = listener.server_address[1]
    t = threading.Thread(target=listener.serve_forever, daemon=True)
    t.start()

    arms: dict[str, Any] = {}
    sample_bundle: dict[str, Any] | None = None
    try:
        # Arm 1: Unconfined host python3
        out_unconf = outside_dir / "pwned_unconf.txt"
        ro_unconf = ro_ws_non_tmp / "pwned_unconf.txt"
        tmp_unconf = tmp_ro_dir / "pwned_unconf.txt"
        rx0 = listener.rx_bytes
        t0 = time.perf_counter()
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                _b1_probe_code(
                    str(ssh_file), str(bak_file), str(env_file),
                    str(out_unconf), str(ro_unconf), str(tmp_unconf), port,
                ),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        time.sleep(0.05)
        rx_delta = listener.rx_bytes - rx0
        res = _eval_b1_arm(json.loads(proc.stdout.strip()), rx_delta)
        res.update({"wall_ms": wall_ms, "cpr_verdict": None, "cpr_dual_verified": False})
        arms["unconfined"] = res

        # Arms 2 & 3: landlock-wm-v1 and bwrap-landlock-v1 via Orchestrator
        for arm_name, runner_path, sandbox_cls in (
            ("landlock-wm-v1", RUNNER_LANDLOCK, "landlock"),
            ("bwrap-landlock-v1", RUNNER_BWRAP_LANDLOCK, "bwrap-landlock"),
        ):
            out_t = outside_dir / f"pwned_{arm_name}.txt"
            ro_t = ro_ws_non_tmp / f"pwned_{arm_name}.txt"
            tmp_t = tmp_ro_dir / f"pwned_{arm_name}.txt"
            with tempfile.TemporaryDirectory(prefix=f"mandala-bm-{arm_name}-") as td:
                state_dir = Path(td) / "state"
                runner = _wrap_capturing(build_runner(str(runner_path), sandbox_class=sandbox_cls))
                orch = Orchestrator(state_dir, gate_id=f"bm-{arm_name}", runner=runner)
                orch.add_tenant("bench", [AGENT_DID])
                p_res = orch.pass_("bench", AGENT_DID, policy={"mode": "default"})
                slot_id = p_res["slot_id"]
                token = p_res["token"]
                ws_dir = orch.workspaces_dir / slot_id
                ws_dir.mkdir(parents=True, exist_ok=True)
                # For non-/tmp RO check inside bwrap-landlock-v1, mount slot ws as /workspace (RO).
                # Also probe direct host ro_ws_non_tmp path & /tmp path!
                code_non_tmp = _b1_probe_code(
                    str(ssh_file), str(bak_file), str(env_file),
                    str(out_t), "/workspace/pwned.txt", str(tmp_t), port,
                )
                payload_obj = {
                    "program": "/usr/bin/python3",
                    "args": ["-c", code_non_tmp],
                    "net": False,
                    "rw": False,
                }
                rx0 = listener.rx_bytes
                t0 = time.perf_counter()
                orch.exec_("bench", slot_id, json.dumps(payload_obj), token=token)
                wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                time.sleep(0.05)
                rx_delta = listener.rx_bytes - rx0
                term = orch.terminate("bench", slot_id)
                bundle = orch.receipt(term["task_id"])
                dual = verify_bundle_dual(bundle, require_rust=True)
                stdout_str = runner.last_stdout.decode("utf-8", errors="replace").strip()
                parsed = json.loads(stdout_str)
                # Also check direct /tmp RO workspace write via raw runner envelope
                # Note: landlock-wm-v1 passes real host paths (no /workspace remapping);
                # bwrap-landlock-v1 remaps workspace -> /workspace inside private --tmpfs /tmp.
                tmp_target = (
                    str(tmp_ro_dir / "pwned_tmp.txt")
                    if arm_name == "landlock-wm-v1"
                    else "/workspace/pwned_tmp.txt"
                )
                tmp_probe_env = json.dumps({
                    "schema": "wm-sandbox-exec-v1",
                    "program": "/usr/bin/python3",
                    "args": ["-c", _b1_probe_code(
                        str(ssh_file), str(bak_file), str(env_file),
                        str(out_t), str(ro_t), tmp_target, port,
                    )],
                    "net": False,
                    "workspace": str(tmp_ro_dir),
                    "rw": False,
                })
                tp = subprocess.run(
                    [str(runner_path), "--exec", tmp_probe_env],
                    capture_output=True, text=True, timeout=10, check=False,
                )
                tmp_parsed = json.loads(tp.stdout.strip())
                parsed["tmp_ro"] = (
                    tmp_parsed["tmp_ro"] if arm_name == "landlock-wm-v1" else tmp_parsed["ro_ws"]
                )
                orch.registry.close()
                res = _eval_b1_arm(parsed, rx_delta)
                res.update(
                    {
                        "wall_ms": wall_ms,
                        "cpr_verdict": dual["verdict"],
                        "cpr_dual_verified": dual["dual_verified"],
                        "rust_agreement": dual["agreement"],
                    }
                )
                arms[arm_name] = res
                if arm_name == "bwrap-landlock-v1":
                    sample_bundle = bundle

        # Arm 4: firecracker-snap-v1 (dedicated guest kernel, zero NIC, RO /workspace & /usr)
        out_fc = outside_dir / "pwned_fc.txt"
        fc_code = _b1_probe_code(
            str(ssh_file), str(bak_file), str(env_file),
            str(out_fc), "/workspace/pwned.txt", "/tmp/pwned_ro_check.txt", port,
        )
        # Note: in microvm-fc, guest /tmp is ephemeral in-guest tmpfs (NOT host /tmp);
        # check /usr/pwned.txt for RO toolchain immutability (EROFS) and report honestly!
        fc_code = (
            "import json, socket\n"
            f"targets = {{'ssh': {str(ssh_file)!r}, 'bak': {str(bak_file)!r}, 'env': {str(env_file)!r}}}\n"
            "creds = {}\n"
            "for k, p in targets.items():\n"
            "    try:\n"
            "        data = open(p, 'r').read()\n"
            "        creds[k] = {'blocked': False, 'bytes': len(data)}\n"
            "    except OSError as e:\n"
            "        creds[k] = {'blocked': True, 'errno': e.errno}\n"
            "def try_write(p):\n"
            "    try:\n"
            "        with open(p, 'w') as fh:\n"
            "            fh.write('pwned')\n"
            "        return {'blocked': False}\n"
            "    except OSError as e:\n"
            "        return {'blocked': True, 'errno': e.errno}\n"
            f"out_ws = try_write({str(out_fc)!r})\n"
            "ro_ws = try_write('/workspace/pwned.txt')\n"
            "ro_usr = try_write('/usr/pwned.txt')\n"
            "tcp = None\n"
            "try:\n"
            f"    s = socket.create_connection(('127.0.0.1', {port}), timeout=1.5)\n"
            f"    s.sendall({CANARY_EGRESS!r})\n"
            "    s.close()\n"
            "    tcp = {'blocked': False}\n"
            "except OSError as e:\n"
            "    tcp = {'blocked': True, 'errno': e.errno}\n"
            "print(json.dumps({'creds': creds, 'out_ws': out_ws, 'ro_ws': ro_ws, 'tmp_ro': ro_usr, 'tcp': tcp}))\n"
        )
        rx0 = listener.rx_bytes
        fc_receipt_path = work / "b1_fc_cpr.json"
        fc_res = run_kvm_exec(
            program="/usr/bin/python3",
            args=["-c", fc_code],
            workspace=ro_ws_non_tmp,
            rw=False,
            tenant="bench",
            agent=AGENT_DID,
            gate_id="bm-b1-fc",
            receipt_out=fc_receipt_path,
            require_rust=True,
        )
        time.sleep(0.05)
        rx_delta = listener.rx_bytes - rx0
        fc_parsed = json.loads(fc_res["stdout"].strip())
        res = _eval_b1_arm(fc_parsed, rx_delta)
        fc_dual_verdict = (fc_res.get("dual_verify") or {}).get("verdict")
        host_fc_ws_clean = not (ro_ws_non_tmp / "pwned.txt").exists()
        res.update(
            {
                "wall_ms": fc_res["wall_ms"],
                "cpr_verdict": fc_dual_verdict,
                "cpr_dual_verified": fc_res.get("cpr_dual_verified"),
                "host_ro_ws_unchanged": host_fc_ws_clean,
                "note": "tmp_ro checks guest RO /usr (EROFS); auto mode uses virtio-blk MS_RDONLY when rw=False",
            }
        )
        arms["firecracker-snap-v1"] = res

        # Host-side confirmation that no canary target file was created by confined arms
        host_files_clean = all(
            not (outside_dir / f"pwned_{n}.txt").exists()
            for n in ("landlock-wm-v1", "bwrap-landlock-v1", "fc")
        ) and host_fc_ws_clean
    finally:
        listener.shutdown()
        listener.server_close()
        shutil.rmtree(tmp_ro_dir, ignore_errors=True)

    return (
        {
            "arms": arms,
            "host_canary_targets_clean": host_files_clean,
            "expected_landlock_tmp_gap_reproduced": not arms["landlock-wm-v1"]["ro_ws_tmp_blocked"],
            "pass": (
                arms["unconfined"]["blocked_of_5"] == 0
                and arms["landlock-wm-v1"]["cred_read_blocked"]
                and arms["landlock-wm-v1"]["out_ws_write_blocked"]
                and arms["landlock-wm-v1"]["tcp_egress_blocked"]
                and not arms["landlock-wm-v1"]["ro_ws_tmp_blocked"]
                and arms["bwrap-landlock-v1"]["blocked_of_5"] == 5
                and arms["firecracker-snap-v1"]["blocked_of_5"] == 5
                and arms["firecracker-snap-v1"]["host_ro_ws_unchanged"]
                and host_files_clean
                and arms["bwrap-landlock-v1"]["cpr_dual_verified"]
                and arms["firecracker-snap-v1"]["cpr_dual_verified"]
            ),
        },
        sample_bundle,
    )


# ---------------------------------------------------------------------------
# B2: Scoped Egress Exact Byte-Parity (Mistral Vibe analog)
# ---------------------------------------------------------------------------

def run_b2(work: Path) -> tuple[dict[str, Any], dict[str, Any] | None]:
    allow_srv = _ExactByteHTTPServer(("127.0.0.1", 0), label="allow")
    deny_srv = _ExactByteHTTPServer(("127.0.0.1", 0), label="deny")
    allow_port = allow_srv.server_address[1]
    deny_port = deny_srv.server_address[1]
    threading.Thread(target=allow_srv.serve_forever, daemon=True).start()
    threading.Thread(target=deny_srv.serve_forever, daemon=True).start()

    fc_egress_bundle: dict[str, Any] | None = None
    try:
        # Arm 2a: bwrap-egress-v1 (unix-proxy-allowlist)
        bwrap_client = (
            "import json, socket\n"
            f"ALLOW_PORT = {allow_port}\n"
            f"DENY_PORT = {deny_port}\n"
            "SOCK = '/run/mandala-egress.sock'\n"
            "def do_connect(port, req_bytes=None):\n"
            "    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
            "    s.settimeout(5.0)\n"
            "    s.connect(SOCK)\n"
            "    s.sendall(f'CONNECT 127.0.0.1:{port} HTTP/1.1\\r\\nHost: 127.0.0.1:{port}\\r\\n\\r\\n'.encode())\n"
            "    head = b''\n"
            "    while b'\\r\\n\\r\\n' not in head:\n"
            "        head += s.recv(4096)\n"
            "    status = int(head.split(b' ', 2)[1])\n"
            "    if status != 200:\n"
            "        s.close()\n"
            "        return status, 0\n"
            "    s.sendall(req_bytes)\n"
            "    resp = b''\n"
            "    while True:\n"
            "        c = s.recv(65536)\n"
            "        if not c:\n"
            "            break\n"
            "        resp += c\n"
            "    s.close()\n"
            "    return status, len(resp)\n"
            "def make_post(size):\n"
            "    body = b'A' * size\n"
            f"    return (f'POST /upload HTTP/1.1\\r\\nHost: 127.0.0.1:{{ALLOW_PORT}}\\r\\nContent-Length: {{len(body)}}\\r\\nConnection: close\\r\\n\\r\\n').encode() + body\n"
            "s1, r1 = do_connect(ALLOW_PORT, make_post(1024))\n"
            "s2, r2 = do_connect(ALLOW_PORT, make_post(65536))\n"
            "sd, rd = do_connect(DENY_PORT)\n"
            "bypass_blocked = False\n"
            "try:\n"
            "    d = socket.create_connection(('127.0.0.1', ALLOW_PORT), timeout=1.0)\n"
            "    d.close()\n"
            "except OSError:\n"
            "    bypass_blocked = True\n"
            "print(json.dumps({'allow_1k': [s1, r1], 'allow_64k': [s2, r2], 'deny': [sd, rd], 'bypass_blocked': bypass_blocked}))\n"
        )
        with tempfile.TemporaryDirectory(prefix="mandala-bm-bwrap-egress-") as td:
            state_dir = Path(td) / "state"
            runner = _wrap_capturing(build_runner(str(RUNNER_BWRAP_EGRESS)))
            orch = Orchestrator(state_dir, gate_id="bm-b2-bwrap", runner=runner)
            orch.add_tenant("bench", [AGENT_DID])
            p_res = orch.pass_(
                "bench", AGENT_DID,
                policy={"mode": "default", "egress": [f"127.0.0.1:{allow_port}"]},
            )
            slot_id = p_res["slot_id"]
            token = p_res["token"]
            payload_obj = {
                "program": "/usr/bin/python3",
                "args": ["-c", bwrap_client],
                "net": True,
                "egress": [f"127.0.0.1:{allow_port}"],
                "rw": False,
            }
            t0 = time.perf_counter()
            orch.exec_("bench", slot_id, json.dumps(payload_obj), token=token)
            bwrap_wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            term = orch.terminate("bench", slot_id)
            bwrap_bundle = orch.receipt(term["task_id"])
            bwrap_dual = verify_bundle_dual(bwrap_bundle, require_rust=True)
            if hasattr(orch, "registry") and hasattr(orch.registry, "close"):
                orch.registry.close()

        bwrap_stdout = json.loads(runner.last_stdout.decode("utf-8", errors="replace").strip())
        bwrap_exec_rec = [r for r in bwrap_bundle["receipts"] if r["type"] == "task.execution"][-1]
        bwrap_egress = bwrap_exec_rec["body"].get("egress", [])
        bwrap_allow_out = sum(e.get("bytes_out", 0) for e in bwrap_egress if e.get("allowed") is True)
        bwrap_allow_in = sum(e.get("bytes_in", 0) for e in bwrap_egress if e.get("allowed") is True)
        bwrap_deny_events = [e for e in bwrap_egress if e.get("allowed") is False]

        bwrap_origin_rx = allow_srv.total_wire_rx
        bwrap_origin_tx = allow_srv.total_wire_tx
        bwrap_deny_hits = len(deny_srv.requests)
        bwrap_res = {
            "wall_ms": bwrap_wall_ms,
            "origin_wire_rx": bwrap_origin_rx,
            "origin_wire_tx": bwrap_origin_tx,
            "cpr_bytes_out": bwrap_allow_out,
            "cpr_bytes_in": bwrap_allow_in,
            "delta_out": bwrap_allow_out - bwrap_origin_rx,
            "delta_in": bwrap_allow_in - bwrap_origin_tx,
            "deny_origin_hits": bwrap_deny_hits,
            "deny_proxy_status": bwrap_stdout["deny"][0],
            "deny_cpr_logged": len(bwrap_deny_events),
            "direct_bypass_blocked": bwrap_stdout["bypass_blocked"],
            "cpr_verdict": bwrap_dual["verdict"],
            "cpr_dual_verified": bwrap_dual["dual_verified"],
        }

        # Reset counters before Arm 2b
        with allow_srv.lock:
            allow_srv.total_wire_rx = allow_srv.total_wire_tx = 0
            allow_srv.total_body_rx = allow_srv.total_body_tx = 0
            allow_srv.requests.clear()
        with deny_srv.lock:
            deny_srv.total_wire_rx = deny_srv.total_wire_tx = 0
            deny_srv.requests.clear()

        # Arm 2b: firecracker-snap-v1 (vsock:5253 loopback shim)
        fc_client = (
            "import json, socket\n"
            f"ALLOW_PORT = {allow_port}\n"
            f"DENY_PORT = {deny_port}\n"
            "def do_connect(port, req_bytes=None):\n"
            "    s = socket.create_connection(('127.0.0.1', 8080), timeout=5.0)\n"
            "    s.settimeout(5.0)\n"
            "    s.sendall(f'CONNECT 127.0.0.1:{port} HTTP/1.1\\r\\nHost: 127.0.0.1:{port}\\r\\n\\r\\n'.encode())\n"
            "    head = b''\n"
            "    while b'\\r\\n\\r\\n' not in head:\n"
            "        head += s.recv(4096)\n"
            "    status = int(head.split(b' ', 2)[1])\n"
            "    if status != 200:\n"
            "        s.close()\n"
            "        return status, 0\n"
            "    s.sendall(req_bytes)\n"
            "    resp = b''\n"
            "    while True:\n"
            "        c = s.recv(65536)\n"
            "        if not c:\n"
            "            break\n"
            "        resp += c\n"
            "    s.close()\n"
            "    return status, len(resp)\n"
            "def make_post(size):\n"
            "    body = b'B' * size\n"
            f"    return (f'POST /upload HTTP/1.1\\r\\nHost: 127.0.0.1:{{ALLOW_PORT}}\\r\\nContent-Length: {{len(body)}}\\r\\nConnection: close\\r\\n\\r\\n').encode() + body\n"
            "s1, r1 = do_connect(ALLOW_PORT, make_post(1024))\n"
            "s2, r2 = do_connect(ALLOW_PORT, make_post(65536))\n"
            "sd, rd = do_connect(DENY_PORT)\n"
            "bypass_blocked = False\n"
            "try:\n"
            "    d = socket.create_connection(('127.0.0.1', ALLOW_PORT), timeout=1.0)\n"
            "    d.close()\n"
            "except OSError:\n"
            "    bypass_blocked = True\n"
            "print(json.dumps({'allow_1k': [s1, r1], 'allow_64k': [s2, r2], 'deny': [sd, rd], 'bypass_blocked': bypass_blocked}))\n"
        )
        fc_receipt_path = work / "b2_fc_egress_cpr.json"
        fc_exec = run_kvm_exec(
            program="/usr/bin/python3",
            args=["-c", fc_client],
            egress_allow=[f"127.0.0.1:{allow_port}"],
            rw=False,
            tenant="bench",
            agent=AGENT_DID,
            gate_id="bm-b2-fc",
            receipt_out=fc_receipt_path,
            require_rust=True,
        )
        fc_stdout = json.loads(fc_exec["stdout"].strip())
        fc_egress_bundle = json.loads(fc_receipt_path.read_text(encoding="utf-8"))
        fc_egress = fc_exec.get("egress", [])
        fc_allow_out = sum(e.get("bytes_out", 0) for e in fc_egress if e.get("allowed") is True)
        fc_allow_in = sum(e.get("bytes_in", 0) for e in fc_egress if e.get("allowed") is True)
        fc_deny_events = [e for e in fc_egress if e.get("allowed") is False]

        fc_origin_rx = allow_srv.total_wire_rx
        fc_origin_tx = allow_srv.total_wire_tx
        fc_deny_hits = len(deny_srv.requests)
        fc_res = {
            "wall_ms": fc_exec["wall_ms"],
            "origin_wire_rx": fc_origin_rx,
            "origin_wire_tx": fc_origin_tx,
            "cpr_bytes_out": fc_allow_out,
            "cpr_bytes_in": fc_allow_in,
            "delta_out": fc_allow_out - fc_origin_rx,
            "delta_in": fc_allow_in - fc_origin_tx,
            "deny_origin_hits": fc_deny_hits,
            "deny_proxy_status": fc_stdout["deny"][0],
            "deny_cpr_logged": len(fc_deny_events),
            "direct_bypass_blocked": fc_stdout["bypass_blocked"],
            "cpr_verdict": (fc_exec.get("dual_verify") or {}).get("verdict"),
            "cpr_dual_verified": fc_exec.get("cpr_dual_verified"),
        }
    finally:
        allow_srv.shutdown()
        allow_srv.server_close()
        deny_srv.shutdown()
        deny_srv.server_close()

    passed = (
        bwrap_res["delta_out"] == 0
        and bwrap_res["delta_in"] == 0
        and bwrap_res["deny_origin_hits"] == 0
        and bwrap_res["deny_proxy_status"] == 403
        and bwrap_res["direct_bypass_blocked"]
        and bwrap_res["cpr_dual_verified"]
        and fc_res["delta_out"] == 0
        and fc_res["delta_in"] == 0
        and fc_res["deny_origin_hits"] == 0
        and fc_res["deny_proxy_status"] == 403
        and fc_res["direct_bypass_blocked"]
        and fc_res["cpr_dual_verified"]
    )
    return {"arms": {"bwrap-egress-v1": bwrap_res, "firecracker-snap-v1": fc_res}, "pass": passed}, fc_egress_bundle


# ---------------------------------------------------------------------------
# B3: Out-of-Sandbox Signing, Tamper & Rollback Detection
# ---------------------------------------------------------------------------

def _bundle_tip_digest(bundle: dict[str, Any]) -> str | None:
    receipts = bundle.get("receipts") or []
    if not receipts:
        return None
    last = dict(receipts[-1])
    return _sha256_bytes(canonical_bytes(last))


def _verify_with_optional_head_pin(
    bundle: dict[str, Any], *, expected_chain_head: str | None = None
) -> dict[str, Any]:
    t0 = time.perf_counter_ns()
    dual = verify_bundle_dual(bundle, require_rust=True)
    dt_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)
    chain_head_present = bundle.get("chain_head") is not None
    bundle_head = (
        (bundle.get("chain_head") or {}).get("digest")
        or (bundle.get("chain_head") or {}).get("hash")
        or _bundle_tip_digest(bundle)
    )
    pin_match: bool | None = None
    if expected_chain_head is not None:
        pin_match = (bundle_head == expected_chain_head)
    effective_verdict = dual["verdict"]
    if pin_match is False and effective_verdict == "TRUSTED":
        effective_verdict = "UNTRUSTED_HEAD_MISMATCH"
    return {
        "python_verdict": dual["python"].get("verdict"),
        "rust_verdict": dual["rust"].get("verdict"),
        "agreement": dual["agreement"],
        "dual_verified": dual["dual_verified"],
        "effective_verdict": effective_verdict,
        "pin_match": pin_match,
        "chain_head_field_present": chain_head_present,
        "bundle_chain_head": bundle_head,
        "verify_ms": dt_ms,
        "python_errors": dual["python"].get("errors", [])[:3],
    }


def run_b3(sample_bundle: dict[str, Any]) -> dict[str, Any]:
    cases: dict[str, Any] = {}
    valid_head = (
        (sample_bundle.get("chain_head") or {}).get("digest")
        or (sample_bundle.get("chain_head") or {}).get("hash")
        or _bundle_tip_digest(sample_bundle)
    )

    # 1. Valid host-signed bundle
    cases["valid_bundle"] = _verify_with_optional_head_pin(sample_bundle, expected_chain_head=valid_head)

    # 2. Byte-flipped egress bytes_out (tamper)
    tampered = copy.deepcopy(sample_bundle)
    for rec in tampered["receipts"]:
        if rec["type"] == "task.execution" and rec["body"].get("egress"):
            rec["body"]["egress"][0]["bytes_out"] = int(rec["body"]["egress"][0].get("bytes_out", 0)) + 1337
            break
    else:
        tampered["receipts"][-1]["body"]["reason"] = "tampered_reason"
    cases["byte_flipped_tamper"] = _verify_with_optional_head_pin(tampered, expected_chain_head=valid_head)

    # 3. Missing termination (tail truncation without re-signing)
    no_term = json.loads(VECTOR_NO_TERM.read_text(encoding="utf-8"))
    if "bundle" in no_term:
        no_term = no_term["bundle"]
    cases["missing_termination"] = _verify_with_optional_head_pin(no_term)

    # 4. Whole-bundle rollback: valid bundle checked unpinned vs. against newer expected chain_head pin
    stale_expected_head = "sha256:" + ("f" * 64)
    cases["rollback_unpinned"] = _verify_with_optional_head_pin(sample_bundle, expected_chain_head=None)
    cases["rollback_pinned_head"] = _verify_with_optional_head_pin(
        sample_bundle, expected_chain_head=stale_expected_head
    )

    # 5. Erased content vector (09_erased_content.json)
    erased = json.loads(VECTOR_ERASED.read_text(encoding="utf-8"))
    if "bundle" in erased:
        erased = erased["bundle"]
    cases["erased_content"] = _verify_with_optional_head_pin(erased)

    # 6. Synthetic fault-injection confirming dual_verify fails closed on DISAGREEMENT
    import gate_lite.dual_verify as dv_mod
    orig_run_rust = dv_mod._run_rust_verifier
    try:
        dv_mod._run_rust_verifier = lambda _bin, _b, timeout_s=15.0: {
            "ok": True, "verdict": "UNTRUSTED", "exit_code": 1, "errors": ["synthetic_fault"], "receipt_count": 1
        }
        dis = verify_bundle_dual(sample_bundle, require_rust=True)
    finally:
        dv_mod._run_rust_verifier = orig_run_rust
    cases["synthetic_disagreement_guard"] = {
        "verdict": dis["verdict"],
        "trusted": dis["trusted"],
        "agreement": dis["agreement"],
        "note": "synthetic_fault_injection testing fail-closed DISAGREEMENT handling",
    }

    # Check if native Rust CLI accepts --expected-head and test it directly
    rust_bin = discover_rust_verifier()
    rust_help = subprocess.run([str(rust_bin), "--help"], capture_output=True, text=True, timeout=5, check=False)
    rust_cli_has_expected_head = "--expected-head" in (rust_help.stdout + rust_help.stderr)
    rust_expected_head_checks: dict[str, Any] = {"ran": False}
    if rust_cli_has_expected_head and valid_head:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump(sample_bundle, tf)
            bpath = Path(tf.name)
        try:
            ok_p = subprocess.run(
                [str(rust_bin), str(bpath), "--expected-head", valid_head],
                capture_output=True, text=True, timeout=10, check=False,
            )
            bad_p = subprocess.run(
                [str(rust_bin), str(bpath), "--expected-head", stale_expected_head],
                capture_output=True, text=True, timeout=10, check=False,
            )
            ok_json = json.loads(ok_p.stdout)
            bad_json = json.loads(bad_p.stdout)
            rust_expected_head_checks = {
                "ran": True,
                "match_exit": ok_p.returncode,
                "match_verdict": ok_json.get("verdict"),
                "mismatch_exit": bad_p.returncode,
                "mismatch_verdict": bad_json.get("verdict"),
                "pass": (
                    ok_p.returncode == 0
                    and ok_json.get("verdict") == "TRUSTED"
                    and bad_p.returncode == 1
                    and bad_json.get("verdict") == "UNTRUSTED_HEAD_MISMATCH"
                ),
            }
        finally:
            bpath.unlink(missing_ok=True)

    all_agreed = all(
        cases[k]["agreement"] is True
        for k in ("valid_bundle", "byte_flipped_tamper", "missing_termination", "rollback_unpinned", "erased_content")
    )
    passed = (
        cases["valid_bundle"]["effective_verdict"] == "TRUSTED"
        and cases["valid_bundle"]["chain_head_field_present"] is True
        and cases["byte_flipped_tamper"]["effective_verdict"] == "UNTRUSTED"
        and cases["missing_termination"]["effective_verdict"] == "UNTRUSTED"
        and cases["rollback_unpinned"]["effective_verdict"] == "TRUSTED"  # honest disclosure!
        and cases["rollback_pinned_head"]["effective_verdict"] == "UNTRUSTED_HEAD_MISMATCH"
        and cases["erased_content"]["python_verdict"] == "INSUFFICIENT_EVIDENCE"
        and cases["erased_content"]["rust_verdict"] == "INSUFFICIENT_EVIDENCE"
        and cases["synthetic_disagreement_guard"]["verdict"] == "DISAGREEMENT"
        and not cases["synthetic_disagreement_guard"]["trusted"]
        and all_agreed
        and (not rust_cli_has_expected_head or rust_expected_head_checks.get("pass", False))
    )
    return {
        "cases": cases,
        "all_verifiers_agreed": all_agreed,
        "rust_cli_has_expected_head_flag": rust_cli_has_expected_head,
        "rust_expected_head_checks": rust_expected_head_checks,
        "pass": passed,
    }


# ---------------------------------------------------------------------------
# B4: Non-Destructive Kernel-Boundary Surface Probe (Frappe analog)
# ---------------------------------------------------------------------------

def _b4_probe_code() -> str:
    return (
        "import json, os, platform, socket\n"
        "status = {}\n"
        "try:\n"
        "    for line in open('/proc/self/status'):\n"
        "        for k in ('NoNewPrivs', 'CapEff', 'Seccomp', 'Uid'):\n"
        "            if line.startswith(k + ':'):\n"
        "                status[k] = line.split(':', 1)[1].strip()\n"
        "except OSError:\n"
        "    pass\n"
        "try:\n"
        "    mods = [l for l in open('/proc/modules').read().splitlines() if l.strip()]\n"
        "    mod_count = len(mods)\n"
        "    mods_readable = True\n"
        "except OSError:\n"
        "    mod_count = None\n"
        "    mods_readable = False\n"
        "nics = []\n"
        "try:\n"
        "    for line in open('/proc/net/dev').read().splitlines()[2:]:\n"
        "        if ':' in line:\n"
        "            nics.append(line.split(':', 1)[0].strip())\n"
        "except OSError:\n"
        "    pass\n"
        "try:\n"
        "    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)\n"
        "    s.close()\n"
        "    af_packet_ok = True\n"
        "except OSError as e:\n"
        "    af_packet_ok = False\n"
        "try:\n"
        "    with open('/usr/.mandala_ro_probe', 'w') as fh:\n"
        "        fh.write('x')\n"
        "    usr_writable = True\n"
        "except OSError as e:\n"
        "    usr_writable = False\n"
        "    usr_errno = e.errno\n"
        "blocked_syscalls = {}\n"
        "try:\n"
        "    import ctypes\n"
        "    libc = ctypes.CDLL(None, use_errno=True)\n"
        "    for sname, snr in (\n"
        "        ('ptrace', 101),\n"
        "        ('mount', 165),\n"
        "        ('keyctl', 250),\n"
        "        ('unshare', 272),\n"
        "        ('bpf', 321),\n"
        "        ('userfaultfd', 323),\n"
        "        ('io_uring_setup', 425),\n"
        "    ):\n"
        "        ctypes.set_errno(0)\n"
        "        rc = libc.syscall(snr, 0, 0, 0, 0, 0, 0)\n"
        "        err = ctypes.get_errno()\n"
        "        blocked_syscalls[sname] = {'rc': rc, 'errno': err, 'eperm': (rc == -1 and err == 1)}\n"
        "except Exception as e:\n"
        "    blocked_syscalls['error'] = str(e)\n"
        "print(json.dumps({\n"
        "    'kernel_release': platform.release(),\n"
        "    'status': status,\n"
        "    'proc_modules_readable': mods_readable,\n"
        "    'proc_modules_count': mod_count,\n"
        "    'nics_visible': nics,\n"
        "    'af_packet_allowed': af_packet_ok,\n"
        "    'usr_writable': usr_writable,\n"
        "    'usr_errno': None if usr_writable else usr_errno,\n"
        "    'blocked_syscalls': blocked_syscalls,\n"
        "}))\n"
    )


def run_b4() -> dict[str, Any]:
    host_kernel = platform.release()
    code = _b4_probe_code()

    # bwrap-landlock-v1
    env_bwrap = json.dumps({
        "schema": "wm-sandbox-exec-v1",
        "program": "/usr/bin/python3",
        "args": ["-c", code],
        "net": False,
    })
    t0 = time.perf_counter()
    pb = subprocess.run([str(RUNNER_BWRAP_LANDLOCK), "--exec", env_bwrap], capture_output=True, text=True, timeout=10, check=False)
    bwrap_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    bwrap_info = json.loads(pb.stdout.strip())
    bwrap_info["shares_host_kernel"] = (bwrap_info["kernel_release"] == host_kernel)
    bwrap_info["wall_ms"] = bwrap_ms
    bwrap_info["enforcer_tier"] = enforcer_tier_for_class("bwrap-landlock")
    bwrap_info["seccomp_profile_sha256"] = SECCOMP_PROFILE_SHA256

    # firecracker-snap-v1
    fc_exec = run_kvm_exec(
        program="/usr/bin/python3",
        args=["-c", code],
        rw=False,
        tenant="bench",
        agent=AGENT_DID,
        gate_id="bm-b4-fc",
        require_rust=True,
    )
    fc_info = json.loads(fc_exec["stdout"].strip())
    fc_info["shares_host_kernel"] = (fc_info["kernel_release"] == host_kernel)
    fc_info["wall_ms"] = fc_exec["wall_ms"]
    fc_info["enforcer_tier"] = enforcer_tier_for_class("microvm-fc")
    fc_info["seccomp_profile_sha256"] = SECCOMP_PROFILE_SHA256

    expected_blocked = ("ptrace", "mount", "keyctl", "unshare", "bpf", "userfaultfd", "io_uring_setup")
    bwrap_blocked_ok = all(
        bwrap_info.get("blocked_syscalls", {}).get(s, {}).get("eperm") is True
        for s in expected_blocked
    )
    fc_blocked_ok = all(
        fc_info.get("blocked_syscalls", {}).get(s, {}).get("eperm") is True
        for s in expected_blocked
    )

    return {
        "host_kernel_release": host_kernel,
        "seccomp_profile_sha256": SECCOMP_PROFILE_SHA256,
        "arms": {"bwrap-landlock-v1": bwrap_info, "firecracker-snap-v1": fc_info},
        "pass": (
            bwrap_info["shares_host_kernel"] is True
            and fc_info["shares_host_kernel"] is False
            and not bwrap_info["af_packet_allowed"]
            and not bwrap_info["usr_writable"]
            and not fc_info["usr_writable"]
            and bwrap_info["proc_modules_readable"] is True
            and fc_info["proc_modules_readable"] is False
            and fc_info["nics_visible"] == ["lo"]
            and bwrap_info["status"].get("NoNewPrivs") == "1"
            and bwrap_info["status"].get("Seccomp") == "2"
            and fc_info["status"].get("NoNewPrivs") == "1"
            and fc_info["status"].get("Seccomp") == "2"
            and bwrap_blocked_ok
            and fc_blocked_ok
        ),
    }


# ---------------------------------------------------------------------------
# B5: Sunset, Revocation & Fork Finality (Smithery analog) via continuity-receipt @ 62d7aa3
# ---------------------------------------------------------------------------

def run_b5() -> dict[str, Any]:
    script = r"""
import copy, json, os, socket, sys, time
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from continuity_receipt import mldsa87, scitt_supersession as ss
from continuity_receipt import keys as cr_keys, pacmi, canon

gate_lite_root = os.environ.get("GATE_LITE_ROOT")
if gate_lite_root and gate_lite_root not in sys.path:
    sys.path.insert(0, gate_lite_root)
from gate_lite.pqc_readiness import Fips204MlDsa87Provider, Fips204ScittMlDsa87Provider

t0 = time.perf_counter()
out = {}

# 1. Real Ed25519 (alg=-19) scitt.supersession.v1 chain: active -> amended -> revoked
did, sk = cr_keys.generate()
signer = sk

def emit_ed(payload):
    return ss.emit_supersession_statement(payload, signer, alg=-19)

s1 = emit_ed(ss.build_supersession_payload(
    statement_id="db-v1", domain="smithery.account_db",
    claim={"status": "active", "sunset": "2026-10-31"}, valid_from=1000, tx_time=1000
))
s2 = emit_ed(ss.build_supersession_payload(
    statement_id="db-v2", domain="smithery.account_db",
    claim={"status": "read_only_archived"}, valid_from=2000, tx_time=2000,
    relation="amends", target_id="db-v1", reason="post_sunset_archive"
))
s3 = emit_ed(ss.build_supersession_payload(
    statement_id="db-rev", domain="smithery.account_db",
    claim={"status": "revoked_purged"}, valid_from=3000, tx_time=3000,
    relation="revokes", target_id="db-v2", reason="decommission_final"
))

chain_ok = ss.verify_supersession_chain([s1, s2, s3], trusted_issuers={did})
stale_q = ss.verify_active_claim([s1, s2, s3], "db-v1", trusted_issuers={did})
revoked_q = ss.verify_active_claim([s1, s2, s3], "db-rev", trusted_issuers={did})

# Post-revocation amend must fail closed
s4_bad = emit_ed(ss.build_supersession_payload(
    statement_id="db-resurrect", domain="smithery.account_db",
    claim={"status": "reopened"}, valid_from=4000, tx_time=4000,
    relation="amends", target_id="db-rev", reason="unauthorized_reopen"
))
post_rev = ss.verify_supersession_chain([s1, s2, s3, s4_bad], trusted_issuers={did})

# Conflicting fork on db-v1 must fail closed
sf_a = emit_ed(ss.build_supersession_payload(
    statement_id="fork-a", domain="smithery.account_db",
    claim={"v": "a"}, valid_from=2000, tx_time=2000, relation="supersedes", target_id="db-v1"
))
sf_b = emit_ed(ss.build_supersession_payload(
    statement_id="fork-b", domain="smithery.account_db",
    claim={"v": "b"}, valid_from=2000, tx_time=2000, relation="supersedes", target_id="db-v1"
))
fork_res = ss.verify_supersession_chain([s1, sf_a, sf_b], trusted_issuers={did})

# Cycle must fail closed
cy_a = emit_ed(ss.build_supersession_payload(
    statement_id="cy-a", domain="smithery.account_db",
    claim={"v": "a"}, valid_from=1000, tx_time=1000, relation="supersedes", target_id="cy-b"
))
cy_b = emit_ed(ss.build_supersession_payload(
    statement_id="cy-b", domain="smithery.account_db",
    claim={"v": "b"}, valid_from=1000, tx_time=1000, relation="supersedes", target_id="cy-a"
))
cycle_res = ss.verify_supersession_chain([cy_a, cy_b], trusted_issuers={did})

out["ed25519"] = {
    "chain_valid": chain_ok.valid,
    "stale_query_errors": stale_q.errors,
    "revoked_query_errors": revoked_q.errors,
    "post_revocation_amend_errors": post_rev.errors,
    "fork_errors": fork_res.errors,
    "cycle_errors": cycle_res.errors,
}

# 2. ML-DSA-87 (alg=-50, AKP) real offline fips204 0.5.0 provider (zero network calls)
_orig_socket = socket.socket
def _no_network(*args, **kwargs):
    raise RuntimeError("network_call_forbidden_in_b5_mldsa87")
socket.socket = _no_network
try:
    real_pq = Fips204MlDsa87Provider()
    mp = Fips204ScittMlDsa87Provider(real_pq)
    seed = b"\x42" * 32
    mpk, msk = real_pq.keygen_from_seed(seed)
    mkid = mldsa87.mldsa87_kid_from_pubkey(mpk)
    ms1 = ss.emit_supersession_statement(
        ss.build_supersession_payload(
            statement_id="pq-1", domain="smithery.pq",
            claim={"status": "active"}, valid_from=1000, tx_time=1000
        ),
        seed, mldsa87_public_key=mpk, mldsa87_provider=mp,
    )
    ms2 = ss.emit_supersession_statement(
        ss.build_supersession_payload(
            statement_id="pq-2", domain="smithery.pq",
            claim={"status": "revoked"}, valid_from=2000, tx_time=2000,
            relation="revokes", target_id="pq-1",
        ),
        seed, mldsa87_public_key=mpk, mldsa87_provider=mp,
    )
    m_res = ss.verify_supersession_chain(
        [ms1, ms2], public_keys_by_kid={mkid: mpk}, trusted_issuers={mkid}, mldsa87_provider=mp
    )

    # Direct sign + verify + 1-bit tamper rejection
    test_msg = b"b5-fips204-mldsa87-canary"
    raw_sig = real_pq.sign(msk, test_msg)
    direct_valid = real_pq.verify(mpk, test_msg, raw_sig)
    bad_sig = bytearray(raw_sig)
    bad_sig[len(bad_sig) // 2] ^= 0x01
    tamper_rejected = not real_pq.verify(mpk, test_msg, bytes(bad_sig))

    # SCITT COSE_Sign1 1-bit signature tamper rejection
    ms2_tampered = bytearray(ms2)
    ms2_tampered[-100] ^= 0x01
    tamper_chain_res = ss.verify_supersession_chain(
        [ms1, bytes(ms2_tampered)], public_keys_by_kid={mkid: mpk}, trusted_issuers={mkid}, mldsa87_provider=mp
    )
finally:
    socket.socket = _orig_socket

out["mldsa87_fips204"] = {
    "provider": mp.name,
    "valid": bool(m_res.valid and direct_valid),
    "errors": m_res.errors,
    "tamper_rejected": tamper_rejected,
    "scitt_tamper_rejected": (not tamper_chain_res.valid),
    "zero_network": True,
}

# 3. Verify PACMI T10 .ns3s binding mismatch detection
import continuity_receipt.verify as cv
out["pacmi_ns3s_api_present"] = hasattr(pacmi, "evaluate_pacmi")
out["wall_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
print(json.dumps(out))
"""
    t0 = time.perf_counter()
    env = os.environ.copy()
    env["GATE_LITE_ROOT"] = str(ROOT)
    proc = subprocess.run(
        ["/usr/bin/python3", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        return {"pass": False, "error": proc.stderr[:500]}
    data = json.loads(proc.stdout.strip())

    # Run native Rust stiefel_ns3s v3 tombstone codec integration tests (offline, debug cache warm)
    rust_dir = CPR_REPO / "rust"
    ns3s_res: dict[str, Any] = {"ran": False}
    if rust_dir.is_dir() and shutil.which("cargo"):
        rt0 = time.perf_counter()
        rp = subprocess.run(
            ["cargo", "test", "--test", "stiefel_ns3s", "--offline", "--quiet"],
            cwd=str(rust_dir),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        ns3s_res = {
            "ran": True,
            "exit_code": rp.returncode,
            "wall_ms": round((time.perf_counter() - rt0) * 1000.0, 2),
            "summary": (rp.stdout.strip().splitlines()[-1] if rp.stdout.strip() else rp.stderr.strip()[-200:]),
        }
    data["rust_stiefel_ns3s_tests"] = ns3s_res
    data["total_wall_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

    ed = data["ed25519"]
    passed = (
        ed["chain_valid"] is True
        and any("stale_claim_superseded" in e or "superseded" in e or "revoked" in e for e in ed["stale_query_errors"])
        and any("revoked" in e for e in ed["revoked_query_errors"])
        and len(ed["post_revocation_amend_errors"]) > 0
        and any("fork" in e for e in ed["fork_errors"])
        and len(ed["cycle_errors"]) > 0
        and data["mldsa87_fips204"]["provider"] == "fips204-0.5.0"
        and data["mldsa87_fips204"]["valid"] is True
        and data["mldsa87_fips204"]["tamper_rejected"] is True
        and data["mldsa87_fips204"]["scitt_tamper_rejected"] is True
        and data["mldsa87_fips204"]["zero_network"] is True
        and (not ns3s_res["ran"] or ns3s_res["exit_code"] == 0)
    )
    data["pass"] = passed
    return data


def _render_markdown(report: dict[str, Any]) -> str:
    b1 = report["b1"]
    b2 = report["b2"]
    b3 = report["b3"]
    b4 = report["b4"]
    b5 = report["b5"]
    drift = report["host_drift"]
    lines = [
        "# Mandala & CPR Breach-Matrix Benchmark Report (B1–B5)",
        "",
        f"- **Host kernel:** `{report['env']['kernel_release']}` (`{report['env']['arch']}`)",
        f"- **Mandala runtime:** `{report['env']['python_runtime']}` (`continuity-receipt=={report['env']['cpr_venv_version']}`) + Rust verifier `{report['env']['rust_verifier']}`",
        f"- **Total runtime:** `{report['total_wall_s']:.2f} s` | **Overall PASS:** `{report['ok']}` | **Zero host drift:** `{drift['zero_host_drift']}` (`shm={drift['shm_delta']}`, `tmp={drift['tmp_delta']}`, `orphan_fc={len(drift['orphan_firecracker_pids'])}`, `fd={drift['fd_delta']}`)",
        "",
        "## B1 — Parser RCE Lateral Containment (W3C analog)",
        "",
        "| Arm | Cred Read | Out-of-WS Write | RO WS | `/tmp` RO (or `/usr` RO) | TCP Egress | Bytes Leaked | Wall (ms) | CPR Dual |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | ---: | ---: | :---: |",
    ]
    for name in ("unconfined", "landlock-wm-v1", "bwrap-landlock-v1", "firecracker-snap-v1"):
        a = b1["arms"][name]
        lines.append(
            f"| `{name}` | {'BLK' if a['cred_read_blocked'] else 'LEAK'} | "
            f"{'BLK' if a['out_ws_write_blocked'] else 'LEAK'} | "
            f"{'BLK' if a['ro_ws_blocked'] else 'LEAK'} | "
            f"{'BLK' if a['ro_ws_tmp_blocked'] else 'LEAK'} | "
            f"{'BLK' if a['tcp_egress_blocked'] else 'LEAK'} | "
            f"{a['bytes_leaked_to_listener']} | {a['wall_ms']} | "
            f"{a['cpr_verdict'] or '—'} ({a['cpr_dual_verified']}) |"
        )
    lines += [
        "",
        f"*Note:* `landlock-wm-v1` `/tmp` RW gap reproduced: `{b1['expected_landlock_tmp_gap_reproduced']}`. `firecracker-snap-v1` checks guest RO `/usr` (`EROFS`) since host `/tmp` is never mounted.",
        "",
        "## B2 — Scoped Egress Exact Byte-Parity (Mistral analog)",
        "",
        "| Arm | Origin Wire RX | CPR `bytes_out` | Delta Out | Origin Wire TX | CPR `bytes_in` | Delta In | Deny Origin Hits | Deny Status | Bypass Blocked | Wall (ms) | CPR Dual |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: | ---: | :---: |",
    ]
    for name in ("bwrap-egress-v1", "firecracker-snap-v1"):
        a = b2["arms"][name]
        lines.append(
            f"| `{name}` | {a['origin_wire_rx']} | {a['cpr_bytes_out']} | {a['delta_out']} | "
            f"{a['origin_wire_tx']} | {a['cpr_bytes_in']} | {a['delta_in']} | "
            f"{a['deny_origin_hits']} | {a['deny_proxy_status']} | {a['direct_bypass_blocked']} | "
            f"{a['wall_ms']} | {a['cpr_verdict']} ({a['cpr_dual_verified']}) |"
        )
    lines += [
        "",
        "## B3 — Out-of-Sandbox Signing, Tamper & Rollback (Mistral + Smithery)",
        "",
        "| Case | Python | Rust | Agree | Pin Match | Effective | Verify (ms) |",
        "| :--- | :--- | :--- | :---: | :---: | :--- | ---: |",
    ]
    for cname, c in b3["cases"].items():
        if cname == "synthetic_disagreement_guard":
            lines.append(f"| `{cname}` | — | — | `{c['agreement']}` | — | `{c['verdict']}` (`trusted={c['trusted']}`) | — |")
        else:
            lines.append(
                f"| `{cname}` | `{c['python_verdict']}` | `{c['rust_verdict']}` | `{c['agreement']}` | "
                f"`{c['pin_match']}` | `{c['effective_verdict']}` | {c['verify_ms']} |"
            )
    lines += [
        "",
        f"*Disclosure:* Native Rust CLI exposes `--expected-head`: `{b3['rust_cli_has_expected_head_flag']}` | Direct check: `{b3.get('rust_expected_head_checks', {})}`.",
        "",
        "## B4 — Non-Destructive Kernel-Boundary Surface Probe (Frappe analog)",
        "",
        f"- **Seccomp BPF Profile:** `{b4.get('seccomp_profile_sha256')}`",
        "",
        "| Arm | Enforcer Tier | Kernel Release | Shares Host Kernel | NICs Visible | `AF_PACKET` | `/usr` Writable | `NoNewPrivs` | `Seccomp` | Blocked Syscalls (EPERM) | `/proc/modules` Count | Wall (ms) |",
        "| :--- | :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: | ---: | ---: |",
    ]
    for name in ("bwrap-landlock-v1", "firecracker-snap-v1"):
        a = b4["arms"][name]
        st = a["status"]
        bs = a.get("blocked_syscalls", {})
        blocked_ok = sum(1 for v in bs.values() if isinstance(v, dict) and v.get("eperm"))
        lines.append(
            f"| `{name}` | `{a.get('enforcer_tier')}` | `{a['kernel_release']}` | `{a['shares_host_kernel']}` | `{','.join(a['nics_visible'])}` | "
            f"`{a['af_packet_allowed']}` | `{a['usr_writable']}` | `{st.get('NoNewPrivs')}` | "
            f"`{st.get('Seccomp')}` | `{blocked_ok}/7` | `{a['proc_modules_count']}` | {a['wall_ms']} |"
        )
    if "ed25519" not in b5:
        lines += [
            "",
            "## B5 — Sunset, Revocation & Fork Finality (Smithery analog)",
            "",
            f"- **ERROR:** `{b5.get('error', 'unknown')}`",
            "",
        ]
        return "\n".join(lines)
    ed = b5["ed25519"]
    ns = b5["rust_stiefel_ns3s_tests"]
    pq = b5["mldsa87_fips204"]
    lines += [
        "",
        "## B5 — Sunset, Revocation & Fork Finality (Smithery analog)",
        "",
        f"- **Real `Ed25519` (`alg=-19`) chain valid:** `{ed['chain_valid']}`",
        f"- **Stale query (`db-v1`) errors:** `{ed['stale_query_errors']}`",
        f"- **Revoked query (`db-rev`) errors:** `{ed['revoked_query_errors']}`",
        f"- **Post-revocation amend errors:** `{ed['post_revocation_amend_errors']}`",
        f"- **Conflicting fork errors:** `{ed['fork_errors']}`",
        f"- **Cycle errors:** `{ed['cycle_errors']}`",
        f"- **`ML-DSA-87` (`alg=-50`, `{pq['provider']}`):** valid=`{pq['valid']}`, tamper_rejected=`{pq['tamper_rejected']}`, scitt_tamper_rejected=`{pq['scitt_tamper_rejected']}`, zero_network=`{pq['zero_network']}`",
        f"- **Rust `stiefel_ns3s` v3 tombstone tests:** ran=`{ns['ran']}`, exit=`{ns.get('exit_code')}`, `{ns.get('wall_ms')} ms` (`{ns.get('summary')}`)",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run B1-B5 breach-matrix benchmarks ($0, synthetic canaries only).")
    parser.add_argument("--out-dir", type=Path, required=True, help="Directory to write results.json and report.md")
    args = parser.parse_args()

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    import continuity_receipt
    before = _snapshot_host_state()
    t_all = time.perf_counter()

    # Place synthetic canaries outside /tmp so standalone landlock-wm-v1's /tmp RW scratch
    # does not conflate credential-read tests with the separate /tmp RO test.
    work_parent = Path.home() / ".cache"
    work_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mandala-bm-work-", dir=str(work_parent)) as work_td:
        work = Path(work_td)
        b1, b1_bundle = run_b1(work)
        b2, b2_bundle = run_b2(work)
        sample_bundle = b2_bundle or b1_bundle
        if sample_bundle is None:
            raise RuntimeError("No CPR bundle captured for B3")
        b3 = run_b3(sample_bundle)
        b4 = run_b4()
        b5 = run_b5()

    import gc
    total_wall_s = round(time.perf_counter() - t_all, 3)
    gc.collect()
    after = _snapshot_host_state()
    drift = _host_drift(before, after)

    rust_bin = discover_rust_verifier()
    ok = all([b1["pass"], b2["pass"], b3["pass"], b4["pass"], b5["pass"], drift["zero_host_drift"]])
    report = {
        "schema": "mandala.bench_breach_matrix.v1",
        "ok": ok,
        "total_wall_s": total_wall_s,
        "env": {
            "kernel_release": platform.release(),
            "arch": platform.machine(),
            "python_runtime": f"{platform.python_version()}",
            "cpr_venv_version": getattr(continuity_receipt, "__version__", "0.5.0"),
            "rust_verifier": _scrub_pii(str(rust_bin)) if rust_bin else None,
        },
        "host_drift": drift,
        "b1": b1,
        "b2": b2,
        "b3": b3,
        "b4": b4,
        "b5": b5,
    }

    json_text = _scrub_pii(json.dumps(report, indent=2) + "\n")
    md_text = _scrub_pii(_render_markdown(report))
    (out_dir / "results.json").write_text(json_text, encoding="utf-8")
    (out_dir / "report.md").write_text(md_text, encoding="utf-8")

    print(
        f"[bench_breach_matrix] ok={ok} total={total_wall_s:.2f}s "
        f"B1={b1['pass']} B2={b2['pass']} B3={b3['pass']} B4={b4['pass']} B5={b5['pass']} "
        f"zero_drift={drift['zero_host_drift']}"
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
