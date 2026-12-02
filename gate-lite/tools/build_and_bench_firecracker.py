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
        for sub in ("bin", "sbin", "dev", "proc", "sys", "tmp", "workspace", "usr", "etc"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        os.symlink("/usr/lib", root / "lib")
        os.symlink("/usr/lib64", root / "lib64")
        (root / "etc" / "passwd").write_text("root:x:0:0:root:/tmp:/bin/sh\n", encoding="utf-8")
        (root / "etc" / "group").write_text("root:x:0:\n", encoding="utf-8")
        (root / "etc" / "hosts").write_text("127.0.0.1 localhost\n", encoding="utf-8")
        (root / "etc" / "ssl").mkdir(parents=True, exist_ok=True)
        os.symlink("/usr/share/ca-certificates", root / "etc" / "ssl" / "certs")
        bb_dst = root / "bin" / "busybox"
        shutil.copy2(busybox, bb_dst)
        bb_dst.chmod(0o755)
        for cmd in (
            "sh", "echo", "cat", "sleep", "mount", "poweroff", "ls", "uname", "id",
            "test", "pwd", "wc", "cp", "mv", "rm", "mkdir", "touch", "sed", "grep",
            "head", "tail", "sha256sum", "sort", "tr", "cut", "find", "env", "diff",
            "true", "false", "printf", "dd", "stat", "df", "free", "ps", "kill",
            "ip", "ifconfig", "ping", "wget", "nc",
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


def _collect_ldd_deps(binaries: list[Path]) -> set[Path]:
    deps: set[Path] = set()
    for bin_path in binaries:
        if not bin_path.is_file():
            continue
        res = subprocess.run(["ldd", str(bin_path)], capture_output=True, text=True, check=False)
        for line in res.stdout.splitlines():
            parts = line.strip().split()
            cand = None
            if "=>" in parts:
                idx = parts.index("=>")
                if idx + 1 < len(parts) and parts[idx + 1].startswith("/"):
                    cand = parts[idx + 1]
            elif parts and parts[0].startswith("/"):
                cand = parts[0]
            if cand and Path(cand).exists():
                deps.add(Path(cand))
    return deps


def build_toolchain_image(snap_dir: Path, size_mib: int = 160) -> Path:
    """Build a shared read-only ext4 toolchain image (python3 + git + curl + CA bundle) mounted at /usr (/dev/vdc)."""
    mkfs = shutil.which("mkfs.ext4") or "/usr/sbin/mkfs.ext4"
    py_bin = Path(shutil.which("python3") or "/usr/bin/python3").resolve()
    git_bin = Path(shutil.which("git") or "/usr/bin/git").resolve()
    curl_cand = shutil.which("curl") or "/usr/bin/curl"
    curl_bin = Path(curl_cand).resolve() if curl_cand and Path(curl_cand).is_file() else None
    git_remote_http = Path("/usr/lib/git-core/git-remote-http")
    git_http_fetch = Path("/usr/lib/git-core/git-http-fetch")
    ca_bundle_src = Path("/etc/ssl/certs/ca-certificates.crt")
    if not py_bin.is_file() or not git_bin.is_file():
        raise FileNotFoundError(f"python3 ({py_bin}) and git ({git_bin}) are required for toolchain.ext4")

    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    py_stdlib = Path("/usr/lib") / py_ver
    if not py_stdlib.is_dir():
        raise FileNotFoundError(f"python stdlib directory not found: {py_stdlib}")

    tc_img = snap_dir / "toolchain.ext4"
    exclude_dirs = {
        "__pycache__",
        "test",
        "tests",
        "idlelib",
        "tkinter",
        "turtledemo",
        "ensurepip",
        "venv",
        "pydoc_data",
    }

    with tempfile.TemporaryDirectory(prefix="mandala-fc-tc-") as tmp:
        stage = Path(tmp) / "usr"
        for sub in (
            "bin",
            "lib",
            "lib64",
            "lib/x86_64-linux-gnu",
            "lib/git-core",
            "share/git-core/templates",
            "share/ca-certificates",
        ):
            (stage / sub).mkdir(parents=True, exist_ok=True)

        # Copy python3, git, curl, git-remote-http(s), and CA bundle
        extra_bins: list[Path] = []
        dst_py = stage / "bin" / py_bin.name
        shutil.copy2(py_bin, dst_py)
        dst_py.chmod(0o755)
        if py_bin.name != "python3":
            os.symlink(py_bin.name, stage / "bin" / "python3")
        if py_bin.name != py_ver and not (stage / "bin" / py_ver).exists():
            os.symlink(py_bin.name, stage / "bin" / py_ver)

        dst_git = stage / "bin" / "git"
        shutil.copy2(git_bin, dst_git)
        dst_git.chmod(0o755)

        if curl_bin is not None and curl_bin.is_file():
            dst_curl = stage / "bin" / "curl"
            shutil.copy2(curl_bin, dst_curl)
            dst_curl.chmod(0o755)
            extra_bins.append(curl_bin)

        if git_remote_http.is_file():
            dst_grh = stage / "lib" / "git-core" / "git-remote-http"
            shutil.copy2(git_remote_http.resolve(), dst_grh)
            dst_grh.chmod(0o755)
            os.symlink("git-remote-http", stage / "lib" / "git-core" / "git-remote-https")
            os.symlink("git-remote-http", stage / "lib" / "git-core" / "git-remote-ftp")
            extra_bins.append(git_remote_http.resolve())
        if git_http_fetch.is_file():
            dst_ghf = stage / "lib" / "git-core" / "git-http-fetch"
            shutil.copy2(git_http_fetch.resolve(), dst_ghf)
            dst_ghf.chmod(0o755)
            extra_bins.append(git_http_fetch.resolve())

        if ca_bundle_src.is_file():
            dst_ca = stage / "share" / "ca-certificates" / "ca-certificates.crt"
            shutil.copy2(ca_bundle_src.resolve(), dst_ca)
            dst_ca.chmod(0o644)

        # Copy trimmed Python stdlib + lib-dynload
        dst_stdlib = stage / "lib" / py_ver
        dynload_sos: list[Path] = []
        for cur_root, dirs, files in os.walk(py_stdlib):
            cur_p = Path(cur_root)
            rel_dir = cur_p.relative_to(py_stdlib)
            dirs[:] = [
                d for d in sorted(dirs)
                if d not in exclude_dirs and not d.startswith("config-")
            ]
            out_dir = dst_stdlib / rel_dir
            out_dir.mkdir(parents=True, exist_ok=True)
            for fname in sorted(files):
                if fname.endswith((".pyc", ".pyo")):
                    continue
                src_f = cur_p / fname
                if src_f.is_symlink() or not src_f.is_file():
                    continue
                shutil.copy2(src_f, out_dir / fname)
                if fname.endswith(".so"):
                    dynload_sos.append(src_f)

        # Copy all transitive shared library dependencies (including ld-linux & libnss_files)
        ldd_paths = _collect_ldd_deps([py_bin, git_bin, *extra_bins, *dynload_sos])
        for nss_cand in (
            Path("/lib/x86_64-linux-gnu/libnss_files.so.2"),
            Path("/usr/lib/x86_64-linux-gnu/libnss_files.so.2"),
        ):
            if nss_cand.is_file():
                ldd_paths.add(nss_cand)
                break
        for lib_p in sorted(ldd_paths):
            real_lib = lib_p.resolve()
            # Map /lib/... or /usr/lib/... -> stage/lib/..., /lib64/... -> stage/lib64/...
            s_lib = str(lib_p)
            if s_lib.startswith("/usr/"):
                rel_s = s_lib[len("/usr/") :]
            elif s_lib.startswith("/"):
                rel_s = s_lib[1:]
            else:
                continue
            dst_lib = stage / rel_s
            dst_lib.parent.mkdir(parents=True, exist_ok=True)
            if not dst_lib.exists():
                shutil.copy2(real_lib, dst_lib)
                dst_lib.chmod(0o755)

        # Pre-compile .pyc bytecode into the read-only toolchain so python3 -m unittest avoids cold parsing
        subprocess.run(
            [str(py_bin), "-m", "compileall", "-q", "-f", "-d", f"/usr/lib/{py_ver}", str(dst_stdlib)],
            check=False,
            capture_output=True,
            text=True,
        )

        # Ensure /lib64/ld-linux-x86-64.so.2 exists inside stage/lib64
        ld_linux = Path("/lib64/ld-linux-x86-64.so.2")
        dst_ld = stage / "lib64" / "ld-linux-x86-64.so.2"
        if ld_linux.exists() and not dst_ld.exists():
            shutil.copy2(ld_linux.resolve(), dst_ld)
            dst_ld.chmod(0o755)

        if tc_img.exists():
            tc_img.unlink()
        with tc_img.open("wb") as fh:
            fh.truncate(size_mib * 1024 * 1024)
        subprocess.run(
            [mkfs, "-q", "-F", "-O", "^has_journal", "-d", str(stage), str(tc_img)],
            check=True,
            capture_output=True,
            text=True,
        )
    return tc_img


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
                cwd=str(tmp),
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
                tc_img = snap_dir / "toolchain.ext4"
                if tc_img.is_file():
                    st, body = _fc_api(
                        sock,
                        "PUT",
                        "/drives/toolchain",
                        {
                            "drive_id": "toolchain",
                            "path_on_host": str(tc_img),
                            "is_root_device": False,
                            "is_read_only": True,
                        },
                    )
                    if st >= 300:
                        raise RuntimeError(f"drives/toolchain failed ({st}): {body}")
                st, body = _fc_api(
                    sock,
                    "PUT",
                    "/vsock",
                    {"guest_cid": 3, "uds_path": "vsock.sock"},
                )
                if st >= 300:
                    raise RuntimeError(f"vsock failed ({st}): {body}")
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
                cwd=str(tmp),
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
    ap.add_argument("--no-toolchain", action="store_true", help="skip building shared read-only toolchain.ext4")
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
    if args.no_toolchain:
        (snap_dir / "toolchain.ext4").unlink(missing_ok=True)
    else:
        build_toolchain_image(snap_dir)
    boot_info = create_live_snapshot(fc_bin, snap_dir, rootfs, initrd)
    restore_info = bench_snapshot_restore(fc_bin, snap_dir, runs=args.runs)
    digests = {
        name: _sha256(snap_dir / name)
        for name in ("kernel.bin", "rootfs.ext4", "mem.snap", "vmstate.snap")
    }
    if (snap_dir / "toolchain.ext4").is_file():
        digests["toolchain.ext4"] = _sha256(snap_dir / "toolchain.ext4")
    report = {
        "firecracker_sha256": _sha256(fc_bin),
        "snapshot_dir_name": snap_dir.name,
        "vsock_enabled": True,
        "toolchain_ro_enabled": (snap_dir / "toolchain.ext4").is_file(),
        "boot": boot_info,
        "restore": restore_info,
        "digests": digests,
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
