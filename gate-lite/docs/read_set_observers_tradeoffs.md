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

## 4. Recommendation

- **Default**: Keep `read_set_observer=none` (`0 ms` overhead).
- **Unprivileged low-overhead (`<10 ms`) & `ptrace_scope=2` compatible**: `fanotify` (`FAN_REPORT_DFID_NAME` + `FAN_MARK_INODE` tree-walk, `+3.31 ms` p50), explicitly documenting its async/non-recursive/new-subdir-race boundary.
- **High-assurance unprivileged (`ptrace_scope <= 1`)**: Keep `ptrace-strace` (`--audit-read-set`, `+83.32 ms` p50) as opt-in; use `seccomp-unotify` (`ADDFD`) only if a compiled supervisor + `ptrace_scope <= 1` (or cooperative shared-mem path passing) is acceptable.
- **Privileged production / VPS tier**: Tetragon eBPF LSM (`CAP_BPF + CAP_PERFMON`) or microVM (`virtio-fs`) for synchronous/non-bypassable coverage without `ptrace_scope` or `FAN_MARK_INODE` limits.
