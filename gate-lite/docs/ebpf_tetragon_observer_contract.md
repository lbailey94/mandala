# Privileged VPS / Production Tier: `ebpf-tetragon` & `virtio-fs` Observer Contract

> **Scope:** Read-only design & contract note (Wave C, `NO_PUSH=1`, `NO_SEND=1`, `RED_LANE=HOLD`). No production hosts, daemons, or VPS configs were mutated.  
> **Framing:** Deterministic systems security engineering only.

## 1. Why a Privileged Tier Exists (Gaps Closed vs. `fanotify-fid`)

| Property | Unprivileged `fanotify-fid` | `ebpf-tetragon` (VPS / Host Root) | `virtio-fs` (`microvm-fc` VMM) |
| --- | --- | --- | --- |
| Required privilege | `uid=1000` (`CapEff=0`) | `CAP_BPF + CAP_PERFMON` (+ BTF) | Host VMM process (guest isolated) |
| `kernel.yama.ptrace_scope=2` | **OK** (no ptrace) | **OK** (no ptrace) | **OK** (VM boundary) |
| New-subdir `mkdir` race | **Gap** (`FAN_MARK_INODE` non-recursive; flagged `fanotify_new_dir_race`) | **Closed** (VFS/LSM hooks fire on every inode globally) | **Closed** (every FUSE/virtio-fs op traverses host `virtiofsd`) |
| Async queue overflow | **Gap** (`FAN_Q_OVERFLOW` possible) | **Mitigated** (per-CPU ringbuf + `lost_events` -> fail-closed `observer_incomplete`) | **Closed** (synchronous RPC in host daemon) |
| Synchronous block / deny | No (`FAN_CLASS_NOTIF` `EPERM`) | Optional (`Override(-EPERM)` / `Sigkill` in enforcing tier) | Yes (host daemon policy gate) |
| Unshared PID namespace | `pid=0` | Real host `pid` + stable `exec_id` | Guest VM scoped per slot |
| `T4800-S` unprivileged dev | **Ready** | Unavailable (`unprivileged_bpf_disabled=2`) | Unavailable without KVM/rootfs |

## 2. Reusable Existing Artifacts

This repo already ships the Tetragon observe leg for Yama v0:
- Runbook: `MANDALAOS_SOVEREIGN/docs/S4_TETRAGON_RUNBOOK.md` (Tetragon v1.7.1, `--btf /sys/kernel/btf/vmlinux`, `0.03% CPU / 66 MB` in-guest).
- Policies: `MANDALAOS_SOVEREIGN/scripts/tetragon/observe-etc-shadow.yaml`, `observe-tier0-kekkai.yaml`.
- Real fixture: `MANDALAOS_SOVEREIGN/scripts/fixtures/tetragon-shadow-sample.jsonl`.
- Wave C policy template: `gate-lite/tools/tetragon/observe-mandala-effects.yaml` (strictly observe-only, validated by `validate_tracing_policy_yaml`).

## 3. `ObservedEffects` Adapter Contract (`gate_lite/tetragon_observer.py`)

- **Input**: `tetra getevents -o json` JSONL lines filtered by `allowed_exec_ids` or `allowed_pids` (host-side only; child stdout/logs are never trusted).
- **Hooks mapped**:
  - `security_file_open` -> `read_paths` (or `write_paths` if `MAY_WRITE|MAY_APPEND|O_WRONLY|O_RDWR|O_CREAT|O_TRUNC`), plus `outside_read_paths` for sensitive prefixes (`/etc/shadow`, `/.ssh/`, `/.aws/`).
  - `security_inode_create`, `security_inode_mkdir`, `security_inode_unlink`, `security_inode_rename` -> `write_paths` (closes `mkdir`-race).
  - `tcp_connect` / `udp_sendmsg` -> `egress_events` (`destination`, `bytes`, `allowed`, `enforcer="ebpf-tetragon"`, `enforced`).
- **Fail-closed semantics**:
  - Any `lost_events > 0` or JSON parse error sets `observer_incomplete=True` with `incomplete_reasons` (`tetragon_lost_events` / `tetragon_parse_error`).
  - Under `strict_assurance=True`, `verify_effects()` maps `observer_incomplete=True` to `b5_insufficient_evidence_strict` (`debt=3.0000`, `circuit_action="CB_OPEN"`).
  - `build_unavailable_observed_effects(reason=...)` fails closed when BTF/daemon/`CAP_BPF` is absent.
- **Observe-only vs. enforcing policy boundary**:
  - `validate_tracing_policy_yaml(..., observe_only=True)` rejects `Override`, `Sigkill`, and `Signal` actions so Tier-0/Wave C shadow deployments remain strictly non-blocking.
  - Enforcing VPS policies (separate `RED_LANE` operator approval) may attach `Override` (`-EPERM`) on `security_file_open`/`security_inode_create` for `pure=True` sandboxes.

## 4. `virtio-fs` Alternative (MicroVM Tier)

For `microvm-fc` (Firecracker/QEMU), a host-side `virtiofsd` interceptor provides synchronous, zero-ringbuf-loss read/write mediation without loading guest eBPF programs or relying on guest kernel integrity. Tradeoff: requires KVM + microVM boot overhead and does not cover host-namespace processes; keep `ebpf-tetragon` for container/bwrap VPS hosts and `virtio-fs` for untrusted microVM workloads.

## 5. Honest Limits & Rollout Gate

- `ebpf-tetragon` requires root / `CAP_BPF + CAP_PERFMON` and `/sys/kernel/btf/vmlinux`; it cannot run unprivileged on `T4800-S` (`unprivileged_bpf_disabled=2`).
- `mmap` of pre-opened parent fds and `io_uring` async ops require additional hook coverage before claiming complete byte-level dataflow observation.
- Live VPS installation and enforcing policy rollout are **RED_LANE=HOLD** (operator approval required). Local Wave C verification is strictly unprivileged mock/contract tests.
