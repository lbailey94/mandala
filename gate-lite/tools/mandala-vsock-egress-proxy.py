#!/usr/bin/env python3
"""mandala-vsock-egress-proxy — Host-side AF_VSOCK (port 5253) egress proxy for zero-NIC Firecracker KVM guests.

Firecracker's virtio-vsock device bridges guest-initiated `AF_VSOCK(CID=2, port=5253)`
connections directly onto the host Unix stream socket `<vsock_uds>_5253` with no
host-side handshake header. Because the microVM has zero network interfaces (no TAP,
no eth0, no guest DNS), this host-side proxy is the ONLY egress channel out of the
microVM. Every destination is checked against an explicit allowlist using
`mandala-egress-proxy.py`'s DNS-pinned `Allowlist` and HTTP/CONNECT `Handler`, and
every allow/deny decision (with exact bytes_out/bytes_in) is logged as JSONL for
signed CPR 0.5 `task.execution` receipts (`enforcer="vsock-proxy-allowlist"`).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

VSOCK_EGRESS_PORT = 5253


def _load_egress_proxy_module():
    proxy_py = Path(__file__).resolve().parent / "mandala-egress-proxy.py"
    spec = importlib.util.spec_from_file_location("_mandala_egress_proxy_core", str(proxy_py))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {proxy_py}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class VsockEgressProxy:
    """In-process host-side AF_VSOCK egress proxy bound to `<vsock_uds>_<port>`."""

    def __init__(
        self,
        *,
        vsock_uds: str | Path,
        allow: list[str],
        log_path: str | Path,
        port: int = VSOCK_EGRESS_PORT,
        timeout: float = 10.0,
    ) -> None:
        if not 1 <= int(port) <= 65535:
            raise ValueError(f"invalid vsock egress port: {port}")
        if not 1 <= float(timeout) <= 60:
            raise ValueError(f"timeout must be in [1, 60], got {timeout}")
        core = _load_egress_proxy_module()
        self._core = core
        self.vsock_uds = Path(vsock_uds)
        self.port = int(port)
        self.socket_path = Path(f"{self.vsock_uds}_{self.port}")
        self.log_path = Path(log_path)
        self.allowlist = core.Allowlist(allow)
        self.timeout = float(timeout)
        self._log_lock = threading.Lock()
        self._log_file = None
        self._server = None
        self._thread: threading.Thread | None = None

    def _log(self, entry: dict) -> None:
        record = {"ts": time.time(), **entry}
        with self._log_lock:
            if self._log_file is not None and not self._log_file.closed:
                self._log_file.write(json.dumps(record, sort_keys=True) + "\n")
                self._log_file.flush()

    def start(self) -> Path:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_file = open(self.log_path, "a", buffering=1, encoding="utf-8")
        if self.socket_path.exists():
            self.socket_path.unlink()
        server = self._core.ThreadingUnixServer(str(self.socket_path), self._core.Handler)
        os.chmod(self.socket_path, 0o600)
        server.cfg = SimpleNamespace(
            allow=self.allowlist,
            log=self._log,
            timeout=self.timeout,
        )
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name=f"mandala-vsock-egress-{self.port}",
            daemon=True,
        )
        self._thread.start()
        return self.socket_path

    def stop(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            if self._thread is not None:
                self._thread.join(timeout=5.0)
                self._thread = None
            try:
                server.server_close()
            except Exception:
                pass
        with self._log_lock:
            if self._log_file is not None and not self._log_file.closed:
                try:
                    self._log_file.flush()
                    self._log_file.close()
                except OSError:
                    pass
                self._log_file = None
        try:
            self.socket_path.unlink(missing_ok=True)
        except OSError:
            pass

    def __enter__(self) -> "VsockEgressProxy":
        self.start()
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.stop()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Host-side AF_VSOCK (port 5253) allowlist egress proxy for Firecracker")
    ap.add_argument("--vsock-uds", required=True, help="Firecracker vsock UDS base path (e.g. /dev/shm/.../vsock.sock)")
    ap.add_argument("--port", type=int, default=VSOCK_EGRESS_PORT, help="Guest->host vsock port (default 5253)")
    ap.add_argument("--log", required=True, help="JSONL egress decision log path")
    ap.add_argument("--allow", action="append", default=[], help="Allowed host or host:port (repeatable)")
    ap.add_argument("--timeout", type=float, default=10.0)
    args = ap.parse_args(argv)

    proxy = VsockEgressProxy(
        vsock_uds=args.vsock_uds,
        port=args.port,
        allow=args.allow,
        log_path=args.log,
        timeout=args.timeout,
    )
    stop_evt = threading.Event()

    def _on_sig(_signum, _frame):
        stop_evt.set()

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)
    sock_path = proxy.start()
    print(
        f"mandala-vsock-egress-proxy listening on {sock_path} (vsock port {args.port}, "
        f"{len(proxy.allowlist.hosts) + len(proxy.allowlist.host_ports)} allowlist entries)",
        file=sys.stderr,
        flush=True,
    )
    try:
        while not stop_evt.is_set():
            stop_evt.wait(0.2)
    finally:
        proxy.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
