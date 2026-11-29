#!/usr/bin/env python3
"""Build minimal Firecracker 1.15.1 BusyBox snapshot artifacts and measure live KVM boot & snapshot restore.

Creates unprivileged `rootfs.ext4` (via `mkfs.ext4 -d`) and `initrd.cpio` (static BusyBox),
boots a live Firecracker microVM on `/dev/kvm`, takes real `vmstate.snap` + `mem.snap`
snapshots, and benchmarks N live `LoadSnapshot` restores.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 10.0):
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._socket_path)


def _fc_api(sock: Path, method: str, path: str, body: dict | None = None) -> tuple[int, str]:
    conn = _UnixHTTPConnection(str(sock), timeout=15.0)
    headers = {"Accept": "application/json"}
    raw = None
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=raw, headers=headers)
    resp = conn.getresponse()
    data = resp.read().decode("utf-8", errors="replace")
    conn.close()
    return resp.status, data


def _wait_socket(sock: Path, timeout_s: float = 5.0) -> None:
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        if sock.exists():
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(str(sock))
                s.close()
                return
            except OSError:
                pass
        time.sleep(0.01)
    raise TimeoutError(f"firecracker api socket did not appear: {sock}")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def build_busybox_images(snap_dir: Path) -> tuple[Path, Path]:
    busybox = shutil.which("busybox")
    if not busybox:
        raise FileNotFoundError("static busybox binary required")
    rootfs = snap_dir / "rootfs.ext4"
    initrd = snap_dir / "initrd.cpio"

    with tempfile.TemporaryDirectory(prefix="mandala-fc-root-") as tmp:
        root = Path(tmp) / "root"
        for sub in ("bin", "sbin", "dev", "proc", "sys", "tmp", "workspace"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        bb_dst = root / "bin" / "busybox"
        shutil.copy2(busybox, bb_dst)
        bb_dst.chmod(0o755)
        for cmd in (
            "sh", "echo", "cat", "sleep", "mount", "poweroff", "ls", "uname", "id",
            "test", "pwd", "wc", "cp", "mv", "rm", "mkdir", "touch", "sed", "grep",
            "head", "tail", "sha256sum", "sort", "tr", "cut", "find",
        ):
            os.symlink("busybox", root / "bin" / cmd)

        guest_init_c = Path(__file__).resolve().parents[1] / "runners" / "firecracker-snap-v1" / "mandala-guest-init.c"
        init_bin = root / "init"
        if guest_init_c.is_file() and shutil.which("gcc"):
            subprocess.run(
                ["gcc", "-O2", "-static", str(guest_init_c), "-o", str(init_bin)],
                check=True,
                capture_output=True,
                text=True,
            )
            init_bin.chmod(0o755)
            shutil.copy2(init_bin, root / "sbin" / "init")
        else:
            init_bin.write_text(
                "#!/bin/sh\n"
                "mount -t proc proc /proc 2>/dev/null || true\n"
                "mount -t sysfs sysfs /sys 2>/dev/null || true\n"
                "echo MANDALA_FC_READY\n"
                "while true; do sleep 1; done\n",
                encoding="utf-8",
            )
            init_bin.chmod(0o755)
            shutil.copy2(init_bin, root / "sbin" / "init")

        # 1. Build initrd.cpio (works even when distro kernel builds virtio_blk as module)
        with initrd.open("wb") as out_fh:
            find_p = subprocess.Popen(["find", "."], cwd=str(root), stdout=subprocess.PIPE)
            cpio_p = subprocess.Popen(
                ["cpio", "-o", "-H", "newc", "--quiet"],
                cwd=str(root),
                stdin=find_p.stdout,
                stdout=out_fh,
            )
            assert find_p.stdout is not None
            find_p.stdout.close()
            cpio_rc = cpio_p.wait()
            find_rc = find_p.wait()
            if cpio_rc != 0 or find_rc != 0:
                raise RuntimeError(f"cpio initrd build failed: find={find_rc} cpio={cpio_rc}")

        # 2. Build 16 MiB unprivileged ext4 rootfs via mkfs.ext4 -d
        mkfs = shutil.which("mkfs.ext4") or "/usr/sbin/mkfs.ext4"
        if rootfs.exists():
            rootfs.unlink()
        with rootfs.open("wb") as fh:
            fh.truncate(16 * 1024 * 1024)
        subprocess.run(
            [mkfs, "-q", "-F", "-d", str(root), str(rootfs)],
            check=True,
            capture_output=True,
            text=True,
        )

        # 3. Build 64 MiB sparse empty ext4 template for secondary virtio-blk workspace drive (/dev/vdb)
        ws_tpl = snap_dir / "ws_template.ext4"
        if ws_tpl.exists():
            ws_tpl.unlink()
        with ws_tpl.open("wb") as fh:
            fh.truncate(64 * 1024 * 1024)
        subprocess.run(
            [mkfs, "-q", "-F", "-O", "^has_journal", str(ws_tpl)],
            check=True,
            capture_output=True,
            text=True,
        )
    return rootfs, initrd


def create_live_snapshot(fc_bin: Path, snap_dir: Path, rootfs: Path, initrd: Path) -> dict:
    kernel = snap_dir / "kernel.bin"
    vmstate = snap_dir / "vmstate.snap"
    mem = snap_dir / "mem.snap"
    for p in (vmstate, mem):
        p.unlink(missing_ok=True)

    with tempfile.TemporaryDirectory(prefix="mandala-fc-boot-") as tmp:
        sock = Path(tmp) / "fc.sock"
        log_out = Path(tmp) / "serial.log"
        t0 = time.perf_counter()
        with log_out.open("wb") as ser_fh:
            proc = subprocess.Popen(
                [str(fc_bin), "--api-sock", str(sock), "--id", "mandala-snap-builder"],
                stdout=ser_fh,
                stderr=subprocess.PIPE,
            )
            try:
                _wait_socket(sock, timeout_s=5.0)
                st, body = _fc_api(
                    sock,
                    "PUT",
                    "/machine-config",
                    {"vcpu_count": 1, "mem_size_mib": 128, "smt": False},
                )
                if st >= 300:
                    raise RuntimeError(f"machine-config failed ({st}): {body}")
                st, body = _fc_api(
                    sock,
                    "PUT",
                    "/boot-source",
                    {
                        "kernel_image_path": str(kernel),
                        "initrd_path": str(initrd),
                        "boot_args": "console=ttyS0 reboot=k panic=1 pci=off rdinit=/init quiet",
                    },
                )
                if st >= 300:
                    raise RuntimeError(f"boot-source failed ({st}): {body}")
                st, body = _fc_api(
                    sock,
                    "PUT",
                    "/drives/rootfs",
                    {
                        "drive_id": "rootfs",
                        "path_on_host": str(rootfs),
                        "is_root_device": False,
                        "is_read_only": True,
                    },
                )
                if st >= 300:
                    raise RuntimeError(f"drives/rootfs failed ({st}): {body}")
                ws_tpl = snap_dir / "ws_template.ext4"
                if ws_tpl.is_file():
                    st, body = _fc_api(
                        sock,
                        "PUT",
                        "/drives/ws",
                        {
                            "drive_id": "ws",
                            "path_on_host": str(ws_tpl),
                            "is_root_device": False,
                            "is_read_only": False,
                        },
                    )
                    if st >= 300:
                        raise RuntimeError(f"drives/ws failed ({st}): {body}")
                t_start = time.perf_counter()
                st, body = _fc_api(sock, "PUT", "/actions", {"action_type": "InstanceStart"})
                if st >= 300:
                    raise RuntimeError(f"InstanceStart failed ({st}): {body}")

                boot_ms = None
                deadline = time.perf_counter() + 15.0
                while time.perf_counter() < deadline:
                    txt = log_out.read_text(encoding="utf-8", errors="replace")
                    if "MANDALA_FC_READY" in txt or "MANDALA_FC_BOOT_OK" in txt:
                        boot_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
                        break
                    if proc.poll() is not None:
                        err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                        raise RuntimeError(f"firecracker exited early ({proc.returncode}): {err} | serial={txt[-400:]}")
                    time.sleep(0.01)
                if boot_ms is None:
                    txt = log_out.read_text(encoding="utf-8", errors="replace")
                    raise TimeoutError(f"guest did not emit MANDALA_FC_READY within 15s; serial tail={txt[-400:]}")

                t_snap = time.perf_counter()
                st, body = _fc_api(sock, "PATCH", "/vm", {"state": "Paused"})
                if st >= 300:
                    raise RuntimeError(f"vm pause failed ({st}): {body}")
                st, body = _fc_api(
                    sock,
                    "PUT",
                    "/snapshot/create",
                    {
                        "snapshot_type": "Full",
                        "snapshot_path": str(vmstate),
                        "mem_file_path": str(mem),
                    },
                )
                if st >= 300:
                    raise RuntimeError(f"snapshot create failed ({st}): {body}")
                snap_create_ms = round((time.perf_counter() - t_snap) * 1000.0, 2)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)

    return {
        "cold_boot_to_init_ms": boot_ms,
        "snapshot_create_ms": snap_create_ms,
        "total_setup_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def bench_snapshot_restore(fc_bin: Path, snap_dir: Path, runs: int = 10) -> dict:
    vmstate = snap_dir / "vmstate.snap"
    mem = snap_dir / "mem.snap"
    times_ms: list[float] = []
    for i in range(runs + 2):
        with tempfile.TemporaryDirectory(prefix="mandala-fc-res-") as tmp:
            sock = Path(tmp) / "fc.sock"
            proc = subprocess.Popen(
                [str(fc_bin), "--api-sock", str(sock), "--id", f"mandala-res-{i}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            try:
                _wait_socket(sock, timeout_s=5.0)
                t0 = time.perf_counter()
                st, body = _fc_api(
                    sock,
                    "PUT",
                    "/snapshot/load",
                    {
                        "snapshot_path": str(vmstate),
                        "mem_backend": {"backend_path": str(mem), "backend_type": "File"},
                        "enable_diff_snapshots": False,
                        "resume_vm": True,
                    },
                )
                dt = (time.perf_counter() - t0) * 1000.0
                if st >= 300:
                    raise RuntimeError(f"snapshot/load failed ({st}): {body}")
                if i >= 2:  # 2 warmup runs
                    times_ms.append(round(dt, 2))
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
    s = sorted(times_ms)
    return {
        "runs": len(times_ms),
        "p50_ms": round(statistics.median(s), 2),
        "mean_ms": round(statistics.mean(s), 2),
        "min_ms": s[0],
        "p95_ms": s[min(len(s) - 1, int(len(s) * 0.95))],
        "max_ms": s[-1],
        "samples_ms": times_ms,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--snap-dir",
        default=str(Path.home() / ".local" / "share" / "mandala" / "fc-snapshots" / "minimal-v1"),
    )
    ap.add_argument("--runs", type=int, default=10)
    args = ap.parse_args()

    snap_dir = Path(args.snap_dir).expanduser()
    fc_bin = Path(shutil.which("firecracker") or "")
    if not fc_bin.is_file():
        print("firecracker binary not found in PATH", file=sys.stderr)
        return 1
    if not (snap_dir / "kernel.bin").is_file():
        print(f"kernel.bin missing in {snap_dir}", file=sys.stderr)
        return 1

    rootfs, initrd = build_busybox_images(snap_dir)
    boot_info = create_live_snapshot(fc_bin, snap_dir, rootfs, initrd)
    restore_info = bench_snapshot_restore(fc_bin, snap_dir, runs=args.runs)
    digests = {
        name: _sha256(snap_dir / name)
        for name in ("kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap")
    }
    report = {
        "firecracker_sha256": _sha256(fc_bin),
        "snapshot_dir_name": snap_dir.name,
        "boot": boot_info,
        "restore": restore_info,
        "digests": digests,
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
