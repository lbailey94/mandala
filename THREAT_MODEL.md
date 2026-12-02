# Mandala OS — Threat Model, Deployment Split & M1–M10 Verification Matrix

> **Claim Discipline:** Every containment guarantee below is tied to a specific execution profile, host capability, and reproducible test command. Where a deployment host lacks hardware virtualization (`/dev/kvm`), we state the exact fallback tier (`gate-lite`) rather than overclaiming KVM isolation.
> See also: [`MANDALAOS_SOVEREIGN/docs/THREAT_MODEL.md`](MANDALAOS_SOVEREIGN/docs/THREAT_MODEL.md) and [`SECURITY.md`](SECURITY.md).

---

## 1. Execution Tiers & Honest Bare-Metal vs. VPS Disclosure

Mandala operates as a **two-tier sovereign containment split** driven by real hardware capabilities:

| Property | Bare-Metal `gate-hard` (`microvm-fc`) | Cloud VPS `gate-lite` (`bwrap-landlock-v1` / `bwrap-egress-v1`) |
| :--- | :--- | :--- |
| **Verified Host** | `T4800-S` (Ubuntu 24.04, bare-metal `/dev/kvm` RW) | `v2202609424738526672` (`ssh whitemagic`, Debian 13 `6.12.118+deb13-amd64`) |
| **Hardware Virtualization** | **Present** — Firecracker `v1.15.1` KVM (`Linux 6.1.155+` guest kernel) | **Absent** — AMD EPYC-Genoa KVM guest without nested `svm`; `/dev/kvm` does not exist |
| **Kernel Isolation Boundary** | Dedicated guest kernel per microVM + seccomp + zero NIC | Shared host Linux `6.12` kernel + `bwrap` namespaces (`--unshare-all`) + Landlock ABI 8 (`wm-sandbox`) |
| **Control & Workspace I/O** | Native `AF_VSOCK` binary framing (port `5252`, `ttyS0` fallback) + per-restore `OP_SEED_RNG` (`RNDADDENTROPY` + `RNDRESEEDCRNG`) & `OP_SET_TIME` (`clock_settime(CLOCK_REALTIME)`) + `virtio-blk` ext4 (`MS_RDONLY`/`RW`) + shared RO `toolchain.ext4` (`/usr`, `EROFS`, `python3` + `git` + `git-remote-https` + `curl` + `ca-certificates.crt`) | Host bind mounts (`--ro-bind`/`--bind`) + Landlock path allowlists |
| **Egress Enforcement** | **Zero NIC** (`lo` only); host-side `AF_VSOCK` proxy (`port 5253` -> `vsock.sock_5253`, `enforcer="vsock-proxy-allowlist"`) + on-demand in-guest `127.0.0.1:8080 -> AF_VSOCK:5253` `HTTP_PROXY`/`HTTPS_PROXY` shim (`OP_EGRESS_PROXY_ON`) with DNS pinning & allow/deny CPR receipts | `--unshare-all` (no raw net); host-side Unix socket proxy (`/run/mandala-egress.sock`, `enforcer="unix-proxy-allowlist"`) with DNS pinning & allow/deny CPR receipts |
| **Receipt & Billing Verification** | Dual-kernel CPR `0.5.3` (Python `continuity-receipt==0.5.0` + independent Rust `continuity-receipt-verify`) | Identical dual-kernel CPR `0.5.3` (Python + Rust `continuity-receipt-verify`) + 24/7 billing mirror |
| **72h Soak Schedule** | `mandala-kvm-soak.timer` (10 cycles / 10 min, **Lakshmi-throttled**: auto-skips outside `optimal` regime) | `mandala-vps-soak.timer` (10 cycles / 10 min, 24/7) + `mandala-billing-mirror.timer` (every 15 min) |
| **Untrusted Code Policy** | Default isolation for untrusted/external repos (`wm-army-daemon --untrusted-isolation kvm` + Kekkai-Trinity pre-screen) | Used for continuous 24/7 `gate-lite` churn soak, egress policy verification, and signed billing reconciliation |

### What Each Tier Contains (and Does Not Contain)
- **`microvm-fc` (Bare Metal)** contains malicious userland code, guest kernel exploits, arbitrary syscall probes, raw-socket/DNS exfiltration attempts (zero guest NIC), read-only toolchain tampering (`EROFS`), runaway CPU/wall loops (`killed_by="wall"`), and cross-tenant memory/workspace leakage. It does **not** eliminate host hypervisor/VMM zero-days or physical side-channels beyond pinned `cpuset` + `smt_isolated` posture.
- **`gate-lite` (VPS)** contains filesystem traversal outside declared mounts (Landlock ABI 8 + `bwrap` mount namespace), PID/IPC/UTS/network namespace escape, unauthorized egress destinations (enforced by host-side `mandala-egress-proxy.py` with DNS pinning and global-unicast checks), and receipt/billing tampering. Because it shares the host Linux `6.12` kernel, it does **not** contain host Linux kernel privilege-escalation CVEs — untrusted arbitrary code requiring a separate kernel boundary must be routed to bare-metal `microvm-fc` (`--require-kvm`).

---

## 2. Complete M1–M10 Live Verification & Evidence Matrix

All evidence below was verified against signed, dual-verified (Python + independent Rust `continuity-receipt-verify`) CPR `0.5.3` receipt bundles:

| Milestone | Scope & Enforcement Invariant | Target Tier | Verified Live Result | Evidence / Test Reference |
| :--- | :--- | :--- | :--- | :--- |
| **M1** | Snapshot integrity & pinned dependency fail-closed verification (`firecracker`, `jq`, `mandala-sandbox-firecracker`, `mandala-fc-api-exec.py`, `mandala-vsock-egress-proxy.py`, 4 snapshot artifacts) | Bare Metal KVM | **PASS** — Tamper on any binary, sidecar, or snapshot artifact fails closed with `RunnerProfileError` | `gate-lite/tests/test_firecracker_m1_m8.py`, `test_cli_c2_and_live_firecracker.py` |
| **M2** | Native `AF_VSOCK` binary transport (`port 5252`) + automatic `ttyS0` fallback | Bare Metal KVM | **PASS** — 64 KiB stdout: `108.94 ms` (`vsock`) vs `9,549.40 ms` (`ttyS0`, **87.7×** faster; **406.7×** I/O); 1 MiB stdout in `249.06 ms` | `gate-lite/runners/firecracker-snap-v1/mandala-guest-init.c`, `mandala-fc-api-exec.py` |
| **M3** | Stateful workspace transport (`virtio-blk` ext4 & `AF_VSOCK` direct) with RO/RW semantics | Bare Metal KVM | **PASS** — 64 KiB RW workspace: `162.93 ms` (`vsock`) vs `25,713.87 ms` (`ttyS0`, **157.8×**); 4 MiB `virtio-blk` in `132 ms`; RO blocks writes | `gate-lite/tests/test_firecracker_m1_m8.py` |
| **M4** | Shared read-only `toolchain.ext4` (`/dev/vdc -> /usr`, `MS_RDONLY \| MS_NOATIME`) | Bare Metal KVM | **PASS** — `python3 3.12.3` + `git 2.43.0` (`git-remote-https`) + `curl 8.5.0` + `ca-certificates.crt` (`/etc/ssl/certs/ca-certificates.crt`, `SSL_CERT_FILE`/`CURL_CA_BUNDLE`/`GIT_SSL_CAINFO`) verified in-guest; `touch /usr/pwn` rejected with `EROFS`; digest committed in `vm_image.toolchain_ro_sha256` | `gate-lite/tools/build_and_bench_firecracker.py`, `test_firecracker_m1_m8.py`, `test_vsock_egress_and_billing_cli.py` |
| **M5** | Zero-NIC network isolation + host-side `AF_VSOCK` (`port 5253`) allowlist egress proxy + on-demand in-guest `HTTP_PROXY` loopback shim + snapshot UTC clock sync (`OP_SET_TIME`) | Bare Metal KVM | **PASS** — Zero guest NICs (`lo` only); `127.0.0.1:8080 -> AF_VSOCK:5253` shim + `OP_SET_TIME` (`0x0a`, `clock_settime(CLOCK_REALTIME)`) enable unmodified TLS `curl` (`339.9 ms` `api.github.com`), `git ls-remote`/`clone` (`431.4 ms` `github.com`), `urllib` (`239.4 ms`), and `wget` over `CONNECT` with exact `bytes_out`/`bytes_in`, deny unapproved hosts (`403 Forbidden`), fail closed on empty allowlist (exit `64`), and log every decision into dual-verified CPR `0.5.3` (`enforcer="vsock-proxy-allowlist"`) | `gate-lite/tools/mandala-vsock-egress-proxy.py`, `mandala-guest-init.c`, `tests/test_vsock_egress_and_billing_cli.py` |
| **M6** | Wall-clock runaway termination & clean microVM reaping | Bare Metal KVM | **PASS** — Runaway loop SIGKILLed with `killed_by="wall"`, exit `137`, zero orphan `firecracker` PIDs | `gate-lite/tests/test_firecracker_m1_m8.py` |
| **M7** | Preflight fail-closed gating (`--require-kvm`, `--kekkai-trinity`, Sangha Occupied-Sign leases, Lakshmi homeostat) | Bare Metal KVM + War Room | **PASS** — `mandala-ctl preflight --require-kvm --kekkai-trinity` and `wm-army-daemon --untrusted-isolation kvm` automatically route untrusted/external repos through Kekkai-Trinity + KVM | `gate-lite/gate_lite/ctl.py`, `whitemagic-agy-kit/tools/wm-fleet/src/army.rs` |
| **M8** | Multi-VM concurrency, cross-tenant isolation & snapshot-clone CRNG reseeding (`X-Synthesis #066`) | Bare Metal KVM | **PASS** — `N=8` concurrent microVMs in `279.89 ms` wall; `N=16` concurrent microVMs in `366.35 ms` wall; zero cross-slot contamination; `OP_SEED_RNG` (`0x08`, `RNDADDENTROPY` + `RNDRESEEDCRNG`) verified across `N=6` concurrent clones + `ttyS0` fallback producing distinct `/dev/urandom` & `getrandom(2)` streams | `gate-lite/tests/test_firecracker_m1_m8.py`, `tests/test_vsock_egress_and_billing_cli.py` |
| **M9** | End-to-end dual-verified receipt-chain billing reconstruction, per-tenant attribution & cumulative `spend_cap` hardening | Bare Metal KVM + VPS | **PASS** — `gate_lite/billing.py` + `mandala-ctl billing --receipts-dir ... --require-rust` extracts `tenant_id`, `agent_did`, and `spend_cap` from `session.pass.created`, enforces delivery-bound settlement, cumulative multi-settlement `spend_cap`, tamper fail-closed, per-tenant `tenant_totals`, and deterministic `statement_sha256`; VPS mirror matches soak SHA-256 byte-for-byte | `gate-lite/gate_lite/billing.py`, `tests/test_firecracker_m9_m10.py`, `tests/test_vsock_egress_and_billing_cli.py` |
| **M10** | High-churn endurance soak & zero host drift (`shm`, `tmp`, orphan PIDs, FD delta, snapshot immutability) | Bare Metal KVM + VPS 24/7 | **PASS** — **Bare-metal KVM:** 100/100 cycles (4 workers) in `12.27 s` (`8.15/s`, `p50=423.10 ms`, Q1 `426.62` -> Q4 `354.76 ms`, `100/100` dual-verified, `$20.00` exact, `zero_host_drift=true`, `shm=0`, `tmp=0`, `orphan_pids=0`, `fd_delta=0`) + 72h Lakshmi-throttled timer active (`mandala-kvm-soak.timer`). **VPS `gate-lite`:** 10/10 live `bwrap-landlock-v1` + `bwrap-egress-v1` cycles (`p50=355.01 ms`, `10/10` dual-verified, `zero_host_drift=true`) + 72h 24/7 timers active (`mandala-vps-soak.timer`, `mandala-billing-mirror.timer`) | `gate-lite/evidence/bench-2026-12-02-m9-m10-billing-soak/soak_100cycles.json`, `tools/soak_firecracker_m10.py`, `tools/soak_gatelite_vps.py` |

---

## 3. Known Gaps & Honest Caveats (Disclosed, Not Hidden)

1. **Snapshot Clone Entropy / `vmgenid` (X-Synthesis `#066`) — CLOSED:**
   Every restored Firecracker microVM now receives 64 bytes of fresh host CSPRNG entropy (`os.urandom(64)`) over `OP_SEED_RNG` (`0x08` on `AF_VSOCK:5252`, plus `MANDALA_SEED_RNG` on `ttyS0` fallback) **before** `OP_EXEC`. `mandala-guest-init` injects the seed into `/dev/urandom` via `ioctl(RNDADDENTROPY)` and forces synchronous Linux 6.x ChaCha20 key rotation via `ioctl(RNDRESEEDCRNG)`, wiping the stack buffer immediately afterward. Live verification (`test_live_kvm_snapshot_clone_entropy_reseed_distinct_across_concurrent_clones`) confirms `N=6` concurrent clones restored from the same `mem.snap` produce pairwise distinct `/dev/urandom` and `getrandom(2)` streams. CPR `0.5.3` Ed25519 signing and spend-cap enforcement remain host-only (`Orchestrator`).
2. **Cloud VPS `/dev/kvm` Unavailability:**
   The current 24/7 VPS (`v2202609424738526672`) runs on an AMD EPYC-Genoa host without nested `svm` exposed to the guest. Firecracker KVM workloads therefore remain pinned to bare metal (`T4800-S`), while the VPS executes `gate-lite` (`bwrap-landlock-v1` + `bwrap-egress-v1`) soak verification and dual-kernel CPR billing reconciliation.
3. **Egress Proxy Protocol Scope:**
   Both `mandala-egress-proxy.py` (Unix socket) and `mandala-vsock-egress-proxy.py` (`AF_VSOCK:5253`) enforce TCP HTTP/1.1 + `CONNECT` allowlists with host-side DNS pinning (global-unicast-only for hostnames; explicit IP literal required for private/loopback). Arbitrary UDP/ICMP and non-HTTP raw protocols are intentionally refused by design.
4. **72-Hour Soak Completion Status:**
   Both rolling 72h soak timers (`mandala-kvm-soak.timer` on bare metal and `mandala-vps-soak.timer` + `mandala-billing-mirror.timer` on VPS) are deployed, enabled, and live-verified on initial batches; full 72h cumulative soak totals accrue automatically into `~/.local/state/mandala/soak_m10_72h.json` (bare metal) and `~/.local/state/mandala/vps_soak_72h.json` (VPS).

---

## 4. Reproducible Verification Commands

```bash
# 1. Full unit + live KVM test suite (bare metal)
cd gate-lite
.venv/bin/python -m pytest -q

# 2. Bare-metal M10 KVM soak + M9 dual-verified billing reconciliation
.venv/bin/python tools/soak_firecracker_m10.py --iterations 10 --concurrency 2 \
  --save-receipts-dir ~/.local/state/mandala/soak_m10_receipts

# 3. Independent CLI billing statement reconstruction (Python + Rust CPR 0.5.3)
mandala-ctl billing --receipts-dir ~/.local/state/mandala/soak_m10_receipts --require-rust --summary-only

# 4. Combined bare-metal + VPS 72h soak & billing mirror status (JSON or Markdown)
mandala-ctl soak-status --vps-ssh whitemagic --markdown

# 5. CI-enforced PROVENANCE.json <-> orchestrator.py <-> disk SHA-256 parity
cd gate-lite && .venv/bin/python -m unittest tests.test_provenance_parity -v
```
