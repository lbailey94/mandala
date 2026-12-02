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
import ssl
import subprocess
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
            orch.add_tenant("tenant-alpha", ["did:key:zB1"])
            orch.add_tenant("tenant-beta", ["did:key:zB2"])
            for i in range(count):
                tenant = "tenant-alpha" if i % 2 == 0 else "tenant-beta"
                agent = "did:key:zB1" if tenant == "tenant-alpha" else "did:key:zB2"
                rail = "x402" if tenant == "tenant-alpha" else "invoice"
                minor = 25 if tenant == "tenant-alpha" else 50
                p = orch.pass_(tenant, agent, spend_cap={"minor": 500, "currency": "USD"})
                orch.exec_(tenant, p["slot_id"], json.dumps({"program": "/bin/echo", "args": [str(i)]}), token=p["token"])
                orch.settle(tenant, p["slot_id"], rail, f"ref-{i}", minor, "USD", gated_on_delivery=True)
                term = orch.terminate(tenant, p["slot_id"])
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
            self.assertEqual(stmt["grand_totals"], {"USD": 75})
            self.assertEqual(stmt["rail_totals"], {"x402": {"USD": 25}, "invoice": {"USD": 50}})
            self.assertEqual(stmt["tenant_totals"], {"tenant-alpha": {"USD": 25}, "tenant-beta": {"USD": 50}})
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

    def test_live_kvm_snapshot_clone_entropy_reseed_distinct_across_concurrent_clones(self):
        """X-Synthesis #066: concurrent clones from the same mem.snap receive distinct CRNG streams."""
        from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

        fc_api = _load_mod("_mandala_fc_api_exec_rng_test", GATE_LITE_ROOT / "runners" / "firecracker-snap-v1" / "mandala-fc-api-exec.py")
        fc_bin = str(Path(shutil.which("firecracker") or "").resolve())
        probe = (
            "import json, os\n"
            "with open('/dev/urandom', 'rb') as f:\n"
            " u = f.read(32).hex()\n"
            "g = os.urandom(32).hex()\n"
            "print(json.dumps({'urandom': u, 'getrandom': g}))\n"
        )

        def _run_clone(ctrl: str = "vsock") -> tuple[int, dict, dict]:
            stats: dict = {}
            rc, out = fc_api.exec_in_snapshot(
                fc_bin=fc_bin,
                vmstate=DEFAULT_SNAP_DIR / "vmstate.snap",
                mem_snap=DEFAULT_SNAP_DIR / "mem.snap",
                program="/usr/bin/python3",
                args=["-c", probe],
                timeout_s=15.0,
                control_transport=ctrl,
                stats_out=stats,
            )
            return rc, json.loads(out.decode("utf-8").strip()), stats

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: _run_clone("vsock"), range(6)))

        urandom_draws = []
        getrandom_draws = []
        for rc, data, stats in results:
            self.assertEqual(rc, 0)
            self.assertTrue(stats.get("rng_reseeded"))
            self.assertEqual(len(data["urandom"]), 64)
            self.assertEqual(len(data["getrandom"]), 64)
            self.assertNotEqual(data["urandom"], "00" * 32)
            self.assertNotEqual(data["getrandom"], "00" * 32)
            urandom_draws.append(data["urandom"])
            getrandom_draws.append(data["getrandom"])

        self.assertEqual(len(set(urandom_draws)), 6, "concurrent clones shared /dev/urandom stream!")
        self.assertEqual(len(set(getrandom_draws)), 6, "concurrent clones shared getrandom() stream!")
        self.assertEqual(len(set(urandom_draws + getrandom_draws)), 12)

        # Also verify ttyS0 fallback reseeds cleanly across sequential clones
        rc1, d1, s1 = _run_clone("ttyS0")
        rc2, d2, s2 = _run_clone("ttyS0")
        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        self.assertTrue(s1.get("rng_reseeded") and s2.get("rng_reseeded"))
        self.assertNotEqual(d1["urandom"], d2["urandom"])
        self.assertNotEqual(d1["getrandom"], d2["getrandom"])

    def test_live_kvm_http_proxy_loopback_shim_for_unmodified_tools_and_cpr(self):
        """Zero-NIC 127.0.0.1:8080 -> AF_VSOCK:5253 shim lets unmodified urllib/wget/CONNECT use host allowlist."""
        srv = socketserver.TCPServer(("127.0.0.1", 0), _LocalTestHTTPHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            runner = self._build_runner()
            allow_dest = f"127.0.0.1:{port}"
            with tempfile.TemporaryDirectory() as td:
                orch = Orchestrator(Path(td) / "state", gate_id="kvm-http-proxy-shim", runner=runner)
                orch.add_tenant("tenant-proxy", ["did:key:zP1"])

                # 1. Default no-egress slot: HTTP_PROXY unset and 127.0.0.1:8080 closed
                p_no_net = orch.pass_("tenant-proxy", "did:key:zP1", policy={"mode": "default"})
                no_net_code = (
                    "import os, socket\n"
                    "assert 'HTTP_PROXY' not in os.environ and 'HTTPS_PROXY' not in os.environ\n"
                    "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
                    "s.settimeout(1)\n"
                    "try:\n"
                    " s.connect(('127.0.0.1', 8080))\n"
                    " raise SystemExit(99)\n"
                    "except OSError:\n"
                    " print('NO_PROXY_WHEN_DISABLED')\n"
                )
                r0 = orch.exec_(
                    "tenant-proxy",
                    p_no_net["slot_id"],
                    json.dumps({"program": "/usr/bin/python3", "args": ["-c", no_net_code]}),
                    token=p_no_net["token"],
                )
                self.assertEqual(r0["exit"], 0, r0)
                orch.terminate("tenant-proxy", p_no_net["slot_id"])

                # 2. Egress-granted slot: unmodified urllib, busybox wget, and HTTP CONNECT tunnel
                p_net = orch.pass_(
                    "tenant-proxy",
                    "did:key:zP1",
                    policy={"mode": "default", "egress": [allow_dest]},
                )
                guest_code = (
                    "import os, socket, subprocess, urllib.error, urllib.request\n"
                    "assert os.environ.get('HTTP_PROXY') == 'http://127.0.0.1:8080', dict(os.environ)\n"
                    "assert os.environ.get('HTTPS_PROXY') == 'http://127.0.0.1:8080'\n"
                    "assert [n for n in os.listdir('/sys/class/net') if n != 'lo'] == []\n"
                    # Unmodified urllib.request allow
                    f"body = urllib.request.urlopen('http://127.0.0.1:{port}/ok', timeout=5).read().decode()\n"
                    "assert 'VSOCK_5253_TEST_OK' in body, body\n"
                    # Unmodified urllib.request deny (403 from host allowlist)
                    "try:\n"
                    " urllib.request.urlopen('http://denied.example/x', timeout=5)\n"
                    " raise AssertionError('expected 403')\n"
                    "except urllib.error.HTTPError as e:\n"
                    " assert e.code == 403, e.code\n"
                    # Unmodified busybox wget allow + deny
                    f"w_ok = subprocess.run(['/bin/wget', '-qO-', 'http://127.0.0.1:{port}/ok'], capture_output=True, text=True, timeout=5)\n"
                    "assert w_ok.returncode == 0 and 'VSOCK_5253_TEST_OK' in w_ok.stdout, (w_ok.returncode, w_ok.stdout, w_ok.stderr)\n"
                    "w_no = subprocess.run(['/bin/wget', '-qO-', 'http://denied.example/y'], capture_output=True, text=True, timeout=5)\n"
                    "assert w_no.returncode != 0\n"
                    # CONNECT tunnel through 127.0.0.1:8080 -> AF_VSOCK:5253 -> host allowlist
                    "s = socket.create_connection(('127.0.0.1', 8080), timeout=5)\n"
                    f"s.sendall(b'CONNECT 127.0.0.1:{port} HTTP/1.1\\r\\nHost: 127.0.0.1:{port}\\r\\n\\r\\n')\n"
                    "hdr = b''\n"
                    "while b'\\r\\n\\r\\n' not in hdr:\n"
                    " c = s.recv(1024)\n"
                    " if not c: break\n"
                    " hdr += c\n"
                    "assert b'200' in hdr, hdr\n"
                    f"s.sendall(b'GET /ok HTTP/1.1\\r\\nHost: 127.0.0.1:{port}\\r\\nConnection: close\\r\\n\\r\\n')\n"
                    "tun = b''\n"
                    "while True:\n"
                    " c = s.recv(4096)\n"
                    " if not c: break\n"
                    " tun += c\n"
                    "s.close()\n"
                    "assert b'VSOCK_5253_TEST_OK' in tun, tun\n"
                    "print('HTTP_PROXY_LOOPBACK_SHIM_OK')\n"
                )
                r1 = orch.exec_(
                    "tenant-proxy",
                    p_net["slot_id"],
                    json.dumps({
                        "program": "/usr/bin/python3",
                        "args": ["-c", guest_code],
                        "net": True,
                        "egress": [allow_dest],
                    }),
                    token=p_net["token"],
                )
                self.assertEqual(r1["exit"], 0, r1)

                term = orch.terminate("tenant-proxy", p_net["slot_id"])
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

    def test_live_kvm_unmodified_https_curl_git_urllib_over_connect_and_cpr(self):
        """Zero-NIC KVM unmodified curl, git ls-remote/clone, and urllib work over HTTPS CONNECT + vsock:5253."""
        if not shutil.which("openssl") or not shutil.which("git"):
            self.skipTest("openssl and git required on host for ephemeral HTTPS git fixture")

        with tempfile.TemporaryDirectory(prefix="mandala-https-fixture-") as fx_dir:
            fx = Path(fx_dir)
            cert_pem = fx / "cert.pem"
            key_pem = fx / "key.pem"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(key_pem),
                    "-out",
                    str(cert_pem),
                    "-days",
                    "1",
                    "-subj",
                    "/CN=127.0.0.1",
                    "-addext",
                    "basicConstraints=critical,CA:TRUE",
                    "-addext",
                    "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign",
                    "-addext",
                    "subjectAltName=IP:127.0.0.1,DNS:localhost",
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            # Build a real bare git repo served over dumb HTTPS (git update-server-info)
            serve_root = fx / "www"
            serve_root.mkdir()
            (serve_root / "ok").write_text("VSOCK_HTTPS_OK\n", encoding="utf-8")
            work_repo = fx / "work"
            bare_repo = serve_root / "repo.git"
            env_git = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Mandala",
                "GIT_AUTHOR_EMAIL": "mandala@example.invalid",
                "GIT_COMMITTER_NAME": "Mandala",
                "GIT_COMMITTER_EMAIL": "mandala@example.invalid",
            }
            subprocess.run(["git", "init", "-q", "-b", "main", str(work_repo)], check=True, env=env_git)
            (work_repo / "hello.txt").write_text("MANDALA_HTTPS_GIT_OK\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work_repo), "add", "hello.txt"], check=True, env=env_git)
            subprocess.run(["git", "-C", str(work_repo), "commit", "-q", "-m", "init"], check=True, env=env_git)
            head_sha = subprocess.check_output(
                ["git", "-C", str(work_repo), "rev-parse", "HEAD"], text=True
            ).strip()
            subprocess.run(["git", "clone", "-q", "--bare", str(work_repo), str(bare_repo)], check=True, env=env_git)
            subprocess.run(["git", "-C", str(bare_repo), "update-server-info"], check=True, env=env_git)

            class _QuietDirHandler(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, directory=str(serve_root), **kwargs)

                def log_message(self, format, *args):  # noqa: A002
                    return

            class _TLSServer(socketserver.ThreadingTCPServer):
                allow_reuse_address = True

            srv = _TLSServer(("127.0.0.1", 0), _QuietDirHandler)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=str(cert_pem), keyfile=str(key_pem))
            srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()

            try:
                runner = self._build_runner()
                allow_dest = f"127.0.0.1:{port}"
                orch = Orchestrator(fx / "state", gate_id="kvm-https-dogfood", runner=runner)
                orch.add_tenant("tenant-https", ["did:key:zHttps1"])
                p_net = orch.pass_(
                    "tenant-https",
                    "did:key:zHttps1",
                    policy={"mode": "default", "egress": [allow_dest]},
                )
                ws = orch.workspaces_dir / p_net["slot_id"]
                shutil.copy2(cert_pem, ws / "test_ca.pem")

                guest_code = (
                    "import os, pathlib, ssl, subprocess, urllib.error, urllib.request\n"
                    "assert [n for n in os.listdir('/sys/class/net') if n != 'lo'] == []\n"
                    "ca = '/usr/share/ca-certificates/ca-certificates.crt'\n"
                    "assert os.environ.get('SSL_CERT_FILE') == ca, os.environ.get('SSL_CERT_FILE')\n"
                    "assert os.environ.get('CURL_CA_BUNDLE') == ca, os.environ.get('CURL_CA_BUNDLE')\n"
                    "assert os.environ.get('GIT_SSL_CAINFO') == ca, os.environ.get('GIT_SSL_CAINFO')\n"
                    "assert os.environ.get('GIT_EXEC_PATH') == '/usr/lib/git-core'\n"
                    "assert pathlib.Path(ca).stat().st_size > 10000\n"
                    "assert pathlib.Path('/etc/ssl/certs/ca-certificates.crt').stat().st_size > 10000\n"
                    f"c_ok = subprocess.run(['/usr/bin/curl', '-fsS', '--cacert', '/workspace/test_ca.pem', 'https://127.0.0.1:{port}/ok'], capture_output=True, text=True, timeout=10)\n"
                    "assert c_ok.returncode == 0 and 'VSOCK_HTTPS_OK' in c_ok.stdout, (c_ok.returncode, c_ok.stdout, c_ok.stderr)\n"
                    "c_no = subprocess.run(['/usr/bin/curl', '-fsS', 'https://denied-https.example/x'], capture_output=True, text=True, timeout=10)\n"
                    "assert c_no.returncode != 0, (c_no.returncode, c_no.stdout, c_no.stderr)\n"
                    f"g_ls = subprocess.run(['/usr/bin/git', 'ls-remote', 'https://127.0.0.1:{port}/repo.git'], env={{**os.environ, 'GIT_SSL_CAINFO': '/workspace/test_ca.pem'}}, capture_output=True, text=True, timeout=15)\n"
                    f"assert g_ls.returncode == 0 and '{head_sha}' in g_ls.stdout, (g_ls.returncode, g_ls.stdout, g_ls.stderr)\n"
                    f"g_cl = subprocess.run(['/usr/bin/git', 'clone', '-q', 'https://127.0.0.1:{port}/repo.git', '/tmp/cloned'], env={{**os.environ, 'GIT_SSL_CAINFO': '/workspace/test_ca.pem'}}, capture_output=True, text=True, timeout=15)\n"
                    "assert g_cl.returncode == 0, (g_cl.returncode, g_cl.stdout, g_cl.stderr)\n"
                    "assert pathlib.Path('/tmp/cloned/hello.txt').read_text().strip() == 'MANDALA_HTTPS_GIT_OK'\n"
                    "tctx = ssl.create_default_context(cafile='/workspace/test_ca.pem')\n"
                    f"body = urllib.request.urlopen('https://127.0.0.1:{port}/ok', context=tctx, timeout=10).read().decode()\n"
                    "assert 'VSOCK_HTTPS_OK' in body, body\n"
                    "print('KVM_UNMODIFIED_HTTPS_DOGFOOD_OK')\n"
                )
                r1 = orch.exec_(
                    "tenant-https",
                    p_net["slot_id"],
                    json.dumps({
                        "program": "/usr/bin/python3",
                        "args": ["-c", guest_code],
                        "net": True,
                        "egress": [allow_dest],
                    }),
                    token=p_net["token"],
                )
                self.assertEqual(r1["exit"], 0, r1)

                term = orch.terminate("tenant-https", p_net["slot_id"])
                bundle = orch.receipt(term["task_id"])
                dual = verify_bundle_dual(bundle, require_rust=(discover_rust_verifier() is not None))
                self.assertTrue(dual["trusted"], dual)
                exec_rec = [r for r in bundle["receipts"] if r["type"] == "task.execution"][0]
                eg = {e["destination"]: e for e in exec_rec["body"]["egress"]}
                self.assertTrue(eg[allow_dest]["allowed"])
                self.assertEqual(eg[allow_dest]["enforcer"], "vsock-proxy-allowlist")
                self.assertGreater(eg[allow_dest]["bytes"], 0)
                self.assertFalse(eg["denied-https.example:443"]["allowed"])
                self.assertEqual(eg["denied-https.example:443"]["enforcer"], "vsock-proxy-allowlist")
                self.assertEqual(eg["denied-https.example:443"]["denied_reason"], "not-in-allowlist")
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
