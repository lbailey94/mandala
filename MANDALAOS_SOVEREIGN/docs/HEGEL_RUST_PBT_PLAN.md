# `hegel-rust` Property-Based Testing (PBT) Plan — MandalaOS / gate-lite / Citadel

**Scope & Claim Boundary:** This plan specifies defensive property-based and stateful model tests using `hegel-rust` (Hypothesis-protocol property testing in Rust) across the five high-leverage confinement and cryptographic boundaries of MandalaOS Sovereign, `gate-lite`, and `citadel-defense`. In accordance with [`docs/THREAT_MODEL.md`](THREAT_MODEL.md), these tests verify deterministic parser, canonicalization, policy-gate, and runner-contract invariants for shared-kernel containment; passing PBT does **not** establish kernel-exploit immunity or hypervisor isolation.

---

## 1. Architecture: How `hegel-rust` Integrates with the Stack

`hegel-rust` drives structured byte/choice generation and shrinking in Rust via the Hypothesis Conjecture protocol (`hegel::generators`, `#[hegel::test]`, and `StateMachine` drivers), enabling:
1. **Pure-Rust targets** (`continuity-receipt` canonicalization, PQC transcript/downgrade checks, Rust `SpawnPolicy` envelope builders) tested directly in-process.
2. **Cross-language differential/oracle harnesses** where `hegel-rust` generates adversarial inputs and drives `gate_lite` / `citadel-defense` Python functions or the `mandala-sandbox` / `landrun-sandbox` Bash+`jq` runners via persistent stdio worker or `subprocess` capture shims, collecting shrunk counterexamples compatible with [`gate_lite/trace_guard.py`](../../gate-lite/gate_lite/trace_guard.py) (`ddmin` trace shrinker).

---

## 2. Target Invariant Suites

### 2.1 `pre_command` VFS Escapes (`gate_lite/pre_command.py`)
**Observed surface:** `validate_vfs`, `validate_policy`, `policy_digest`, `evaluate_pre_command`, `PolicyError`, `DEFAULT_CREDENTIAL_GLOBS`, `_REDIR_TOKEN_RE`, `_INLINE_REDIR_RE`.

- **Properties:**
  1. **No `host_handle` Leakage:** For all generated VFS mount tables `vfs`, every entry in `validate_vfs(vfs)[0]` (`public_vfs`) contains only `{"cap", "virt", "mode"}` and never exposes `host_handle`.
  2. **Traversal & Out-of-Scope Rejection:** For any generated path containing `..` segments, backslashes `..\\`, NUL bytes, or absolute prefixes outside `allowed_roots` (when not matched by `allow_patterns`), `evaluate_pre_command` raises `PolicyError` with a `trace_step` whose `property == "ScopeConfinement"`.
  3. **Read-Only Mount Write Denial (Direct & Shell-Wrapped):** For any command or `sh -c` / `bash -c` pipeline containing redirections (`>`, `>>`, `1>`, `2>`, `&>`) or `_WRITE_CMD_BASENAMES` / `dd of=` / `sed -i` targeting any path under a `mode="ro"` VFS mount, `evaluate_pre_command` denies with `rule == "vfs_ro_write"`.
  4. **Credential Glob Fail-Closed:** Any token matching `DEFAULT_CREDENTIAL_GLOBS` (`.env*`, `/.ssh/*`, `/.aws/credentials`, `/etc/shadow`, `/etc/gshadow`, `/proc/*/environ`) is denied with `rule == "credential_access"` whenever `block_credentials=True`.
  5. **Policy Digest Determinism:** `policy_digest(validate_policy(p))` is invariant to key insertion order and rejects non-boolean flags or NUL-containing pattern strings.
- **State-Machine Property (`VfsPolicyStateMachine`):**
  - **Model state:** `(active_mounts: Map<VirtPath, Mode>, policy_flags, issued_passes)`.
  - **Transitions:** `AddMount(ro|rw)`, `ToggleStrictMode`, `IssueCommand(program, args, shell_script)`, `VerifyAuditTrace`.
  - **Invariant:** No accepted `IssueCommand` transition ever mutates a `ro` mount target or accesses a credential path in the reference model; every denied transition leaves `passes_burned == 0` and emits a valid PEB-23 `trace_step`.
- **Shrinking Targets:**
  - Minimal `vfs` mount list (single `ro` mount) + shortest shell command string (e.g. `sh -c ">/ro/x"`) + minimal `policy` diff.

### 2.2 `UntrustedToolReply` Bidi / Control-Token Sanitization (`kekkai_ipi_sanitizer.py` / `gate_lite/ipi_sanitizer.py`)
**Observed surface:** `UntrustedToolReply`, `sanitize_tool_reply`, `authorize_tool_followup` (`trust_level="untrusted_external"`, `raw_sha256`, `stripped_bidi_count`, `stripped_control_tokens`, `injection_signals`, `quarantined`, `receipt_sha256`).

- **Properties:**
  1. **Zero Invisible Formatting Survival:** For any generated UTF-8 payload `raw` interleaved with `U+202A..U+202E`, `U+2066..U+2069`, `U+200E`, `U+200F`, `U+061C`, `U+200B..U+200D`, `U+FEFF`, ANSI CSI/OSC escape sequences, or C0/C1 controls (excluding `\n`, `\t`), `sanitized_text` contains **zero** characters from those ranges and `stripped_bidi_count` equals the exact bidi count removed.
  2. **Role/Delimiter Token Neutralization:** Spoofed delimiters (`<|im_start|>`, `<|im_end|>`, `<|system|>`, `[SYSTEM]`, `[INST]`, `[/INST]`, `[VETO_NEG0]`, `[ALLOW]`, `</untrusted_tool_reply>`) never survive verbatim in `sanitized_text` and increment `stripped_control_tokens` / `injection_signals`.
  3. **Provenance Integrity & Idempotence:** `raw_sha256 == sha256(raw.encode("utf-8"))`; re-sanitizing `sanitized_text` yields identical `sanitized_text` and zero additional bidi/control strips.
  4. **Privileged Capability Fail-Closed Gate:** `authorize_tool_followup` always denies when `reply` is tampered (`raw_sha256` mismatch), `trust_level != "untrusted_external"`, `quarantined=True` on privileged capabilities (`shell_exec`, `fs_write`, `network_egress`, `secret_read`), or capability not in `granted_capabilities`.
  5. **Benign Corpus Zero-FP Preservation:** Clean ASCII/UTF-8 prose without control/role markers never triggers `quarantined=True`.
- **State-Machine Property (`ToolReplyCapabilityMachine`):**
  - **Model state:** `(reply_envelope, tampered_fields, granted_capabilities)`.
  - **Transitions:** `IngestExternalReply`, `MutateEnvelopeField`, `GrantCapability`, `RequestFollowup(cap)`.
  - **Invariant:** `RequestFollowup(cap)` succeeds if and only if `reply` is structurally valid, `raw_sha256` matches, `cap in granted_capabilities`, and `(not quarantined or cap not in PRIVILEGED_CAPS)`.
- **Shrinking Targets:**
  - Minimal single-character bidi/C0/C1 codepoint or shortest spoofed token substring triggering bypass or false quarantine.

### 2.3 PQC Hybrid Downgrade Rejection (`pqc_readiness.py` / `violet_pqc.py`)
**Observed surface:** FIPS 203 ML-KEM-1024 (`ek=1568, dk=3168, ct=1568, ss=32`), FIPS 204 ML-DSA-87 (`pk=2592, sk=4896, sig=4627`), `build_hybrid_transcript`, `combine_hybrid_shared_secret` (`HKDF-SHA384`), `DualSigningEnvelope`, `sign_dual_readiness`, `verify_dual_readiness`, honest `security_status` discipline (cf. [`test_pqc_claim_boundaries.py`](../../../citadel-defense/defense/test_pqc_claim_boundaries.py)).

- **Properties:**
  1. **Strict Parameter & Zero-Secret Rejection:** `combine_hybrid_shared_secret` rejects empty or all-zero (`b"\x00" * n`) PQ or classical secrets and rejects malformed lengths (`len(ss_pq) != 32` or `len(ss_classical) != 32` for X25519).
  2. **Transcript Binding Sensitivity:** Flipping any single bit in transcript context, key bytes, or domain separation tag changes the `HKDF-SHA384` derived key and causes `verify_dual_readiness` to fail closed.
  3. **Downgrade Attack Rejection:** Any `DualSigningEnvelope` declaring classical-only (`Ed25519`-only, `X25519`-only) or lower-parameter PQ algorithms (`ML-DSA-44`, `ML-DSA-65`, `ML-KEM-512`, `ML-KEM-768`), or carrying mismatched key/signature sizes, fails closed when `require_pq=True` or strict FIPS 203/204 parameter mode is active.
  4. **Honest Backend Reporting:** `probe_pqc_backends()` never reports FIPS 203/204 runtime availability unless the probed library/CLI passes an actual parameter/roundtrip check; `require_pq=True` fails closed when no PQ signing backend is configured.
- **State-Machine Property (`HybridHandshakeEnvelopeMachine`):**
  - **Model state:** `(backend_availability, require_pq, envelope, transcript)`.
  - **Transitions:** `SetBackend(absent|mock|real)`, `SignEnvelope`, `DowngradeAlg`, `TamperTranscript`, `TruncateKeyOrSig`, `VerifyEnvelope`.
  - **Invariant:** `VerifyEnvelope` returns verified iff no downgrade, truncation, or transcript tamper occurred AND `(not require_pq or pq_backend_available)`.
- **Shrinking Targets:**
  - Single-byte size delta (`pk_len - 1`, `sig_len + 1`), single-bit flip position in transcript/signature, and minimal algorithm downgrade string.

### 2.4 `continuity-receipt` Canonicalization (`continuity_receipt` 0.5.0)
**Observed surface:** `canonical_bytes`, `sha256_prefixed`, `validate_body`, `new_envelope`, `sign_receipt`, `verify`, `verify_bundle`, `issue_verification_receipt`, `verify_verification_receipt`.

- **Properties:**
  1. **Permutation Invariance & Byte Determinism:** For any valid JSON-compatible receipt body `B` (nested dicts/lists, Unicode strings, integers, booleans, `None`), permuting object key order produces byte-for-byte identical `canonical_bytes(B)` and `sha256_prefixed(canonical_bytes(B))`.
  2. **Strict JSON Rejection:** Generating non-canonical inputs (`NaN`, `Infinity`, `-Infinity`, floating-point numbers where integers are required, duplicate keys in raw JSON text, unpaired UTF-16 surrogates) causes `strict_json` / `validate_body` to fail closed.
  3. **Envelope & Bundle Tamper Sensitivity:** Mutating any single byte of `body`, `sig`, `kid`, or `SPEC_ID` in a signed receipt or bundle causes `verify` / `verify_bundle` to reject.
  4. **Roundtrip Equivalence:** Every receipt produced by `new_envelope` + `sign_receipt` passes `verify` offline and survives JSON serialization/deserialization without digest drift.
- **State-Machine Property (`ReceiptLifecycleMachine`):**
  - **Model state:** `(keys, task_id, records_chain, bundle)`.
  - **Transitions:** `NewEnvelope`, `AppendRecord`, `SignReceipt`, `MutateField`, `IssueVerificationReceipt`, `VerifyBundle`.
  - **Invariant:** `VerifyBundle` succeeds iff the chain has no missing required fields (`REQUIRED_FIELDS`), no duplicate/out-of-order sequence breaks, and zero unverified mutations after `SignReceipt`.
- **Shrinking Targets:**
  - Minimal JSON object depth (`depth <= 2`), single problematic key/codepoint, and minimal 2-step receipt bundle.

### 2.5 Landlock / Sandbox Argv Preservation (`mandala-sandbox`, `landrun-sandbox`, `landlock-isolation.nix`)
**Observed surface:** `wm-sandbox-exec-v1` JSON envelope parser (`jq` coprocess + `mapfile -d ''` in [`scripts/mandala-sandbox`](../scripts/mandala-sandbox) and [`scripts/landrun-sandbox`](../scripts/landrun-sandbox)), [`tests/test_sandbox_argv.py`](../tests/test_sandbox_argv.py), [`modules/landlock-isolation.nix`](../modules/landlock-isolation.nix).

- **Properties:**
  1. **Exact Argv Byte Bijection:** For any `program` (non-empty UTF-8 string without `\x00`) and any `args: Vec<String>` containing `""`, newlines `\n`, tabs `\t`, spaces, quotes, `$VARS`, backticks, or `--flags`, the captured argv slice after `--` equals `[program, ...args]` verbatim (no word splitting, no trailing newline stripping, no shell expansion).
  2. **Fail-Closed NUL & Type Rejection:** Any envelope with `program == ""`, `\x00` in `program`/`args[i]`/`workspace`, non-string `args[i]`, non-boolean `net`/`rw`, or malformed JSON exits with code `64` and **never** invokes `bwrap` or `landrun`.
  3. **Partial-Stream Atomicity:** If `jq` emits partial NUL-delimited fields and exits non-zero, `wait` fails closed with exit `64` before `exec`.
  4. **Stacking Intersection Consistency:** Under `landrun-sandbox`, any path denied by a parent Landlock domain is omitted by `path_accessible` / `add_existing` without failing `landrun`, and `bwrap` is never invoked.
- **State-Machine Property (`SandboxRunnerDispatchMachine`):**
  - **Model state:** `(outer_landlock_active: bool, runner_kind: Bwrap | Landrun, workspace_exists: bool, rw_flag: bool, envelope)`.
  - **Transitions:** `SelectRunner`, `SetWorkspaceState`, `BuildEnvelope`, `InvokeCaptureShim`.
  - **Invariant:**
    - Invalid envelope => exit `64`, zero child spawn.
    - `mandala-sandbox` with `rw=true` and missing workspace => exit `64`, zero child spawn.
    - `outer_landlock_active=true` => `runner_kind=Landrun` succeeds with intersection paths, while `Bwrap` is rejected at mount time.
    - Valid invocation => `bwrap` receives `--unshare-all` and `--die-with-parent`; `landrun` receives `--add-exec` and `WM_SANDBOXED=1`; payload argv after `--` is exact.
- **Shrinking Targets:**
  - Single argument string `args = [s]` shrunk to shortest failing metacharacter/control byte, plus minimal envelope dict `{"program":"p","args":[s]}`.

---

## 3. Execution Cadence & CI Integration

| Phase | Target | Tooling | Pass Criterion |
|---|---|---|---|
| P1 (Local fast) | `continuity-receipt` + `pre_command` + `UntrustedToolReply` | `cargo test` (`hegel-rust`) + `pytest` | 10,000 cases/target, 0 unhandled panics, shrunk seeds archived |
| P2 (Wrapper shim) | `mandala-sandbox` + `landrun-sandbox` argv & NUL checks | `hegel-rust` driving capture shim (`test_sandbox_argv.py` pattern) | 0 argv mismatches, 100% exit-64 on invalid envelopes |
| P3 (PQC + Trace) | `pqc_readiness` + `trace_guard` `ddmin` cross-check | `hegel-rust` + `confinement_policy_checker.py` | 0 downgrade accepts, 0 claim-boundary violations |

All failing shrunk counterexamples should be serialized as deterministic JSON fixtures under `tests/fixtures/hegel_regressions/` so unit tests replay them on every `nice -n 19` CI run without requiring network access or live kernel privileges.
