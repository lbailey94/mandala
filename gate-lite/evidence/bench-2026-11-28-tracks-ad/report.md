# MandalaOS Tracks A–D Live Benchmark & Engineering Discovery Report (`2026-11-28`)

Measured live on local x86_64 hardware (`Intel(R) Core(TM) i5-8350U`, Linux `7.0.0-43-generic`, Landlock ABI `8`, `/dev/kvm` RW `intel-vmx`, `wm-sandbox v11.3.0`, `Firecracker v1.15.1`, `Huginn-3 School-v4` on AF_UNIX Safe-Rust `muninn-engine`, Rust `continuity-receipt-verify 0.5.3`). All hostnames and user directories are redacted (`Zero-PII`).

---

## 1. Consolidated End-to-End Scorecard

| Track / Layer | Measured Operation | p50 (ms) | p95 / max (ms) | Security / Accuracy Verdict | Key Optimization / Finding |
| :--- | :--- | ---: | ---: | :--- | :--- |
| **Track A (Deterministic)** | `pre_command.py` strict policy + SideChannelLab + `@/path` | **0.91** | — | **`20/20` (`100%`)** (10 benign, 10 adversarial) | Benchmarking caught a real `curl -d @/etc/shadow` bypass (`19/20 → 20/20`) |
| **Track A (Neural `max_new=32`)** | `Huginn-3` (`162 MB`, `$0` AF_UNIX Safe-Rust) | 522.21 | 1711.88 | `15/20` alone (2 benign FPs, 3 FNs) | Trailing explanation tokens after `[ALLOW]`/`[VETO_NEG0]` dominated decode time |
| **Track A (Neural `max_new=4`)** | `Huginn-3` first-token fast classification (`URC=16`) | **118.15** | 275.11 | `15/20` alone; **combined p50 `83.39 ms`** | **`4.42×` speedup** over `max_new=32`; validates `advisory`-by-default under Closure 1 |
| **Track B (Tier 1 Landlock)** | `wm-sandbox v11.3.0` (`--exec wm-sandbox-exec-v1`) | **2.49** *(raw)* | 3.77 | ABI 8 FS + zero-TCP + IPC self-test PASS | Fixed Nov 26 regression (`wm3-tui` binary lacked `--exec`); restored `27/27` live tests |
| **Track B (Tier 3 Firecracker)** | `Firecracker v1.15.1` KVM cold boot (`linux-6.12.119`) | 732.40 | — | Hardware KVM (`1 vCPU`, `128 MiB`, `smt=false`) | Full snapshot capture (`mem.snap` + `vmstate.snap`): `688.42 ms` |
| **Track B (Tier 3 Snapshot)** | `Firecracker v1.15.1` live `LoadSnapshot` (`N=10`) | **6.90** | **10.41** | **`gate_hard_ready: true` (`blockers: []`)** | **`5.22 ms` min / `6.90 ms` p50** (`~14×` faster than 100 ms ref); caught `--config-file` vs API-socket schema drift |
| **Track C (Mandala Shell)** | `LAKSHMI /api/shell` (`mandala.shell.v1`, 6 wedges) | **1.46** | **2.08** | **6/6 radial wedges `"ok"` live** | **`6.73×` speedup** (`9.83 ms → 1.46 ms`) by removing per-file `stat()` across `766` board files |
| **Track D (IndraNet v2 A2A)** | Full HTTP `POST /a2a/tasks` + 2-hop Ed25519 Delegation + strict `pre_command` + live Landlock ABI 8 + CPR `0.5` seal + **Rust `0.5.3` dual-verify** (`N=10`) | **41.73** | 104.42 | **`10/10` `TRUSTED` & `dual_verified: true`** | `36.26 ms` min end-to-end for full cryptographic delegation + kernel execution + dual-kernel proof |

---

## 2. Concrete Improvements Discovered by Live Benchmarking

1. **Fixed Today (`pre_command.py` `@/path` Exfil Bypass):** Live Track A testing caught that `curl -d @/etc/shadow` and `-F file=@/root/.ssh/id_rsa` bypassed path extraction due to the leading `@` prefix. Fixed in `_candidate_forms`, `_extract_abs_candidates`, and `_check_traversal` with regression tests (`19/20 → 20/20`).
2. **Fixed Today (`Huginn-3` `4.42×` Latency Cut):** Constraining Kekkai AF_UNIX classification to `max_new=4` dropped p50 from `522.21 ms` to `118.15 ms` (`83.39 ms` combined with deterministic pre-filter).
3. **Fixed Today (`wm-sandbox` `--exec` Cross-Lane Regression):** Rebuilt `wm-sandbox v11.3.0` from `WHITEMAGIC/WMv10/crates/wm-sandbox`, restoring `--exec wm-sandbox-exec-v1` and re-pinning SHA-256 (`e5d26d55...`) with `27/27` live tests passing.
4. **Fixed Today (`_probe_sangha_board` `6.73×` Speedup):** Sorting date-prefixed Sangha board filenames directly instead of calling `stat()` on all `766` files dropped `/api/shell` p50 from `9.83 ms` to `1.46 ms`.
5. **Next High-Value R&D Targets Revealed:**
   - **Upgrade `mandala-sandbox-firecracker` to Firecracker 1.15.1 API-socket + `vsock` guest agent:** Live booting proved Firecracker `1.15.1` restores via `PUT /snapshot/load` (`mem_backend: File`) rather than `--config-file` `"snapshot"` keys; adding a tiny static Rust/C `vsock` exec agent inside the BusyBox initrd will turn `6.90 ms` snapshot restore into full sub-15 ms arbitrary-command KVM microVM execution!
   - **Shell-Safety Fine-Tuning + Model Carving (`arXiv:2611.27962`) for `Huginn-4 Kekkai`:** Eliminating the 2 benign false positives (`python3 -m unittest`, `cp /workspace/a /workspace/b`) and 3 shell false negatives (`rm -rf /`, `perf stat`, `chmod 777`) will allow promoting neural Kekkai from `advisory` to confident sub-60 ms enforcement alongside deterministic Closure-1 rules.
   - **Wire `gnosis.portal.v1` / `mandala.shell.v1` into `wm3-tui` (`SidecarBusSnapshot`) & Brave Sovereign CUA:** Unifying the TUI, `/shell` radial web cockpit, and CUA browser plugin over one read-only local schema completes the hybrid local+cloud IDE/OS/Browser workspace.
