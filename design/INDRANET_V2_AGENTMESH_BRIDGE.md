# IndraNet v2 — Sovereign Mesh, `google/agentmesh` Interop & Attenuated Delegation Contract

- **Date:** `2026-11-28` (Wave 3 Architecture Contract)
- **Status:** Specification + Local Reference Primitives Shipped (`gate_lite/delegation.py`, `gate_lite/dual_verify.py`, `gate_lite/sangha_bridge.py`, `tools/mandala-dialout-worker.py`)
- **Companions:**
  - `WHITEMAGIC/WMgen3/docs/PREREGISTRATION_PEB16_MANDALA_P2P_MESH_AND_SOVEREIGN_SYNC.md` (`mandala.mesh.v1` + `.wmpack`)
  - `WHITEMAGIC/planning/blueprints/DIR_02_MANDALA_LANDLOCK_LSM_BLUEPRINT.md` (Gate 13 attenuation invariants)
  - `SharedWorkspace/SANGHA_MANDALA_CPR_STRATEGY_2026-10-17.md` (Fractal Agora + Occupied Sign)
  - `DEVICE_SYNC` Phase 0–1 delta (Noise/WireGuard tunnels + capability envelopes)

---

## 1. Threat Model: Why Sybil-Resistant Provenance Beats Reputation

Multi-agent meshes that rely on informal reputation collapse under **sybil forking**: a misbehaving agent restarts under a fresh identity and escapes accountability. Simultaneously, cloud overlays that only solve connectivity lack **local OS confinement** and **offline-verifiable execution receipts**.

IndraNet v2 fuses three non-negotiable guarantees:
1. **Zero-Bypass Local Jurisdiction (`PEB-16` Invariant 1):** Remote peers never mutate local stores or widen local sandbox rights; every inbound job enters as untrusted data and must carry a valid cryptographic delegation chain rooted in an operator-trusted DID.
2. **Strict Monotonic Capability Attenuation (`DIR-02` §3):** Every delegation hop ($0 \to 1 \to 2 \to 3$, `MAX_DELEGATION_DEPTH = 3`) satisfies $C_{\text{child}} \subseteq C_{\text{parent}}$ and $T_{\text{expire}}(\text{child}) \le T_{\text{expire}}(\text{parent})$, signed with Ed25519 (`did:key`).
3. **Dual-Kernel Proof Verification (`NanoDa` Pattern):** Emitted `continuity-receipt/0.5` bundles are verified by both Python (`continuity-receipt`) and the independent Rust binary (`continuity-receipt-verify` `0.5.3`); any disagreement fails closed as `DISAGREEMENT`.

---

## 2. Protocol Mapping: Mandala IndraNet v2 ↔ `google/agentmesh`

| Architectural Layer | `google/agentmesh` (Apache-2.0) | MandalaOS / WhiteMagic IndraNet v2 | Interop Bridge Strategy |
| :--- | :--- | :--- | :--- |
| **Node Identity** | OIDC / cryptographic enrollment + Proof-of-Possession (PoP) | Ed25519 `did:key` (`AgentIdentityToken`, `mandala.identity.v1`) + TOFU peer registry (`PEB-16`) | Publish Gate `did:key` inside AgentMesh node metadata & A2A Agent Cards; bind PoP nonce into `DelegationProof` |
| **Multi-Hop Delegation** | Biscuit offline-verifiable capability tokens | Ed25519 `DelegationProof` chains (`gate_lite/delegation.py`, depth $\le 3$, path/net/action subset rules) | Translate verified Biscuit caveats into `mandala.delegation.v1` capability sets at the `agentmesh-node` ingress boundary (attenuate-only, never widen) |
| **NAT Traversal & Overlay** | `agentmesh-router` relay + `agentmesh-node` sidecar | `mandala-dialout-worker.py` (zero listening sockets) + `DEVICE_SYNC` Noise/WireGuard tunnels + `.wmpack` air-gapped sneakernet | Run `mandala-dialout-worker.py` behind NAT or alongside `agentmesh-node`; air-gapped nodes exchange `.wmpack` + offline CPR `0.5` bundles identically |
| **Tool & Agent Protocols** | Local MCP exposure + A2A Agent Cards | `gate-lite` MCP (`mandala.*`) + WhiteMagic MCP (`memory.*`, `session.*`) + Sangha Fractal Agora (`local`/`fleet`/`external`) | Expose `mandala.{pass,exec,status,snapshot,receipt}` as scoped AgentMesh MCP tools guarded by `DelegationProof` + `OccupiedScopeError` |
| **Execution Confinement** | *Out of scope* | 4-Tier Runner Pyramid (`pre_command+VFS` $\to$ `landlock-wm-direct-v1` $\to$ `bwrap-landlock-v1`/`bwrap-egress-v1` $\to$ `firecracker-snap-v1`) + Sangha→Landlock compiler | Local `gate-lite` node enforces kernel confinement before any remote AgentMesh call executes |
| **Audit & Provenance** | Control-plane policy logs | Offline-verifiable CPR `0.5` bundles + dual Python/Rust verifier (`gate_lite/dual_verify.py`) + IETF SCITT alignment | Attach compact `<=150`-token `mandala-cpr-pointer/0.5` receipt pointers to every A2A/MCP task response |

---

## 3. Wire Contracts Shipped in Wave 3

### 3.1 `mandala.identity.v1` / `mandala.delegation.v1` (`gate_lite/delegation.py`)
- Root link (`depth: 0`): `{schema, depth: 0, issuer, subject, capabilities[], expires_at, nonce, signature}` signed by `issuer` (`did:key` Ed25519).
- Child link (`depth: 1..3`): `{schema, depth, issuer, subject, parent_digest, capabilities[], expires_at, nonce, signature}` where `issuer == parent.subject`, `capabilities ⊆ parent.capabilities`, `expires_at <= parent.expires_at`.
- Capability algebra supports:
  - Filesystem: `fs:rw:<path>` permits `fs:rw:<subpath>` and `fs:ro:<subpath>`; `fs:ro:<path>` never widens to `fs:rw:*`.
  - Network: `net:allow:*` permits `net:allow:<host>` and `net:deny`; `net:deny` never widens.
  - Actions: `action:mandala.*` permits `action:mandala.exec`, `action:mandala.status`, etc.

### 3.2 Outbound Dial-Out Enforcement (`tools/mandala-dialout-worker.py`)
- When invoked with `--trusted-root <did>` (repeatable), every inbound directive MUST supply a `delegation_chain` verified against the trusted root set and covering `action:<directive.action>` before touching `Orchestrator`.
- When invoked with `--rust-verifier <path>` (or auto-discovered via `MANDALA_CR_RUST_VERIFIER`), emitted `mandala-cpr-pointer/0.5` pointers carry `dual_verified: true|false` and `rust_verdict` from `verify_bundle_dual()`, failing closed on `DISAGREEMENT`.

### 3.3 Cooperative Concurrency (`gate_lite/sangha_bridge.py`)
- Active Sangha claims compile deterministically into `pre_command` VFS tables and `wm-sandbox` `--ro`/`--rw` flags.
- Overlapping peer write claims fail closed with `OccupiedScopeError` (`error: "scope_occupied"`) containing occupant, claim ID, remaining TTL, and remediation commands (`wait`, `ping`, `fork`) before spawning any child process.
