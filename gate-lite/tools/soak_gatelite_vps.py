#!/usr/bin/env python3
"""VPS 24/7 gate-lite (`bwrap-landlock-v1` + `bwrap-egress-v1`) Churn Soak & M9 Billing Mirror.

Designed for cloud VPS hosts without `/dev/kvm` (e.g., AMD EPYC-Genoa KVM guests without
nested `svm`). Continuously exercises both reviewed container/Landlock profiles:
  - `bwrap-landlock-v1` (namespace isolation + Landlock ABI 8 filesystem confinement)
  - `bwrap-egress-v1` (network-unshared sandbox + allowlist Unix egress proxy with live allow+deny)
and reconciles every signed CPR 0.5.3 receipt bundle using dual Python + independent Rust
verification (`gate_lite/billing.py`), checking zero host drift across `/tmp/mandala-egress.*`,
orphan `bwrap`/`mandala-egress-proxy` PIDs, and open FDs.
"""
from __future__ import annotations

import argparse
import gc
import http.server
import json
import os
import shutil
import socketserver
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gate_lite.billing import reconstruct_billing_from_bundles
from gate_lite.dual_verify import discover_rust_verifier
from gate_lite.orchestrator import Orchestrator, SandboxRunner

BWRAP_LANDLOCK_RUNNER = ROOT / "runners" / "bwrap-landlock-v1" / "mandala-sandbox-bwrap-landlock"
BWRAP_EGRESS_RUNNER = ROOT / "tools" / "mandala-sandbox-egress"


class _LocalProbeHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"MANDALA_VPS_EGRESS_OK\n"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def _open_fd_count() -> int:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return 0


def _proc_rss_kb() -> int:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except OSError:
        pass
    return 0


def _matching_pids(pattern: str) -> list[int]:
    res = subprocess.run(
        ["pgrep", "-u", str(os.getuid()), "-f", pattern],
        capture_output=True,
        text=True,
        check=False,
    )
    me = os.getpid()
    return [int(x) for x in res.stdout.split() if x.isdigit() and int(x) != me]


def _host_snapshot() -> dict:
    tmp_egress = sorted(p.name for p in Path("/tmp").glob("mandala-egress.*")) if Path("/tmp").is_dir() else []
    tmp_logs = sorted(p.name for p in Path("/tmp").glob("mandala-egress-log-*")) if Path("/tmp").is_dir() else []
    return {
        "ts": round(time.time(), 2),
        "tmp_egress_dirs": len(tmp_egress),
        "tmp_egress_log_dirs": len(tmp_logs),
        "bwrap_pids": _matching_pids("bwrap --ro-bind"),
        "proxy_pids": _matching_pids("mandala-egress-proxy.py"),
        "open_fds": _open_fd_count(),
        "rss_kb": _proc_rss_kb(),
    }


def _save_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _merge_nested_totals(acc: dict, delta: dict) -> dict:
    out: dict[str, dict[str, int]] = {}
    for k, ccys in (acc or {}).items():
        if isinstance(ccys, dict):
            out[str(k)] = {str(c): int(v) for c, v in ccys.items()}
    for k, ccys in (delta or {}).items():
        if not isinstance(ccys, dict):
            continue
        bucket = out.setdefault(str(k), {})
        for c, v in ccys.items():
            bucket[str(c)] = int(bucket.get(str(c), 0)) + int(v)
    return out


def _load_or_init_ckpt(path: Path, *, max_hours: float) -> dict:
    now = round(time.time(), 2)
    if path.is_file():
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(d, dict) and d.get("schema") == "mandala.soak_gatelite_vps_rolling.v1":
                d.setdefault("tenant_totals", {})
                d.setdefault("rail_totals", {})
                return d
        except (OSError, ValueError):
            pass
    return {
        "schema": "mandala.soak_gatelite_vps_rolling.v1",
        "host": os.uname().nodename,
        "kernel": os.uname().release,
        "kvm_available": os.access("/dev/kvm", os.R_OK | os.W_OK),
        "started_at": now,
        "updated_at": now,
        "target_hours": max_hours,
        "completed_window": False,
        "runs_executed": 0,
        "total_completed_cycles": 0,
        "total_failed_cycles": 0,
        "total_dual_verified_bundles": 0,
        "total_usd_minor": 0,
        "tenant_totals": {},
        "rail_totals": {},
        "all_zero_host_drift": True,
        "all_billing_reconciled": True,
        "recent_ticks": [],
    }


def run_vps_soak(
    *,
    iterations: int,
    save_receipts_dir: Path | None = None,
    max_saved_receipts: int = 300,
    require_rust: bool = True,
) -> dict:
    rust_bin = discover_rust_verifier()
    if require_rust and rust_bin is None:
        raise RuntimeError("independent Rust continuity-receipt-verify binary not found")

    egress_runner = SandboxRunner(str(BWRAP_EGRESS_RUNNER))
    if egress_runner.profile_status != "locally_qualified":
        raise RuntimeError(f"bwrap-egress-v1 unqualified: {egress_runner.profile_status}")

    landlock_runner = SandboxRunner(str(BWRAP_LANDLOCK_RUNNER))
    if landlock_runner.profile_status != "locally_qualified":
        raise RuntimeError(f"bwrap-landlock-v1 unqualified: {landlock_runner.profile_status}")

    httpd = socketserver.TCPServer(("127.0.0.1", 0), _LocalProbeHandler)
    probe_port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    gc.collect()
    before = _host_snapshot()
    t0_all = time.perf_counter()

    latencies: list[float] = []
    by_kind: dict[str, list[float]] = {}
    bundles: list[dict] = []
    failures: list[dict] = []
    expected_minor = 0

    try:
        with tempfile.TemporaryDirectory(prefix="mandala-vps-soak-") as tmp:
            orch_ll = Orchestrator(Path(tmp) / "state_ll", gate_id="vps-bwrap-landlock", runner=landlock_runner)
            orch_eg = Orchestrator(Path(tmp) / "state_eg", gate_id="vps-bwrap-egress", runner=egress_runner)
            for orch in (orch_ll, orch_eg):
                orch.add_tenant("tenant-alpha", ["did:key:zVps0", "did:key:zVps1"])
                orch.add_tenant("tenant-beta", ["did:key:zVps0", "did:key:zVps1"])

            for idx in range(iterations):
                t0 = time.perf_counter()
                tenant = "tenant-alpha" if idx % 2 == 0 else "tenant-beta"
                agent = f"did:key:zVps{idx % 2}"
                rail = "x402" if tenant == "tenant-alpha" else "invoice"
                minor = 10 + (idx % 5) * 5

                if idx % 2 == 0:
                    kind = "bwrap_landlock_rw"
                    p = orch_ll.pass_(tenant, agent, policy={"mode": "default"}, spend_cap={"minor": 500, "currency": "USD"})
                    ws = orch_ll.workspaces_dir / p["slot_id"]
                    (ws / "in.txt").write_text(f"vps-soak-{idx}\n", encoding="utf-8")
                    res = orch_ll.exec_(
                        tenant,
                        p["slot_id"],
                        json.dumps({"program": "/bin/sh", "args": ["-c", "cp /workspace/in.txt /workspace/out.txt && cat /workspace/out.txt"], "rw": True}),
                        token=p["token"],
                    )
                    ok = res["exit"] == 0 and (ws / "out.txt").is_file() and (ws / "out.txt").read_text(encoding="utf-8") == f"vps-soak-{idx}\n"
                    orch_ll.settle(tenant, p["slot_id"], rail, f"{rail}-vps-{idx}", minor, "USD", gated_on_delivery=True)
                    term = orch_ll.terminate(tenant, p["slot_id"])
                    bundle = orch_ll.receipt(term["task_id"])
                    shutil.rmtree(ws, ignore_errors=True)
                else:
                    kind = "bwrap_egress_allow_deny"
                    allow_dest = f"127.0.0.1:{probe_port}"
                    p = orch_eg.pass_(
                        tenant,
                        agent,
                        policy={"mode": "default", "egress": [allow_dest]},
                        spend_cap={"minor": 500, "currency": "USD"},
                    )
                    ws = orch_eg.workspaces_dir / p["slot_id"]
                    probe_code = (
                        "import socket, os\n"
                        "def req(u, h):\n"
                        " s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(5)\n"
                        " s.connect(os.environ['MANDALA_EGRESS_SOCK'])\n"
                        " s.sendall(f'GET {u} HTTP/1.1\\r\\nHost: {h}\\r\\nConnection: close\\r\\n\\r\\n'.encode())\n"
                        " b = b''\n"
                        " while True:\n"
                        "  c = s.recv(4096)\n"
                        "  if not c: break\n"
                        "  b += c\n"
                        " s.close(); return b.decode('latin-1', 'replace')\n"
                        f"r1 = req('http://127.0.0.1:{probe_port}/ok', '127.0.0.1:{probe_port}')\n"
                        "r2 = req('http://forbidden.example:80/x', 'forbidden.example:80')\n"
                        "assert 'MANDALA_VPS_EGRESS_OK' in r1, r1\n"
                        "assert '403 Forbidden' in r2, r2\n"
                    )
                    res = orch_eg.exec_(
                        tenant,
                        p["slot_id"],
                        json.dumps({
                            "program": "/usr/bin/python3",
                            "args": ["-c", probe_code],
                            "net": True,
                            "egress": [allow_dest],
                        }),
                        token=p["token"],
                    )
                    orch_eg.settle(tenant, p["slot_id"], rail, f"{rail}-vps-{idx}", minor, "USD", gated_on_delivery=True)
                    term = orch_eg.terminate(tenant, p["slot_id"])
                    bundle = orch_eg.receipt(term["task_id"])
                    exec_recs = [r for r in bundle["receipts"] if r["type"] == "task.execution"]
                    eg = exec_recs[0]["body"].get("egress") or [] if exec_recs else []
                    has_allow = any(e.get("allowed") is True and e.get("enforcer") == "unix-proxy-allowlist" and e.get("bytes", 0) > 0 for e in eg)
                    has_deny = any(e.get("allowed") is False and e.get("destination") == "forbidden.example:80" for e in eg)
                    ok = res["exit"] == 0 and has_allow and has_deny
                    shutil.rmtree(ws, ignore_errors=True)

                wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                latencies.append(wall_ms)
                by_kind.setdefault(kind, []).append(wall_ms)
                if not ok:
                    failures.append({"idx": idx, "kind": kind, "exit": res["exit"]})
                bundles.append(bundle)
                expected_minor += minor
            del orch_ll, orch_eg
    finally:
        httpd.shutdown()
        httpd.server_close()

    gc.collect()
    wall_s = round(time.perf_counter() - t0_all, 2)
    billing = reconstruct_billing_from_bundles(
        bundles,
        rust_verifier_bin=str(rust_bin) if rust_bin else None,
        require_rust=require_rust,
    )
    if save_receipts_dir is not None and bundles:
        save_receipts_dir.mkdir(parents=True, exist_ok=True)
        for bundle in bundles:
            tid = str(bundle.get("task_id") or f"task-{time.time_ns()}").replace("/", "_").replace(":", "_")
            (save_receipts_dir / f"{tid}.json").write_text(json.dumps(bundle, sort_keys=True) + "\n", encoding="utf-8")
        existing = sorted(save_receipts_dir.glob("*.json"), key=lambda p: p.stat().st_mtime)
        if max_saved_receipts > 0 and len(existing) > max_saved_receipts:
            for old in existing[: len(existing) - max_saved_receipts]:
                old.unlink(missing_ok=True)

    gc.collect()
    after = _host_snapshot()
    drift = {
        "tmp_egress_leaked": after["tmp_egress_dirs"] - before["tmp_egress_dirs"],
        "tmp_egress_log_leaked": after["tmp_egress_log_dirs"] - before["tmp_egress_log_dirs"],
        "orphan_bwrap_pids": [p for p in after["bwrap_pids"] if p not in before["bwrap_pids"]],
        "orphan_proxy_pids": [p for p in after["proxy_pids"] if p not in before["proxy_pids"]],
        "fd_delta": after["open_fds"] - before["open_fds"],
        "rss_delta_kb": after["rss_kb"] - before["rss_kb"],
    }
    zero_drift = (
        drift["tmp_egress_leaked"] <= 0
        and drift["tmp_egress_log_leaked"] <= 0
        and len(drift["orphan_bwrap_pids"]) == 0
        and len(drift["orphan_proxy_pids"]) == 0
        and abs(drift["fd_delta"]) <= 8
    )
    billing_ok = (
        billing["verified"]
        and billing["grand_totals"].get("USD", 0) == expected_minor
        and billing["bundle_count"] == len(bundles)
    )
    s_lat = sorted(latencies) if latencies else [0.0]
    return {
        "schema": "mandala.soak_gatelite_vps.v1",
        "ok": len(failures) == 0 and zero_drift and billing_ok,
        "host": os.uname().nodename,
        "kernel": os.uname().release,
        "kvm_available": os.access("/dev/kvm", os.R_OK | os.W_OK),
        "profiles": [landlock_runner.profile_id, egress_runner.profile_id],
        "completed_cycles": len(bundles),
        "failed_cycles": len(failures),
        "failures": failures[:10],
        "wall_seconds": wall_s,
        "throughput_cycles_per_sec": round(len(bundles) / max(0.01, wall_s), 2),
        "latency_ms": {
            "p50": round(statistics.median(s_lat), 2),
            "p95": s_lat[min(len(s_lat) - 1, int(len(s_lat) * 0.95))],
            "max": s_lat[-1],
        },
        "by_kind_p50_ms": {k: round(statistics.median(v), 2) for k, v in sorted(by_kind.items())},
        "m9_billing": {
            "verified": billing["verified"],
            "reconciled": billing_ok,
            "bundles_verified": billing["bundle_count"],
            "dual_verified_count": billing["dual_verified_count"],
            "expected_usd_minor": expected_minor,
            "reconstructed_grand_totals": billing["grand_totals"],
            "rail_totals": billing["rail_totals"],
            "tenant_totals": billing["tenant_totals"],
            "statement_sha256": billing["statement_sha256"],
        },
        "host_drift": {
            "zero_host_drift": zero_drift,
            "checks": drift,
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="VPS 24/7 gate-lite (bwrap-landlock-v1 + bwrap-egress-v1) churn soak")
    ap.add_argument("--iterations", type=int, default=10)
    ap.add_argument("--checkpoint-file", default=None)
    ap.add_argument("--max-hours", type=float, default=72.0)
    ap.add_argument("--save-receipts-dir", default=None)
    ap.add_argument("--max-saved-receipts", type=int, default=300)
    ap.add_argument("--no-require-rust", action="store_true")
    ap.add_argument("--out-json", default=None)
    args = ap.parse_args(argv)

    ckpt_path = Path(args.checkpoint_file).expanduser() if args.checkpoint_file else None
    if ckpt_path is not None and args.max_hours > 0 and ckpt_path.is_file():
        ckpt = _load_or_init_ckpt(ckpt_path, max_hours=args.max_hours)
        elapsed_h = (time.time() - float(ckpt["started_at"])) / 3600.0
        if ckpt.get("completed_window") or elapsed_h >= args.max_hours:
            ckpt["completed_window"] = True
            ckpt["elapsed_hours"] = round(elapsed_h, 3)
            _save_atomic(ckpt_path, ckpt)
            print(json.dumps({"schema": "mandala.soak_gatelite_vps.v1", "ok": True, "skipped": True, "skip_reason": "soak_window_completed"}, indent=2))
            return 0

    rep = run_vps_soak(
        iterations=args.iterations,
        save_receipts_dir=Path(args.save_receipts_dir).expanduser() if args.save_receipts_dir else None,
        max_saved_receipts=args.max_saved_receipts,
        require_rust=not args.no_require_rust,
    )
    if ckpt_path is not None:
        ckpt = _load_or_init_ckpt(ckpt_path, max_hours=args.max_hours)
        now = round(time.time(), 2)
        ckpt["updated_at"] = now
        ckpt["elapsed_hours"] = round(max(0.0, (now - float(ckpt["started_at"])) / 3600.0), 3)
        if args.max_hours > 0 and ckpt["elapsed_hours"] >= args.max_hours:
            ckpt["completed_window"] = True
        ckpt["runs_executed"] = int(ckpt.get("runs_executed", 0)) + 1
        ckpt["total_completed_cycles"] += int(rep["completed_cycles"])
        ckpt["total_failed_cycles"] += int(rep["failed_cycles"])
        ckpt["total_dual_verified_bundles"] += int(rep["m9_billing"]["dual_verified_count"])
        ckpt["total_usd_minor"] += int(rep["m9_billing"]["reconstructed_grand_totals"].get("USD", 0))
        ckpt["tenant_totals"] = _merge_nested_totals(
            ckpt.get("tenant_totals") or {},
            rep["m9_billing"].get("tenant_totals") or {},
        )
        ckpt["rail_totals"] = _merge_nested_totals(
            ckpt.get("rail_totals") or {},
            rep["m9_billing"].get("rail_totals") or {},
        )
        if not rep["host_drift"]["zero_host_drift"]:
            ckpt["all_zero_host_drift"] = False
        if not rep["m9_billing"]["reconciled"]:
            ckpt["all_billing_reconciled"] = False
        ticks = list(ckpt.get("recent_ticks") or [])
        ticks.append({
            "ts": now,
            "ok": rep["ok"],
            "cycles": rep["completed_cycles"],
            "p50_ms": rep["latency_ms"]["p50"],
            "zero_host_drift": rep["host_drift"]["zero_host_drift"],
            "tenant_totals": rep["m9_billing"].get("tenant_totals") or {},
            "statement_sha256": rep["m9_billing"]["statement_sha256"],
        })
        ckpt["recent_ticks"] = ticks[-50:]
        _save_atomic(ckpt_path, ckpt)
        rep["rolling_checkpoint"] = {
            "path": str(ckpt_path),
            "runs_executed": ckpt["runs_executed"],
            "total_completed_cycles": ckpt["total_completed_cycles"],
            "elapsed_hours": ckpt["elapsed_hours"],
        }

    txt = json.dumps(rep, indent=2)
    if args.out_json:
        _save_atomic(Path(args.out_json).expanduser(), rep)
    print(txt)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
