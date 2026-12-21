# Mandala: governed agent execution and local observability

Mandala combines gate-lite execution profiles, Sovereign Linux/NixOS wrappers,
and the Lakshmi telemetry monitor. These are separately exercised components;
this repository is not a production or complete-system security qualification.

## Profiles and boundaries

| Component/profile | What it does | Authority and limits |
|---|---|---|
| Gate-lite `pre_command` + Capability VFS | Evaluates command plans (`program`, `args`, shell scripts) fail-closed before spawning (`182 µs` allow / `227 µs` cred deny); strips VFS `host_handle` from public tokens/receipts | Pre-spawn policy gate (`0` processes spawned on denial) emitting `PEB-23` `ScopeConfinement` trace steps; complements rather than replaces kernel containment. Supports `strict` side-channel probe & covert public-scratchpad egress blocks. |
| Gate-lite `landlock-wm-direct-v1` / `landlock-wm-v1` | Invokes compiled Rust `wm-sandbox` (Linux Landlock ABI 8 + `PR_SET_NO_NEW_PRIVS` + zero-egress TCP/IPC scope) directly (`2.49 ms` raw / `16.53 ms` gated; `1.14 ms/exec` 10-way burst) or via shell wrapper | Standalone `wm-sandbox` grants `/tmp` read-write as process scratch; use `bwrap-landlock-v1` when private `tmpfs /tmp` and strict read-only `/tmp`-backed workspaces are required. |
| Gate-lite baseline `bwrap-v1` | Validates task envelopes and launches Bubblewrap user/mount/net/PID namespaces (`21.30 ms` raw / `29.16 ms` gated) | `net:false` creates an unshared network namespace; `net:true` shares the host network. Individual destination declarations are not enforced in this profile. |
| Gate-lite `bwrap-landlock-v1` | Layers outer Bubblewrap namespaces (`--unshare-all`, private `--tmpfs /tmp`, fresh `--proc /proc`) around inner Rust `wm-sandbox` Landlock ABI 8 (`23.93 ms` raw / `37.69 ms` gated; `10.07 ms/exec` 10-way burst) | Verified live on Linux `7.0.0-43` (ABI 8) with all 5 confinement checks blocked + CPR `0.5` `TRUSTED`; shared-kernel defense-in-depth (not hypervisor isolation). |
| Gate-lite `bwrap-egress-v1` | Keeps the child network namespace isolated and mediates HTTP/CONNECT via a byte-pinned host Unix-socket proxy (`39.65 ms` gated) | Allowlisted DNS names are resolved once on first use for the invocation and pinned to global unicast IPs; mixed/private/loopback answers refuse. An explicitly declared IP literal may grant a private/local destination. HTTP paths, TLS content, UDP and application behavior are not an application firewall. |
| Gate-lite `firecracker-snap-v1` (live KVM) | `FirecrackerSnapRunner` (`microvm-fc`) pins reviewed `firecracker` (`1.15.1`) binary + 4 VM snapshot artifacts (`kernel.bin`, `rootfs.ext4`, `mem.snap`, `vmstate.snap`) + `mandala-fc-api-exec.py` sidecar + optional `cpuset`/SMT-isolation posture; restores via `PUT /snapshot/load` and executes arbitrary argv via static C `mandala-guest-init` `execvp` over `ttyS0` (zero shell) | Verified live on `/dev/kvm` (`153.09 ms` p50 / `121.80 ms` min inside `Orchestrator`; `169.33 ms` p50 with Python+Rust `0.5.3` dual-verified CPR `0.5`); fails closed (`unqualified`) if binary, sidecar, or any snapshot digest mismatches. |
| Gate-lite `podman-v1` & `mandala-dialout-worker.py` | Rootless Podman candidate runner + OpenComputer-inspired outbound-only dial-out worker (zero listening sockets) with optional Ed25519 `DelegationProof` enforcement (`--trusted-root`) and dual Python+Rust CPR verification (`--rust-verifier`) | Dial-out worker polls upstream boards/feeds outbound and posts compact CPR pointer summaries; byte-pinned under auxiliary-service integrity checks. |
| Gate-lite IndraNet v2 & Vishnu Rebirth (`delegation.py`, `dual_verify.py`, `sangha_bridge.py`, `indranet_bridge.py`, `auto_rollback`) | 3-hop Ed25519 capability attenuation (`DIR-02`), dual-kernel Python+Rust CPR `0.5` verification (fail-closed `DISAGREEMENT`), Sangha Occupied-Sign → VFS/Landlock compiler, live HTTP A2A bridge (`41.73 ms` p50), and opt-in `git`-snapshot `Metsu` quarantine + workspace auto-rollback | See [INDRANET_V2_AGENTMESH_BRIDGE.md](design/INDRANET_V2_AGENTMESH_BRIDGE.md); dual verification requires an independent compiled Rust `continuity-receipt-verify` binary to assert `dual_verified: true`. |
| Gate-lite `mandala-ctl` CLI-First C2 & Lakshmi Homeostat (`homeostat.py`, `ctl.py`) | Machine-automatable JSON CLI plane (`homeostat`, `shell`, `gate-check`, `verify-dual`, `sangha-compile`, `delegate {mint,extend,verify}`, `exec --auto-runner --homeostat --auto-rollback`) wired to read-only Lakshmi telemetry (`mandala.homeostat.v1`, `WM_ACTUATION=0` kill switch) | Classifies `optimal`/`conserve`/`critical`/`unknown` regimes into runner/concurrency/Kekkai budgets; refuses execution fail-closed if the selected runner is absent or unqualified unless `--demo` is explicitly passed. |
| Gate-lite `trace_guard` (`PEB-23`) | Evaluates deterministic property invariants (`ScopeConfinement`, `AntiThrashLoop`, `ContextAnxietyGuard`, `EvidenceBeforeClaim`, `BudgetMonotonicity`) and shrinks failing traces via `ddmin` (`0.200 ms`) | `mandala-ctl exec --trace <file>` binds `trace_guard` verdicts, `trace_sha256`, and `replay_sha256` into `task.execution` receipts as signed evidence; it does not enforce runtime syscalls. |
| Sovereign wrapper (`MANDALAOS_SOVEREIGN`) | Declarative NixOS 26.05 workstation/VM (`mandala-sovereign`, `mandala-vm`, `mandala-arm-appliance`) with explicit filesystem bindings and optional network sharing | KVM VM boot and 13/13 in-guest sandbox matrix verified on pinned Gen2 `v9.2.9`; Gen3 `wm3`/`wm-sandbox` and `microvm.nix` `gate-hard` module scaffolds are staged separately without disturbing the verified VM pin. |
| Lakshmi & Gnosis Portal (`gnosis.portal.v1`) | Reads local mirrors, MCP telemetry, `gate-lite` runner/receipt telemetry, and installed Kekkai organ status; serves read-only `/api/gnosis` and `/mandala` living view | Actuation is notify-only (`WM_ACTUATION=0` kill switch). Missing or stale feeds are explicitly disclosed as `feed_ok: false` / `stale: true`, never fabricated zeros. |
| Continuity receipts (`continuity-receipt/0.5`) | Signs declared task/lifecycle bytes for offline consumer checks (`10.45 ms` full pass→exec→terminate→verify lifecycle) | Signatures bind bytes, not truth, completeness, physical execution, payment finality or SCITT registration. Independent witness custody and consumer policy are separate. |

The receipt producer uses the pinned `continuity-receipt==0.5.0` dependency
(DEC-20: deliberately pinned as the minimum 0.5 baseline; bundles emitted under
`0.5.0` are verified `TRUSTED` across `0.5.0`, `0.5.2`, `0.5.4`, the Rust `0.5.2`
verifier, and the hosted verifier).
The separate [curated public snapshot](https://github.com/lbailey94/mandalaos-gate-lite)
has its own review/release scope; it is not a mirror of this combined tree.

### Landlock & Bubblewrap Layering (`MAN-06`)

Mandala supports both standalone and stacked containment profiles, respecting Linux kernel ordering rules:
1. **Direct Rust Landlock (`landlock-wm-direct-v1` / `landlock-wm-v1`)**: Invokes `wm-sandbox` (Landlock ABI v1–v8 + `PR_SET_NO_NEW_PRIVS` + zero-egress TCP/IPC scope) at `2.49 ms` raw / `16.53 ms` gated. Because `bwrap` cannot create new user/mount namespaces *after* a restrictive Landlock domain is active, services already running inside a Landlock domain (such as `MANDALAOS_SOVEREIGN`'s `whitemagic-daemon`) use pure Landlock (`landrun-sandbox` / `wm-sandbox`).
2. **Portable Bubblewrap (`bwrap-v1` / `bwrap-egress-v1`)**: Unprivileged user/PID/net namespace isolation via `/usr/bin/bwrap` with `--proc /proc` (fresh procfs mount required inside the unshared PID namespace so host `/proc` PIDs/environ are never exposed; hosts or containers that deny fresh `proc` mounts cannot substitute `--ro-bind /proc /proc` without weakening PID isolation — `DEC-19` / `MAN-02`).
3. **Stacked Bubblewrap + Landlock (`bwrap-landlock-v1`)**: Enters outer `bwrap` namespaces first (`--unshare-all`, private `--tmpfs /tmp`, fresh `--proc /proc`, read-only bind of `wm-sandbox`) and then applies irrevocable inner Landlock ABI 8 confinement via `wm-sandbox` (`23.93 ms` raw / `37.69 ms` gated; verified live on Linux `7.0.0-43` in [bench-2026-11-25-fair/report.md](gate-lite/evidence/bench-2026-11-25-fair/report.md)).
4. **Firecracker MicroVM (`firecracker-snap-v1`, live KVM)**: Hardware virtualization floor (`microvm-fc`) for `gate-hard` deployments on `/dev/kvm` hosts; pins `firecracker` (`1.15.1`), `mandala-fc-api-exec.py`, and 4 snapshot artifacts (`kernel.bin`, `rootfs.ext4`, `mem.snap`, `vmstate.snap`), restoring via `PUT /snapshot/load` and executing arbitrary argv via static C `mandala-guest-init` `execvp` over `ttyS0` (`153.09 ms` p50 / `121.80 ms` min gated; `169.33 ms` p50 with Python+Rust `0.5.3` dual-verified CPR `0.5`; verified live in [bench-2026-11-28-cli-c2-and-kvm/report.md](gate-lite/evidence/bench-2026-11-28-cli-c2-and-kvm/report.md)).

## Run local controls

Use Python 3.11+, Bubblewrap/jq for wrapper argv controls, and the declared
Python dependency in an isolated environment. No live workload or VM boot is
implied by these commands:

```sh
python3 -m pip install -e ./gate-lite
(cd gate-lite && python3 -m unittest discover -s tests -v)
(cd LAKSHMI && python3 -m unittest discover -p 'test_*.py' -v)
python3 -m unittest discover -s MANDALAOS_SOVEREIGN/tests -p 'test_*.py' -v
```

The CI lane targets current main and pull requests. Native runner/VM
qualification and another operator repeating a receipt/denial exercise remain
separate gates, with executable hashes and raw outputs retained.

## Layout

- `gate-lite/`: orchestrator, runners, receipts and protocol tests.
- `MANDALAOS_SOVEREIGN/`: NixOS definitions, wrappers and historical VM evidence.
- `LAKSHMI/`: telemetry mirror, dashboard, shared MCP reader and notify router.
- `eval-endpoint/`: standalone verifier example and tests.
- `design/` and `publication/`: contracts and dated exercise protocols.

The [4 November local qualification](design/LOCAL_QUALIFICATION_20261104.md)
records a real same-host egress flow and 12 native acceptance controls,
including bounded systemd quota drills, with exact executable identities, and
the [25 November fair benchmark report](gate-lite/evidence/bench-2026-11-25-fair/report.md)
records live latency and confinement matrices across `landlock-wm-direct-v1`,
`bwrap-v1`, `bwrap-landlock-v1`, `bwrap-egress-v1`, and `pre_command+VFS`
on Linux `7.0.0-43` (Landlock ABI 8), while the [28 November CLI C2 & KVM benchmark report](gate-lite/evidence/bench-2026-11-28-cli-c2-and-kvm/report.md)
records live `firecracker-snap-v1` (`1.15.1` KVM) execution, CLI-first `mandala-ctl` C2 + Lakshmi homeostat latencies, and 4-tier containment with Rust `0.5.3` dual-verified CPR `0.5` bundles. Another-administered-host qualification remains open.

Dashboard API query inputs accept finite `hours` in `(0,8760]` and integer
`limit` in `[1,1000]`; invalid or repeated values return HTTP 400. A missing
telemetry service remains a disclosed feed error, not a fabricated zero.

## License

The repository's existing dual-license declaration is supplied by
[MIT](LICENSE-MIT) and [Apache 2.0](LICENSE-APACHE), with provenance recorded in
[LICENSE_PROVENANCE.md](LICENSE_PROVENANCE.md). Retained third-party notices and
historical evidence keep their original attribution and scope.

---

## Links

Docs & ecosystem: [whitemagic.dev/mandala](https://www.whitemagic.dev/mandala) · [`whitemagic`](https://github.com/lbailey94/whitemagic) · [`continuity-receipt`](https://github.com/lbailey94/continuity-receipt) · [`mandalaos-gate-lite`](https://github.com/lbailey94/mandalaos-gate-lite)
