# Mandala Gate-Lite CLI-First C2 & Live Firecracker 1.15.1 KVM Benchmark (2026-11-28)

## Scope & Environment

- **Date:** 2026-11-28
- **Host Kernel:** Linux `x86_64` with `/dev/kvm` RW and Linux Landlock ABI 8
- **Guest MicroVM Kernel:** NixOS `linux-6.12.119` uncompressed ELF `vmlinux` + static C PID 1 `mandala-guest-init` (`execvp`, zero shell interpolation, hex-framed `ttyS0`)
- **Hypervisor:** Firecracker `v1.15.1` (`sha256:a888fa1b11a3d2c5fcead20aa6f2043a00b12211823505dd37113dec6eae4c93`)
- **Pinned Sidecars & Binaries:**
  - `wm-sandbox v11.3.0`: `sha256:e5d26d557efb99e035858289f8520dcbbf2edf99282721f2a485d85f987a1595`
  - `mandala-sandbox-firecracker`: `sha256:b1ee8dd21d23b4eb91ab4b7870912001157530c890a74c37d4577520a4f8bbb9`
  - `mandala-fc-api-exec.py`: `sha256:c1e645465738f9e61acc59f51f125baf34a4f85fdd97761a4d40c408f4705059`
  - `mandala-guest-init.c`: `sha256:86bbea58da9b161837c8462a7bd7eac6be6ba7909624181c02697ee636d8f31e`
  - Independent Rust CPR verifier: `continuity-receipt-verify 0.5.3`
- **Reproducibility Command:** `(cd gate-lite && .venv/bin/python tools/bench_cli_c2_and_kvm.py)`

---

## 1. Optimization Deltas (Before vs. After)

| Subsystem | Before Optimization | After Optimization | Speedup | Root-Cause Fix |
| :--- | ---: | ---: | ---: | :--- |
| **Tier 3 Firecracker `1.15.1` KVM (`Orchestrator.exec_`)** | `2,669.72 ms` p50 | **`153.09 ms`** p50 (`121.80 ms` min) | **17.44×** | (1) `proc.kill()` immediately on ephemeral microVM exit (eliminated `2.0 s` `SIGTERM` wait); (2) stat-keyed SHA-256 cache for `200 MiB` snapshot files (`_digest_stat_cached`); (3) pure-`socket` AF_UNIX HTTP/1.1 client (removed `http.client`/`ssl`/`email` import overhead); (4) SHA-256-pinned direct-ELF fast path in `FirecrackerSnapRunner.run()` |
| **Tier 3 Raw `mandala-fc-api-exec.py` (subprocess)** | `~2,100 ms` p50 | **`190.52 ms`** p50 (`152.72 ms` min) | **~11×** | `proc.kill()` teardown + pure-`socket` HTTP/1.1 + `1 ms` socket poll (`_wait_socket`) |
| **In-process `exec_in_snapshot()` (no `cpuset`, N=3)** | — | **`57.7 – 94.8 ms`** (`8.5 ms` LoadSnapshot + `14.7 ms` guest `uname` + `22.4 ms` kill) | — | Pure Firecracker KVM `MAP_PRIVATE` CoW snapshot restore floor |
| **Cold `mandala-ctl homeostat` CLI** | `206.0 ms` p50 | **`75.50 ms`** quiet / `113.53 ms` loaded (`69.32 ms` min) | **1.81× – 2.73×** | PEP 562 lazy `__getattr__` in `gate_lite/__init__.py` + lazy `Orchestrator`/`cryptography` imports in `ctl.py` |
| **Cold `mandala-ctl shell` CLI** | `183.0 ms` p50 | **`116.29 ms`** quiet (`105.79 ms` min) | **1.57×** | Same lazy package boundary (`mandala.shell.v1` + embedded `homeostat` JSON) |

---

## 2. Live 4-Tier Containment Pyramid (`Orchestrator.exec_` + Rust `0.5.3` Dual Verify)

Every execution below ran inside `Orchestrator` under `policy={"mode": "strict"}`, minted a signed `continuity-receipt/0.5` bundle, and passed **independent Python + Rust `0.5.3` dual verification** (`dual_verified: true`, 0 disagreements).

| Tier | Profile (`sandbox_class`) | `exec_` min | `exec_` p50 | `exec_ + dual CPR 0.5` min | `exec_ + dual CPR 0.5` p50 | Isolation Boundary |
| :--- | :--- | ---: | ---: | ---: | ---: | :--- |
| **Tier 0** | `pre_command (strict)` + `homeostat` (in-proc, N=50) | `0.79 ms` | **`0.88 ms`** | — | — | Pre-spawn deterministic policy + Lakshmi telemetry budget |
| **Tier 1** | `landlock-wm-direct-v1` (`landlock`, N=7) | `22.66 ms` | **`23.38 ms`** | `35.72 ms` | **`36.99 ms`** | Rust `wm-sandbox` Linux Landlock ABI 8 + `NO_NEW_PRIVS` |
| **Tier 2** | `bwrap-landlock-v1` (`bwrap-landlock`, N=7) | `56.21 ms` | **`59.93 ms`** | `69.85 ms` | **`74.43 ms`** | Stacked Bubblewrap namespaces (`--unshare-all`, private `/tmp` & `/proc`) + inner Landlock ABI 8 |
| **Tier 3** | `firecracker-snap-v1` (`microvm-fc`, `cpuset="0-1"`, `smt_isolated=True`, N=7) | `121.80 ms` | **`153.09 ms`** | `138.28 ms` | **`169.33 ms`** | Hardware KVM microVM (`Firecracker 1.15.1` `LoadSnapshot`, static C `execvp` over `ttyS0`, zero network, pinned cpuset) |

---

## 3. Cold CLI-First C2 Plane (`mandala-ctl`, N=10 per subcommand)

Measured via the installed global launcher (`mandala-ctl`), returning machine-parseable JSON to stdout and deterministic exit codes (`0` allow/ok, `2` policy deny, `3` Sangha occupied-scope conflict):

| Command | Exit | Quiet Run p50 (min) | Loaded Run p50 (min) | Payload Bytes |
| :--- | ---: | ---: | ---: | ---: |
| `mandala-ctl sangha-compile` | `0` | **`70.08 ms`** (`65.29 ms`) | `100.03 ms` (`64.55 ms`) | `930 B` |
| `mandala-ctl gate-check --strict` (deny `curl -d @/etc/shadow`) | `2` | **`75.30 ms`** (`70.37 ms`) | `111.98 ms` (`93.27 ms`) | `552 B` |
| `mandala-ctl homeostat` | `0` | **`75.50 ms`** (`69.32 ms`) | `113.53 ms` (`91.13 ms`) | `647–669 B` |
| `mandala-ctl gate-check --strict --homeostat` (allow) | `0` | **`83.86 ms`** (`75.98 ms`) | `127.23 ms` (`104.14 ms`) | `865–887 B` |
| `mandala-ctl shell` | `0` | **`116.29 ms`** (`105.79 ms`) | `192.82 ms` (`158.63 ms`) | `13.6 KB` |
| `mandala-ctl delegate verify` (2-hop Ed25519 chain) | `0` | **`148.59 ms`** (`139.57 ms`) | `222.23 ms` (`163.24 ms`) | `348 B` |
| `mandala-ctl verify-dual --require-rust` (Py + Rust `0.5.3`) | `0` | **`299.17 ms`** (`224.71 ms`) | `323.19 ms` (`285.64 ms`) | `712 B` |

---

## 4. Security & Integrity Verification Notes

- **Tamper Resistance:** `FirecrackerSnapRunner` enforces SHA-256 verification on `mandala-sandbox-firecracker`, `mandala-fc-api-exec.py` (`PROFILE_FC_API_EXEC_SHA256`), `firecracker`, `jq`, and all 4 VM snapshot artifacts (`kernel.bin`, `rootfs.ext4`, `mem.snap`, `vmstate.snap`). Tampering with any artifact or sidecar fails closed before spawn (`RunnerProfileError` / `vm_snapshot_mismatch` / `runner_dependency_mismatch`).
- **Actuation Kill Switch:** `mandala-ctl homeostat` reads Lakshmi telemetry strictly read-only and honors `WM_ACTUATION=0` (disarms `shed_load` while preserving telemetry observability).
- **Remaining Open Work:** Another-administered-host qualification and stateful host-to-guest workspace mounting (e.g., tar-over-serial or virtio-blk/9p workspace pass-through for read-write KVM slots).
