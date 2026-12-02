"""Tests for host-side vsock:5253 egress proxy, mandala-ctl billing CLI, and M10 Lakshmi soak gate."""
from __future__ import annotations

import hashlib
import http.server
import importlib.util
import json
import os
import shutil
import socket
import socketserver
import tempfile
import threading
import time
import unittest
from pathlib import Path

from gate_lite import ctl
from gate_lite.dual_verify import discover_rust_verifier, verify_bundle_dual
from gate_lite.orchestrator import (
    FirecrackerSnapRunner,
    Orchestrator,
    StubRunner,
    _egress_outcomes_from_log,
)

GATE_LITE_ROOT = Path(__file__).resolve().parents[1]
FC_RUNNER = GATE_LITE_ROOT / "runners" / "firecracker-snap-v1" / "mandala-sandbox-firecracker"
VSOCK_PROXY_SCRIPT = GATE_LITE_ROOT / "tools" / "mandala-vsock-egress-proxy.py"
SOAK_M10_SCRIPT = GATE_LITE_ROOT / "tools" / "soak_firecracker_m10.py"
DEFAULT_SNAP_DIR = Path(
    os.environ.get("MANDALA_FC_SNAPSHOT_DIR")
    or (Path.home() / ".local" / "share" / "mandala" / "fc-snapshots" / "minimal-v1")
)


def _sha256(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _LocalTestHTTPHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"VSOCK_5253_TEST_OK\n"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class TestVsockEgressProxyUnit(unittest.TestCase):
    def test_vsock_proxy_binds_port_5253_suffix_and_enforces_allow_deny(self):
        mod = _load_mod("_test_vsock_proxy", VSOCK_PROXY_SCRIPT)
        srv = socketserver.TCPServer(("127.0.0.1", 0), _LocalTestHTTPHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                uds_base = Path(td) / "vsock.sock"
                log_path = Path(td) / "egress.jsonl"
                allow_dest = f"127.0.0.1:{port}"
                with mod.VsockEgressProxy(
                    vsock_uds=uds_base,
                    allow=[allow_dest],
                    log_path=log_path,
                    port=5253,
                ) as proxy:
                    self.assertEqual(proxy.socket_path, Path(f"{uds_base}_5253"))
                    self.assertTrue(proxy.socket_path.exists())

                    def _send(raw: bytes) -> bytes:
                        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        s.settimeout(5.0)
                        s.connect(str(proxy.socket_path))
                        s.sendall(raw)
                        chunks = []
                        while True:
                            c = s.recv(4096)
                            if not c:
                                break
                            chunks.append(c)
                        s.close()
                        return b"".join(chunks)

                    ok_resp = _send(
                        f"GET http://127.0.0.1:{port}/ok HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode()
                    )
                    self.assertIn(b"VSOCK_5253_TEST_OK", ok_resp)

                    deny_resp = _send(
                        b"GET http://blocked.example:80/x HTTP/1.1\r\nHost: blocked.example:80\r\nConnection: close\r\n\r\n"
                    )
                    self.assertIn(b"403 Forbidden", deny_resp)

                outcomes = _egress_outcomes_from_log(
                    {"declared": [allow_dest]},
                    log_path,
                    enforcer="vsock-proxy-allowlist",
                )
                assert outcomes is not None
                by_dest = {e["destination"]: e for e in outcomes}
                self.assertTrue(by_dest[allow_dest]["allowed"])
                self.assertEqual(by_dest[allow_dest]["enforcer"], "vsock-proxy-allowlist")
                self.assertGreater(by_dest[allow_dest]["bytes"], 0)
                self.assertFalse(by_dest["blocked.example:80"]["allowed"])
                self.assertEqual(by_dest["blocked.example:80"]["enforcer"], "vsock-proxy-allowlist")
                self.assertEqual(by_dest["blocked.example:80"]["denied_reason"], "not-in-allowlist")
        finally:
            srv.shutdown()
            srv.server_close()


class TestMandalaCtlBillingCLI(unittest.TestCase):
    def _make_signed_bundles(self, out_dir: Path, count: int = 2) -> None:
        with tempfile.TemporaryDirectory() as td:
            orch = Orchestrator(Path(td) / "state", gate_id="billing-cli-test", runner=StubRunner())
            orch.add_tenant("t-alpha", ["did:key:zB1"])
            for i in range(count):
                p = orch.pass_("t-alpha", "did:key:zB1", spend_cap={"minor": 500, "currency": "USD"})
                orch.exec_("t-alpha", p["slot_id"], json.dumps({"program": "/bin/echo", "args": [str(i)]}), token=p["token"])
                orch.settle("t-alpha", p["slot_id"], "x402", f"ref-{i}", 25, "USD", gated_on_delivery=True)
                term = orch.terminate("t-alpha", p["slot_id"])
                bundle = orch.receipt(term["task_id"])
                (out_dir / f"b{i}.json").write_text(json.dumps(bundle), encoding="utf-8")

    def test_billing_cli_reconciles_dir_and_rejects_tamper(self):
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td) / "receipts"
            rdir.mkdir()
            self._make_signed_bundles(rdir, count=2)
            out_json = Path(td) / "statement.json"

            rc = ctl.main(["billing", "--receipts-dir", str(rdir), "--out-json", str(out_json)])
            self.assertEqual(rc, 0)
            stmt = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertTrue(stmt["verified"])
            self.assertEqual(stmt["bundle_count"], 2)
            self.assertEqual(stmt["grand_totals"], {"USD": 50})
            self.assertEqual(stmt["rail_totals"], {"x402": {"USD": 50}})
            if discover_rust_verifier() is not None:
                self.assertEqual(stmt["dual_verified_count"], 2)

            # Tamper one receipt settlement amount -> must fail closed (rc=1)
            b0_path = rdir / "b0.json"
            b0 = json.loads(b0_path.read_text(encoding="utf-8"))
            for rec in b0["receipts"]:
                if rec.get("type") == "settlement":
                    rec["body"]["amount"]["minor"] = 9999
            b0_path.write_text(json.dumps(b0), encoding="utf-8")
            rc_tamper = ctl.main(["billing", "--receipts-dir", str(rdir)])
            self.assertEqual(rc_tamper, 1)

    def test_billing_cli_empty_dir_fails_closed_unless_allow_empty(self):
        with tempfile.TemporaryDirectory() as td:
            rdir = Path(td) / "empty"
            rdir.mkdir()
            self.assertEqual(ctl.main(["billing", "--receipts-dir", str(rdir)]), 1)
            self.assertEqual(ctl.main(["billing", "--receipts-dir", str(rdir), "--allow-empty"]), 0)


class TestSoakLakshmiGate(unittest.TestCase):
    def test_soak_skips_outside_optimal_and_writes_checkpoint(self):
        mod = _load_mod("_test_soak_m10", SOAK_M10_SCRIPT)
        with tempfile.TemporaryDirectory() as td:
            lak_dir = Path(td) / "lakshmi"
            lak_dir.mkdir()
            (lak_dir / "latest.json").write_text(
                json.dumps({
                    "written_at": time.time(),
                    "snapshot": {
                        "harmony_score": 0.65,
                        "dims": {"responsiveness": 0.9, "stability": 0.8, "energy": 0.5},
                    },
                }),
                encoding="utf-8",
            )
            ckpt = Path(td) / "ckpt.json"
            rc = mod.main([
                "--iterations", "2",
                "--lakshmi-gate",
                "--lakshmi-dir", str(lak_dir),
                "--checkpoint-file", str(ckpt),
            ])
            self.assertEqual(rc, 0)
            data = json.loads(ckpt.read_text(encoding="utf-8"))
            self.assertEqual(data["runs_executed"], 0)
            self.assertEqual(data["runs_skipped"], 1)
            self.assertEqual(data["recent_ticks"][0]["status"], "skipped")


def _kvm_ready() -> bool:
    return (
        shutil.which("firecracker") is not None
        and os.access("/dev/kvm", os.R_OK | os.W_OK)
        and all((DEFAULT_SNAP_DIR / n).is_file() for n in ("kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap", "toolchain.ext4"))
    )


@unittest.skipUnless(_kvm_ready(), "Live bare-metal Firecracker KVM snapshot + toolchain.ext4 required")
class TestLiveFirecrackerVsockEgress(unittest.TestCase):
    def _build_runner(self) -> FirecrackerSnapRunner:
        fc_bin = str(Path(shutil.which("firecracker") or "").resolve())
        digests = {n: _sha256(DEFAULT_SNAP_DIR / n) for n in ("kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap")}
        runner = FirecrackerSnapRunner(
            str(FC_RUNNER),
            snapshot_dir=DEFAULT_SNAP_DIR,
            expected_image_digests=digests,
            expected_firecracker_sha256=_sha256(Path(fc_bin)),
        )
        self.assertEqual(runner.profile_status, "locally_qualified")
        return runner

    def test_live_kvm_vsock_5253_egress_allow_deny_dual_verified_cpr(self):
        srv = socketserver.TCPServer(("127.0.0.1", 0), _LocalTestHTTPHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            runner = self._build_runner()
            allow_dest = f"127.0.0.1:{port}"
            guest_code = (
                "import socket\n"
                "def req(url, host):\n"
                " s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)\n"
                " s.settimeout(5)\n"
                " s.connect((2, 5253))\n"
                " s.sendall(f'GET {url} HTTP/1.1\\r\\nHost: {host}\\r\\nConnection: close\\r\\n\\r\\n'.encode())\n"
                " out = b''\n"
                " while True:\n"
                "  c = s.recv(4096)\n"
                "  if not c: break\n"
                "  out += c\n"
                " s.close()\n"
                " return out.decode('latin-1', 'replace')\n"
                f"assert 'VSOCK_5253_TEST_OK' in req('http://127.0.0.1:{port}/ok', '127.0.0.1:{port}')\n"
                "assert '403 Forbidden' in req('http://denied.example:80/x', 'denied.example:80')\n"
            )
            with tempfile.TemporaryDirectory() as td:
                orch = Orchestrator(Path(td) / "state", gate_id="kvm-vsock-egress", runner=runner)
                orch.add_tenant("t1", ["did:key:zK1"])
                p = orch.pass_("t1", "did:key:zK1", policy={"mode": "default", "egress": [allow_dest]})
                res = orch.exec_(
                    "t1",
                    p["slot_id"],
                    json.dumps({
                        "program": "/usr/bin/python3",
                        "args": ["-c", guest_code],
                        "net": True,
                        "egress": [allow_dest],
                    }),
                    token=p["token"],
                )
                self.assertEqual(res["exit"], 0)
                term = orch.terminate("t1", p["slot_id"])
                bundle = orch.receipt(term["task_id"])
                dual = verify_bundle_dual(bundle, require_rust=(discover_rust_verifier() is not None))
                self.assertTrue(dual["trusted"], dual)
                exec_rec = [r for r in bundle["receipts"] if r["type"] == "task.execution"][0]
                eg = {e["destination"]: e for e in exec_rec["body"]["egress"]}
                self.assertTrue(eg[allow_dest]["allowed"])
                self.assertEqual(eg[allow_dest]["enforcer"], "vsock-proxy-allowlist")
                self.assertGreater(eg[allow_dest]["bytes"], 0)
                self.assertFalse(eg["denied.example:80"]["allowed"])
                self.assertEqual(eg["denied.example:80"]["enforcer"], "vsock-proxy-allowlist")
                self.assertEqual(eg["denied.example:80"]["denied_reason"], "not-in-allowlist")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_live_kvm_net_without_allowlist_denies_vsock_and_records_cpr_denial(self):
        runner = self._build_runner()
        guest_probe = (
            "import socket, sys\n"
            "s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)\n"
            "s.settimeout(2)\n"
            "try:\n"
            " s.connect((2, 5253))\n"
            " sys.exit(99)\n"
            "except OSError:\n"
            " print('VSOCK_5253_REFUSED')\n"
        )
        with tempfile.TemporaryDirectory() as td:
            orch = Orchestrator(Path(td) / "state", gate_id="kvm-empty-egress", runner=runner)
            orch.add_tenant("t1", ["did:key:zK1"])
            p = orch.pass_("t1", "did:key:zK1", policy={"mode": "default"})
            res = orch.exec_(
                "t1",
                p["slot_id"],
                json.dumps({"program": "/usr/bin/python3", "args": ["-c", guest_probe], "net": True, "egress": []}),
                token=p["token"],
            )
            self.assertEqual(res["exit"], 0)
            term = orch.terminate("t1", p["slot_id"])
            bundle = orch.receipt(term["task_id"])
            dual = verify_bundle_dual(bundle, require_rust=(discover_rust_verifier() is not None))
            self.assertTrue(dual["trusted"], dual)
            exec_rec = [r for r in bundle["receipts"] if r["type"] == "task.execution"][0]
            self.assertFalse(exec_rec["body"]["egress"][0]["allowed"])
            self.assertTrue(exec_rec["body"]["egress"][0]["enforced"])
            self.assertIn("without declared destinations", exec_rec["body"]["egress"][0]["denied_reason"])


if __name__ == "__main__":
    unittest.main()
