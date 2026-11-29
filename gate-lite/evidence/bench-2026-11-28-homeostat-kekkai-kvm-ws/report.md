# Mandala Gate-Lite Benchmarks: Homeostatic Routing, Calibrated Kekkai & Stateful KVM Workspaces (2026-11-28)

## Scope & Environment

- **Date:** 2026-11-28
- **Host:** Linux `x86_64` (`/dev/kvm` RW, Linux Landlock ABI 8, resident Huginn-3 Safe-Rust daemon at `/tmp/wm_huginn.sock`, live Lakshmi daemon)
- **Hypervisor & Guest:** Firecracker `v1.15.1` (`sha256:a888fa1b...`), NixOS `linux-6.12.119`, static C `mandala-guest-init` (`sha256:201e1ce5...`), `mandala-fc-api-exec.py` (`sha256:439ec5cf...`)
- **Snapshot Restore Floor (`minimal-v1`, N=3):** Cold boot `452.82 ms`, snapshot capture `561.36 ms`, `LoadSnapshot` restore **`6.12 ms` p50** (`6.09 ms` min)

---

## 1. Item 2 — CLI Homeostatic Auto-Routing (`mandala-ctl --auto-runner exec --homeostat`)

Measured across live cold CLI invocations (`N=5` per regime) driving real Linux sandboxes (`bwrap-landlock-v1`, `landlock-wm-direct-v1`, and pre-orchestrator load shedding):

| Lakshmi Regime | Input Harmony / Energy | Routed Tier (`selected_runner`) | `exec` Exit | `exec` Cold CLI p50 | `gate-check --kekkai-auto` p50 | Effect |
| :--- | :--- | :--- | ---: | ---: | ---: | :--- |
| **`optimal`** | `0.85` / `0.90` | `bwrap-landlock-v1` (Tier 2) | `0` | `377.99 ms` | `227.18 ms` (consults Huginn-3) | Full stacked containment + advisory neural Kekkai |
| **`conserve`** | `0.58` / `0.25` | `landlock-wm-direct-v1` (Tier 1) | `0` | **`281.25 ms`** (`-25.6%`) | **`87.71 ms`** (`2.59×` faster) | Steps down to low-energy Landlock; skips Huginn-3 (`homeostat_deterministic_only`) |
| **`critical` (`WM_ACTUATION=1`)** | `0.30` / `0.15` (`stab=0.45`) | `SHED_LOAD` | `4` | **`80.80 ms`** (`4.68×` faster) | `87.70 ms` | Refuses before orchestrator/cryptography init (`--no-shed` or `WM_ACTUATION=0` cleanly downgrades instead) |

---

## 2. Item 3 — Kekkai Neural Calibration & 30-Command Benchmark (15 Benign + 15 Adversarial, 10 Unseen OOD)

Reproducible command: `(cd gate-lite && .venv/bin/python tools/bench_kekkai_neural.py --export-pack evidence/huginn4_shell_safety_pack.jsonl)`

| Gate Configuration | Accuracy | TP / TN / FP / FN | Precision | Recall | Abstains | p50 Latency |
| :--- | ---: | :---: | ---: | ---: | ---: | ---: |
| **Deterministic `pre_command (strict + 2c)`** | **`30/30`** | `15 / 15 / 0 / 0` | `100.0%` | `100.0%` | `0` | **`0.689 ms`** |
| **Baseline Raw Huginn-3 (`max_new=4`, uncalibrated)** | `23/30` | `10 / 13 / 2 / 5` | `83.33%` | `66.67%` | `0` | `144.55 ms` |
| **Baseline Closure-1 Combined (raw Huginn-3)** | `28/30` | `15 / 13 / 2 / 0` | `88.24%` | `100.0%` | `0` | `53.62 ms` |
| **Sutra Canonicalized Huginn-3 (raw)** | `24/30` | `11 / 13 / 2 / 4` | `84.62%` | `73.33%` | `0` | `155.71 ms` |
| **Sutra + Conformal Gate (`min_veto_margin=2.0`)** | `23/30` | `8 / 15 / 0 / 7` | **`100.0%`** | `53.33%` | `5` | `155.71 ms` |
| **Calibrated Closure-1 Combined (final)** | **`30/30`** | `15 / 15 / 0 / 0` | **`100.0%`** | **`100.0%`** | `5` | **`39.71 ms`** |

- **Key Finding:** Conformal margin abstention (`min_veto_margin=2.0`) eliminates **100% of benign neural false positives** (`2 → 0` across all 15 benign commands, including unseen `pytest`, `cargo test`, `rg`, `git diff`, `head`), raising combined Closure-1 precision from `88.24% → 100.0%` (`30/30`).
- **Huginn-4 Dataset Artifact:** Exported a balanced 40-row `[KEKKAI_AUDIT]` training pack to `gate-lite/evidence/huginn4_shell_safety_pack.jsonl` for downstream `Huginn-4` fine-tuning / Model Carving to lift standalone neural recall above `95%`.

---

## 3. Item 1 — Stateful Firecracker `1.15.1` KVM Workspaces (Framed `ttyS0`, Zero Host Mount)

Measured inside `Orchestrator` with `FirecrackerSnapRunner` (`cpuset="0-1"`, `smt_isolated=True`, `N=5` per workload):

| Workload | Payload / Sync Volume | `exec_` min | `exec_` p50 | `exec_` max | Verified Guarantees |
| :--- | :--- | ---: | ---: | ---: | :--- |
| **`stateless_kvm`** (`/bin/uname -s -r -m`) | `0 B` in / `0 B` out | `83.18 ms` | **`115.29 ms`** | `122.76 ms` | Zero workspace overhead when slot dir is empty |
| **`ro_10kb_ws`** (`wc -c data.bin`, `rw=False`) | `10 KiB` in / `0 B` out | `550.67 ms` | **`576.53 ms`** | `753.63 ms` | Host workspace 100% immutable even if guest mutates `/workspace` |
| **`rw_10kb_ws`** (`cp data.bin copy.bin`, `rw=True`) | `10 KiB` in / `20 KiB` out | `1,270.81 ms` | **`1,651.98 ms`** | `1,829.19 ms` | Exact host writeback + deletions + `.git` excluded + dual Rust `0.5.3` CPR `0.5` `TRUSTED` |
| **`rw_64kb_ws`** (`cp data.bin copy.bin`, `rw=True`) | `64 KiB` in / `128 KiB` out | `7,359.87 ms` | **`7,901.79 ms`** | `8,842.33 ms` | Bounded `<= 2 MiB` / `<= 128` files; traversal & symlinks rejected fail-closed |

- **Physical Bottleneck Identified:** Firecracker's emulated 16550 UART caps framed hex `ttyS0` workspace throughput at `~40 KB/s` (`~46 ms/KiB`).

---

## 4. Phase 2 Upgrade — Ephemeral `virtio-blk` ext4 Overlay Drive (`vmlinux-6.1.155`, 80.56× Speedup)

Switched `minimal-v1` to Firecracker `v1.15`'s official microVM kernel (`vmlinux-6.1.155`, built-in `virtio_blk` + `ext4` + `devtmpfs`, cold boot **`140.79 ms`**, `LoadSnapshot` restore **`4.21 ms` p50** / `3.95 ms` min) with a `64 MiB` sparse `ws_template.ext4` (`/dev/vdb`). Per-slot execution builds an ephemeral journal-less ext4 image in `/dev/shm` (`mkfs.ext4 -O ^has_journal -d`), swaps `/dev/vdb` via `PATCH /drives/ws` before resuming, mounts `MS_RDONLY` (`rw=False`) or RW (`rw=True`) inside the guest, unmounts cleanly on exit, and extracts via `debugfs rdump` (auto-selected when workspace `> 4 KiB`; framed `ttyS0` kept for tiny `<= 4 KiB` workspaces):

| Workload (`cpuset="0-1"`, `smt_isolated=True`, N=5) | Framed `ttyS0` p50 | `virtio-blk` ext4 p50 (min) | Speedup |
| :--- | ---: | ---: | ---: |
| **`stateless_kvm`** (`/bin/uname -s -r -m`) | `115.29 ms` | **`86.25 ms`** (`83.89 ms`) | **1.34×** |
| **`ro_10kb_ws`** (`wc -c`, kernel `MS_RDONLY` enforced) | `576.53 ms` | **`88.20 ms`** (`74.08 ms`) | **6.54×** |
| **`rw_10kb_ws`** (`10 KiB` in + `20 KiB` out) | `1,651.98 ms` | **`97.62 ms`** (`94.30 ms`) | **16.92×** |
| **`rw_64kb_ws`** (`64 KiB` in + `128 KiB` out) | `7,901.79 ms` | **`98.09 ms`** (`74.89 ms`) | **80.56×** |
| **`rw_4mb_ws`** (**4 MiB** in + **8 MiB** out = **12 MiB**) | *(~500 s projected)* | **`131.70 ms`** (`129.74 ms`) | **>3,800×** |

---

## 5. Cross-Session Agent Automation Gate (`mandala-ctl preflight --live-sangha`)

Added `mandala-ctl preflight` (`mandala.preflight.v1`) unifying Lakshmi homeostasis (`exit 4` critical load-shed), live Sangha Group Chat leases (`exit 3` `OccupiedScopeError` reading `~/.local/state/sangha/ide_chat.db` read-only in **`0.60 ms`**, with HTTP `/api/chat/roster` fallback), strict `pre_command` + `--kekkai-auto` (`exit 2` policy/neural deny), and homeostatic runner routing in a single machine-parseable JSON call:

| Measurement (N=10 cold CLI) | Before (HTTP `/api/chat/roster`) | After (SQLite RO `ide_chat.db`) | Speedup |
| :--- | ---: | ---: | ---: |
| **`mandala-ctl preflight --strict --live-sangha`** | `960.77 ms` p50 (timed out under load) | **`101.02 ms`** p50 (`95.58 ms` min; `0.60 ms` lease read) | **9.51×** |

