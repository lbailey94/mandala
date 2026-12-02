# Firecracker v1.15.1 KVM — Native AF_VSOCK, Read-Only `toolchain.ext4`, `--require-kvm`, and M1–M8 Acceptance Report (2026-12-01)

## Environment & Pinned Artifacts
- **Hypervisor:** Firecracker `v1.15.1` (`sha256:7e8b57e8...`), Linux guest `6.1.155+` (`vmlinux-6.1.155`)
- **Guest PID 1:** static C `mandala-guest-init.c` (`sha256:c573fa42...`) — concurrent `poll()` loop over native `AF_VSOCK` port `5252` (binary length-prefixed frames) + automatic `ttyS0` hex-framed fallback
- **Host Sidecar:** `mandala-fc-api-exec.py` (`sha256:f35c50bd...`) — isolated per-VM relative `vsock.sock` via `cwd=tmp_path`, `AF_VSOCK` client with automatic `ttyS0` fallback, `virtio-blk` ext4 DMA workspace, chunk-buffered deadline reader
- **Shared Read-Only Toolchain Drive (`/dev/vdc -> /usr`, `MS_RDONLY | MS_NOATIME`):** `toolchain.ext4` (128 MiB sparse ext4, `python3` 3.12.3 + precompiled `.pyc` stdlib + `git` 2.43.0 + transitive `ldd` shared libs)
- **Neural Security Gate:** Live 3-organ Safe-Rust `wm-kekkai-trinity` (`huginn_3_5`, `kekkai_content_3_6`, `kekkai_jb_3_7`) wired fail-closed via `mandala-ctl preflight --require-kvm --kekkai-trinity`

## Head-to-Head Benchmark: Native AF_VSOCK vs `ttyS0`

| Workload | `AF_VSOCK` Total p50 (exec p50) | `ttyS0` Total p50 (exec p50) | Speedup (End-to-End / Exec I/O) |
| :--- | ---: | ---: | ---: |
| Stateless `/bin/uname -a` (N=5) | `124.30 ms` (`90.32 ms` min, exec `39.04 ms`) | `93.23 ms` (`81.21 ms` min, exec `35.93 ms`) | Parity (~1×) |
| **64 KiB stdout burst** (N=3) | **`108.94 ms`** (exec `23.19 ms`) | `9,549.40 ms` (exec `9,431.94 ms`) | **`87.7×`** (**`406.7×`** I/O) |
| **1 MiB stdout burst** (N=3) | **`249.06 ms`** (exec `159.33 ms`) | *(exceeds 30s UART ceiling)* | **>120×** |
| **64 KiB RW workspace (direct)** (N=2) | **`162.93 ms`** (exec `35.09 ms`) | `25,713.87 ms` (exec `25,619.93 ms`) | **`157.8×`** (**`730.1×`** I/O) |
| 64 KiB RW workspace (`virtio-blk` + `vsock`) | `262.95 ms` (exec `60.97 ms`) | — | Scales to 48 MiB DMA |
| `git --version` (RO `/usr`) (N=3) | `221.16 ms` (`151.61 ms` min) | — | Zero host pollution |
| `python3` (`unittest,json,hashlib,sqlite3`) | `806.16 ms` (`435.50 ms` min) | — | Precompiled `.pyc` RO `/usr` |

## M1–M8 Acceptance Matrix (§9.4, `tests/test_firecracker_m1_m8.py`)

| Drill | Verification | Result |
| :--- | :--- | :--- |
| **M1** | Snapshot restore, AF_VSOCK exact exit codes (`0`/`42`/`127`), `ttyS0` fallback, `--require-kvm`, live `python3 -m unittest` + `git init/add/commit/log` screened fail-closed by `wm-kekkai-trinity` (ALLOW + VETO) | **PASS** |
| **M2** | Zero NICs (`/sys/class/net == ["lo"]`), outbound TCP `1.1.1.1:80` fails immediately (`ENETUNREACH`) | **PASS** |
| **M3** | Strict `pre_command` denies unapproved egress before VM spawn; allowed zero-NIC unittest seals dual-verified CPR 0.5 receipt | **PASS** |
| **M4** | Runaway loop killed at `0.8s` wall timeout with Firecracker PID reaped (`ProcessLookupError`); 80 MiB `/tmp/bomb` halted by 64 MiB tmpfs cap (`ENOSPC`), host untouched | **PASS** |
| **M5** | Concurrent fork siblings from shared `vmstate.snap`/`mem.snap` cannot observe sibling `/tmp` or `/workspace`; both refused on `touch /usr/pwn` (`EROFS`) | **PASS** |
| **M6** | Host probes isolated: `/dev/kvm`, `/home/lucas`, `/etc/shadow` absent; PID 1 is `/init`; guest kernel `6.1.155+` != host kernel | **PASS** |
| **M7** | `orch.terminate` rejects pass reuse fail-closed, zero `/dev/shm/mandala-fc-api-*` leaks, dual Python+Rust CPR 0.5 verified with `toolchain_ro_sha256` | **PASS** |
| **M8** | Concurrent mandalas over isolated `vsock.sock`: **`N=8` in `279.89 ms` wall** (`p50=186.55 ms`, `max=227.20 ms`); **`N=16` in `366.35 ms` wall** (`p50=253.71 ms`, `max=319.36 ms`, ~43.7 VMs/s) | **PASS** |

## Test Suite Totals
- Unit suite: **251/251 PASS** (24 env-gated skipped without `GATE_LITE_REAL_RUNNER_TESTS=1`)
- Live KVM suite (`test_cli_c2_and_live_firecracker.py` + `test_firecracker_m1_m8.py`): **18/18 PASS** (0 warnings, 0 errors)
