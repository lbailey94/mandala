# Read-Set Observers: Empirical Benchmark & Honest Tradeoffs

Host: Linux `7.0.0-56-generic` (`x86_64`), `uid=1000` (`CapEff=0`), `kernel.yama.ptrace_scope=1`, LSMs `lockdown,capability,landlock,yama,apparmor,bpf,ima,evm`, workload: `bwrap-landlock-v1` running `python3` reading `/workspace/public.txt` (`iters=7`).

Evidence JSON: [read_set_observers.json](file:///home/lucas/Desktop/front%20burner/repos/MANDALA_OS-wt-karma-effects/gate-lite/evidence/bench-2026-12-29-breach-matrix/read_set_observers.json)
Prototype & Benchmark: [read_set_observers_proto.py](file:///home/lucas/Desktop/front%20burner/repos/MANDALA_OS-wt-karma-effects/gate-lite/tools/read_set_observers_proto.py), [bench_read_set_observers.py](file:///home/lucas/Desktop/front%20burner/repos/MANDALA_OS-wt-karma-effects/gate-lite/tools/bench_read_set_observers.py)

## 1. Measured Latency & H3 (`< 10 ms`) Verdict

| Observer | p50 (ms) | p95 (ms) | min / max (ms) | Overhead p50 | Ratio | H3 (`<10 ms`) |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `none` (`bwrap-landlock-v1`) | 43.50 | 50.18 | 38.89 / 50.19 | 0.00 ms | 1.00x | baseline |
| `fanotify` (`FAN_REPORT_DFID_NAME` + `FAN_MARK_INODE`) | 46.81 | 51.35 | 45.26 / 51.58 | **+3.31 ms** | 1.08x | **PASS** |
| `seccomp-unotify` (`CONTINUE`, 125 traps) | 70.67 | 98.92 | 67.93 / 103.79 | +27.17 ms | 1.62x | **FAIL** |
| `seccomp-unotify` (`ADDFD` for `/workspace/*`, 125 traps) | 74.02 | 105.64 | 66.13 / 111.14 | +30.52 ms | 1.70x | **FAIL** |
| `ptrace-strace` (`strace -f -e trace=openat,openat2`) | 126.82 | 154.77 | 110.93 / 161.94 | +83.32 ms | 2.92x | **FAIL** |
| `ebpf-tetragon` | — | — | — | — | — | unavail (`unprivileged_bpf_disabled=2`) |

All working observers (`ptrace-strace`, `fanotify`, `seccomp-unotify` `continue` and `addfd`) produced the identical read-set commitment `sha256:2a33f30a2196b81ac2c1d931bae47c61ff19e693d71e6b01286e81591f778115` (`read_set_count=1`).

Why `seccomp-unotify` misses H3 here: cBPF cannot dereference user-space path pointers, so every `openat`/`openat2` across `bwrap` + Landlock + Python startup (125 syscalls) traps to the supervisor (`per_notif_p50=58.23 us`, `p95=122.18 us` in Python).

## 2. `kernel.yama.ptrace_scope=2` Compatibility

| Observer | Unprivileged at `ptrace_scope=2`? | Kernel Mechanism |
| --- | --- | --- |
| `ptrace-strace` | **No (`EPERM`)** | `YAMA_SCOPE_CAPABILITY` requires `CAP_SYS_PTRACE` for `ptrace` attach. |
| `seccomp-unotify` | **Partial (`EPERM` on path read)** | `SECCOMP_SET_MODE_FILTER` (`NEW_LISTENER`) and `NOTIF_RECV/SEND/ADDFD` do **not** use `ptrace` and succeed. However, reading `req.data.args[1]` via `process_vm_readv` or `/proc/<pid>/mem` calls `ptrace_may_access(PTRACE_MODE_ATTACH_REALCREDS)`, which Yama `ptrace_scope=2` blocks with `EPERM` without `CAP_SYS_PTRACE` (`PR_SET_PTRACER` only applies at `ptrace_scope=1`). |
| `fanotify` (`DFID_NAME` + `INODE`) | **Yes** | Independent of Yama `ptrace_scope`. |

## 3. Honest TOCTOU & FD-Coverage Tradeoffs

### `seccomp-unotify`
- **Memory-read TOCTOU (`CONTINUE` mode)**: Between `process_vm_readv` reading `pathname` and the kernel executing `openat` after `SECCOMP_USER_NOTIF_FLAG_CONTINUE`, another thread in the tracee can mutate the user-space buffer. `SECCOMP_IOCTL_NOTIF_ID_VALID` detects stale/cancelled notifications around the memory read, but does **not** prevent a concurrent thread from overwriting the path buffer after `CONTINUE` is sent.
- **Mitigation (`ADDFD` mode)**: For `/workspace/*` reads, opening the resolved host path with `O_RDONLY | O_NOFOLLOW | O_CLOEXEC` and injecting it via `SECCOMP_IOCTL_NOTIF_ADDFD | SECCOMP_ADDFD_FLAG_SEND` eliminates the user-space buffer race (at the cost of supervisor-side `openat` semantics/cwd handling and +3.35 ms extra p50 vs `CONTINUE`).
- **FD-coverage gaps**: Only observes trapped syscalls (`openat`, `openat2`). Does not observe `mmap`/reads of pre-opened parent fds, or `io_uring` `IORING_OP_OPENAT` if `io_uring` is permitted.

### `fanotify` (`FAN_REPORT_FID` / `FAN_REPORT_DFID_NAME`)
- **Unprivileged capability limits (verified on `7.0.0-56-generic`, `uid=1000`)**:
  - `FAN_CLASS_NOTIF` (fd-carrying events) returns `EPERM`.
  - `FAN_MARK_MOUNT` and `FAN_MARK_FILESYSTEM` return `EPERM` (`CAP_SYS_ADMIN` required).
  - `open_by_handle_at` returns `EPERM` (`CAP_DAC_READ_SEARCH` required), so `FAN_REPORT_FID` alone cannot resolve handles to paths unprivileged. `FAN_REPORT_DFID_NAME` works by pre-mapping directory handles via `name_to_handle_at` (which succeeds unprivileged) and joining with the event's filename.
- **Non-recursive & race window**: `FAN_MARK_INODE | FAN_EVENT_ON_CHILD` only watches **one directory level**; subdirectories must be walked and marked explicitly, and newly created subdirectories (`mkdir` during execution) are missed until marked.
- **Async & namespace limits**: No synchronous gate (`FAN_OPEN_PERM` requires `CAP_SYS_ADMIN`); events can be dropped on `FAN_Q_OVERFLOW`; and `pid` is reported as `0` when the opener runs inside `bwrap`'s unshared PID namespace.
- **FD-coverage gaps**: Observes `open` events on marked workspace directory inodes, not `mmap`/reads of pre-opened fds.

## 4. Production Wiring & Streamlined Recommendation (Post-`0c4dd54`)

`seccomp-unotify` is **dropped from the active recommendation/roadmap** (its C supervisor [seccomp_unotify_bench.c](file:///home/lucas/Desktop/front%20burner/repos/MANDALA_OS-wt-karma-effects/gate-lite/tools/seccomp_unotify_bench.c), [bench_streamlined_observers.py](file:///home/lucas/Desktop/front%20burner/repos/MANDALA_OS-wt-karma-effects/gate-lite/tools/bench_streamlined_observers.py), and [streamlined_observers.json](file:///home/lucas/Desktop/front%20burner/repos/MANDALA_OS-wt-karma-effects/gate-lite/evidence/bench-2026-12-29-breach-matrix/streamlined_observers.json) remain archived as reproducible evidence):

- **Why `seccomp-unotify` was dropped**:
  - **1000x `openat()` microbenchmark**: `none=4.97 ms` (`4.97 us/op`) vs `seccomp_c_continue=24.44 ms` (`+19.47 ms`, `~19.47 us/trap` kernel roundtrip floor, `6.74 us/trap` C supervisor).
  - **E2E `bwrap-landlock-v1` (`none=57.90 ms` p50)**: `fanotify_read_only=56.98 ms` (`-0.92 ms` p50) and `fanotify_rw_mkdir=54.73 ms` (`-3.17 ms` p50) meet H3 (`<10 ms`), whereas `seccomp_c_pre_bwrap_addfd=69.84 ms` (`+11.94 ms`), `seccomp_c_post_bwrap_continue=75.39 ms` (`+17.49 ms`), and `seccomp_c_post_bwrap_addfd=71.62 ms` (`+13.72 ms`) exceed H3 (only `seccomp_c_pre_bwrap_continue=59.88 ms`, `+1.98 ms`, passed H3, and it retains the `CONTINUE` memory-read TOCTOU).
  - **Yama `ptrace_scope=2` block**: `process_vm_readv` and `/proc/<pid>/mem` still fail with `EPERM` without `CAP_SYS_PTRACE`, so unprivileged `seccomp-unotify` cannot inspect path pointers on hardened hosts.

- **Active Observer Policy**:
  - **Zero-overhead default**: When `declared_effects` is omitted and `audit_read_set=False`, `read_set_observer` remains `"none"` (`0 ms` overhead).
  - **Auto-selected `fanotify-fid`**: When `declared_effects` is provided on `SandboxRunner` / `LandlockRunner` and `read_set_observer` is omitted, `Orchestrator.exec_` probes `fanotify_available(...)` and auto-selects `"fanotify-fid"`.
    - **Unavailable fallback**: Under `strict_assurance=True`, unavailability fails closed *before* spawning or burning the exec JTI (`PolicyError`, `rule="observer_unavailable"`, `target="read_set_observer"`). Under non-strict mode, it falls back to `"none"` with `observer_incomplete=True` and `incomplete_reasons=["fanotify_unavailable"]` (`verdict="INSUFFICIENT_EVIDENCE"`, `circuit_action="WARN"`), while workspace/tmpdir snapshot deltas still run.
  - **`ptrace-strace` (`strace -y`)**: Kept as opt-in high-assurance fallback (`+106.53 ms` p50 in E2E). Uses `strace -f -qq -y` so relative `openat`/`openat2` calls (`AT_FDCWD<...>`, `chdir`) resolve via the kernel-annotated `= fd</path>` suffix, with raw-byte octal/hex unescaping (`os.fsdecode`) and `<unfinished ...>`/`resumed` stitching.
  - **Per-run `tmpdir` B1 leak detection (`landlock-wm-v1`)**: For runners exposing a writable tmpdir (`sandbox_class == "landlock"` or custom `writable_tmpdir`), `gate-lite` isolates `$TMPDIR` per run and snapshots it, and attaches a non-recursive `FanotifyObserver("/tmp", walk_subdirs=False)` to catch direct `/tmp/*` writes bypassing `$TMPDIR` as `b1_undeclared_write` (`MISMATCH` / `CB_OPEN`).
  - **Privileged production / VPS tier**: Tetragon eBPF LSM (`CAP_BPF + CAP_PERFMON`) or microVM (`virtio-fs`) for synchronous/non-bypassable coverage.

## 5. End-to-End v2 Verification & Scale Numbers

Evidence JSON: [streamlined_e2e_v2.json](file:///home/lucas/Desktop/front%20burner/repos/MANDALA_OS-wt-karma-effects/gate-lite/evidence/bench-2026-12-29-breach-matrix/streamlined_e2e_v2.json)
Script: [bench_streamlined_e2e_v2.py](file:///home/lucas/Desktop/front%20burner/repos/MANDALA_OS-wt-karma-effects/gate-lite/tools/bench_streamlined_e2e_v2.py)

### Interleaved `Orchestrator.exec_` (`bwrap-landlock-v1`, warmup=1, rounds=11, relative `open('public.txt').read()`)

| Arm | p50 (ms) | p95 (ms) | Overhead p50 | Ratio | `read_set_count` | Verdict | `sha256` Parity |
| --- | ---: | ---: | ---: | ---: | ---: | --- | --- |
| `none` (baseline) | 57.22 | 84.48 | 0.00 ms | 1.00x | — | — | — |
| `auto_fanotify_effects` | 61.42 | 73.04 | **+4.20 ms** | 1.07x | 1 | `MATCH` | **yes** |
| `fanotify_fid_effects` | 60.83 | 161.43 | **+3.61 ms** | 1.06x | 1 | `MATCH` | **yes** |
| `ptrace_strace_y_effects` (`strace -y`) | 141.27 | 198.26 | +84.05 ms | 2.47x | 1 | `MATCH` | **yes** |

All three observed arms produced identical `read_set_sha256` (`sha256:2a33f30a2196b81ac2c1d931bae47c61ff19e693d71e6b01286e81591f778115`).

### Live Breach & Overlap Latency (`iters=5` each)

| Scenario | Runner | p50 (ms) | p95 (ms) | Verdict / Action / Debt | Key Detail |
| --- | --- | ---: | ---: | --- | --- |
| `b1_live_write` (`dirty.txt`) | `bwrap-landlock-v1` (`rw=True`) | 55.19 | 57.36 | `MISMATCH` / `CB_OPEN` / `3.0000` | `b1_undeclared_write` |
| `b1_mkdir_race` (`newdir/sneaky.txt`) | `bwrap-landlock-v1` (`rw=True`) | 56.26 | 58.09 | `MISMATCH` / `CB_OPEN` / `3.0000` | Snapshot delta caught write; `observer_incomplete=true` (`fanotify_new_dir_race`) |
| `b1_landlock_tmpdir_leak` (`$TMPDIR`) | `landlock-wm-v1` (`build-sandbox`) | 49.71 | 55.48 | `MISMATCH` / `CB_OPEN` / `3.0000` | Caught `/tmp/leak.txt` |
| `b1_landlock_tmpdir_leak` (direct `/tmp`) | `landlock-wm-v1` (`build-sandbox`) | 51.52 | 69.98 | `MISMATCH` / `CB_OPEN` / `3.0000` | Caught direct `/tmp/mandala-e2e-v2-leak-*.txt` |
| `b4_concurrent_overlap` (2× live) | `bwrap-landlock-v1` (`exclusive`) | 158.40 | 163.99 | `MISMATCH` / `WARN` / `1.0000` | Both receipts flagged `b4_concurrency_overlap` |

### Scale Test (100 files across 50 subdirs + `public.txt`, `marked_dirs=51`)

| Metric | Iters | p50 (ms) | p95 (ms) | Overhead p50 |
| --- | ---: | ---: | ---: | ---: |
| `FanotifyObserver(ws, walk_subdirs=True)` | 11 | 7.16 | 8.15 | — |
| `snapshot_workspace(ws)` (101 files) | 11 | 8.68 | 9.96 | — |
| `Orchestrator.exec_` (`none`) | 7 | 62.89 | 66.13 | baseline |
| `Orchestrator.exec_` (`auto_fanotify_effects`) | 7 | 98.95 | 118.40 | **+36.06 ms** (1.57x) |

Tree-walk marking and pre/post workspace snapshotting dominate overhead on larger workspaces (`+36.06 ms` at 101 files / 51 dirs, vs `+4.20 ms` on a single-directory workspace).

## 6. Repo-Scale Optimization & v3 Benchmark (1,501 Files / 133 Dirs)

Evidence JSON: [scaling_e2e_v3.json](file:///home/lucas/Desktop/front%20burner/repos/MANDALA_OS/gate-lite/evidence/bench-2026-12-29-breach-matrix/scaling_e2e_v3.json)
Script: [bench_scaling_e2e_v3.py](file:///home/lucas/Desktop/front%20burner/repos/MANDALA_OS/gate-lite/tools/bench_scaling_e2e_v3.py)

### Optimizations Implemented (Fail-Closed)
1. **`os.scandir` iterative traversal** in `FanotifyObserver._mark_tree()` and `snapshot_workspace()`:
   - Eliminates `os.walk` + per-file `Path()` / `lstat()` / `relative_to()` / `resolve()` overhead.
   - Preserves symlink safety via `follow_symlinks=False` (`entry.is_dir(follow_symlinks=False)` and `entry.stat(follow_symlinks=False)`), preventing symlink directory loops or outside-workspace traversal.
2. **Post-exec `snapshot_workspace` skip when `fanotify-fid` is complete** in `Orchestrator.exec_`:
   - Skips the redundant post-exec `snapshot_workspace(ws_dir)` only when `result.read_set_observer == "fanotify-fid"`, `not result.observer_incomplete`, and `not result.incomplete_reasons` (`overflow=False` and `new_dir_race=False`).
   - Keeps `before_snap` and ALWAYS runs `after_snap` + `diff_workspace_snapshots` on `fanotify_overflow`, `fanotify_new_dir_race`, `observer_incomplete=True`, observer fallback to `"none"`, `ptrace-strace`, or non-fanotify runners.
3. **Sequential observer reuse evaluation (`FanotifyObserver.reset_for_next_run()`)**:
   - Implemented `FanotifyObserver.reset_for_next_run()` (`0.0026 ms` p50 on 133 dirs): drains any inter-run events, clears `_read_rels`/`_write_rels`/`events_count`/`new_dir_race`, and **fails closed** (`returns False`) if `fd < 0` or `overflow` occurred before or during inter-run draining.
   - **Why `Orchestrator` keeps per-run `FanotifyObserver` by default for RW mounts**: `Orchestrator` has no `close()` lifecycle method, so caching open `fanotify` fds per slot would retain `RLIMIT_NOFILE` fds and `fs.fanotify.max_user_marks` watches on un-terminated slots, while saving `0 ms` on single-exec slots and only `~8 ms` on multi-exec slots after `os.scandir`. Long-lived worker loops with explicit observer lifecycles can call `reset_for_next_run()` directly (and Wave C below adds bounded LRU `FanotifyObserverCache(max_entries=16)` strictly for `rw=False` RO mounts).

### Before vs. After Latency (p50 ms)

| Scale Tier | Metric | Before | After | Speedup / Delta |
| --- | --- | ---: | ---: | ---: |
| **101 files / 51 dirs** | `FanotifyObserver(walk_subdirs=True)` | 7.16 ms | **2.64 ms** | 2.71x faster |
| **101 files / 51 dirs** | `snapshot_workspace(ws)` | 8.68 ms | **1.27 ms** | 6.83x faster |
| **101 files / 51 dirs** | `Orchestrator.exec_` overhead (`auto_fanotify` vs `none`) | +36.06 ms (1.57x) | **-6.12 ms (0.92x)** | Within noise floor |
| **1,501 files / 133 dirs** | `FanotifyObserver(walk_subdirs=True)` | 19.31 ms | **8.13 ms** | 2.38x faster |
| **1,501 files / 133 dirs** | `FanotifyObserver.reset_for_next_run()` | — | **0.0026 ms** | Inter-run drain + reset |
| **1,501 files / 133 dirs** | `snapshot_workspace(ws)` | 110.64 ms | **10.64 ms** | **10.40x faster** |
| **1,501 files / 133 dirs** | `Orchestrator.exec_` overhead (`auto_fanotify` vs `none`) | +315.22 ms (5.27x) | **+26.83 ms (1.52x)** | **11.75x less overhead** |

## 7. Wave C Scale Optimization (`100 / 500 / 1000` Files)

Evidence JSON: [scale_opt_100_500_1000.json](file:///home/lucas/Desktop/front%20burner/repos/MANDALA_OS/gate-lite/evidence/bench-2026-12-30-wave-c/scale_opt_100_500_1000.json)
Script: [bench_wave_c_scale.py](file:///home/lucas/Desktop/front%20burner/repos/MANDALA_OS/gate-lite/tools/bench_wave_c_scale.py)

Changes in `gate_lite/fanotify_observer.py` & `gate_lite/orchestrator.py`:
- Extended `os.scandir` snapshots to `(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)` metadata tuples (detects remounts via `st_dev` and `utime`-forged tampering via kernel-managed `st_ctime_ns`).
- Added `snapshot_workspace_verified()` metadata fast-path before SHA-256 (skips byte hashing when all 5 metadata fields match).
- Reused a single pre-allocated `ctypes` `file_handle` buffer across `_mark_tree` (eliminating repeated `resolve()` and allocations).
- Added fail-closed bounded LRU `FanotifyObserverCache(max_entries=16)` for reused RO (`rw=False`) mounts (pre-run idle drain check + per-dir `(st_dev, st_ino, st_mtime_ns, st_ctime_ns)` check; invalidates on any write, dir mutation, or overflow).

| Scale (`files/dirs`) | `snapshot_workspace` (p50) | `verified` warm vs cold SHA-256 | `FanotifyObserver` cold -> cached RO | E2E Overhead (cold) | E2E Overhead (cached RO) | H3 (`<10 ms`) |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `101f / 51d` | `1.63 ms` (was `8.68 ms`) | `1.95 ms` vs `10.52 ms` | `2.51 ms` -> `0.58 ms` (was `7.16 ms`) | `+15.49 ms` (was `+36.06 ms`) | **`+6.31 ms`** | **PASS** (cached RO) |
| `501f / 251d` | `7.63 ms` | `8.69 ms` vs `39.20 ms` | `11.50 ms` -> `2.47 ms` | `+59.24 ms` | `+23.86 ms` | FAIL (>10 ms) |
| `1001f / 501d` | `20.19 ms` | `20.65 ms` vs `130.19 ms` | `30.04 ms` -> `6.52 ms` | `+103.51 ms` | `+33.77 ms` | FAIL (>10 ms) |

Cache hit rate was `7/7` (`invalidations=0`) at every scale tier. At `>=500` files, pre/post workspace tree scanning (`2x snapshot_workspace`) plus cold `fanotify_mark`/`name_to_handle_at` dominate; for privileged VPS deployments at that scale, use the `ebpf-tetragon` contract (`docs/ebpf_tetragon_observer_contract.md`).
