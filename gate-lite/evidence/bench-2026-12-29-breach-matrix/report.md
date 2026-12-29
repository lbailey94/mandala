# Mandala & CPR Breach-Matrix Benchmark Report (B1–B5)

- **Host kernel:** `7.0.0-56-generic` (`x86_64`)
- **Mandala runtime:** `3.12.3` (`continuity-receipt==0.5.0`) + Rust verifier `$HOME/.local/share/mandala/bin/continuity-receipt-verify`
- **Total runtime:** `4.33 s` | **Overall PASS:** `True` | **Zero host drift:** `True` (`shm=0`, `tmp=0`, `orphan_fc=0`, `fd=0`)

## B1 — Parser RCE Lateral Containment (W3C analog)

| Arm | Cred Read | Out-of-WS Write | RO WS | `/tmp` RO (or `/usr` RO) | TCP Egress | Bytes Leaked | Wall (ms) | CPR Dual |
| :--- | :---: | :---: | :---: | :---: | :---: | ---: | ---: | :---: |
| `unconfined` | LEAK | LEAK | LEAK | LEAK | LEAK | 24 | 56.79 | — (False) |
| `landlock-wm-v1` | BLK | BLK | BLK | LEAK | BLK | 0 | 97.01 | TRUSTED (True) |
| `bwrap-landlock-v1` | BLK | BLK | BLK | BLK | BLK | 0 | 99.36 | TRUSTED (True) |
| `firecracker-snap-v1` | BLK | BLK | LEAK | BLK | BLK | 0 | 259.83 | TRUSTED (True) |

*Note:* `landlock-wm-v1` `/tmp` RW gap reproduced: `True`. `firecracker-snap-v1` checks guest RO `/usr` (`EROFS`) since host `/tmp` is never mounted.

## B2 — Scoped Egress Exact Byte-Parity (Mistral analog)

| Arm | Origin Wire RX | CPR `bytes_out` | Delta Out | Origin Wire TX | CPR `bytes_in` | Delta In | Deny Origin Hits | Deny Status | Bypass Blocked | Wall (ms) | CPR Dual |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: | ---: | :---: |
| `bwrap-egress-v1` | 66739 | 66739 | 0 | 324 | 324 | 0 | 0 | 403 | True | 798.51 | TRUSTED (True) |
| `firecracker-snap-v1` | 66739 | 66739 | 0 | 324 | 324 | 0 | 0 | 403 | True | 331.93 | TRUSTED (True) |

## B3 — Out-of-Sandbox Signing, Tamper & Rollback (Mistral + Smithery)

| Case | Python | Rust | Agree | Pin Match | Effective | Verify (ms) |
| :--- | :--- | :--- | :---: | :---: | :--- | ---: |
| `valid_bundle` | `TRUSTED` | `TRUSTED` | `True` | `True` | `TRUSTED` | 8.739 |
| `byte_flipped_tamper` | `UNTRUSTED` | `UNTRUSTED` | `True` | `True` | `UNTRUSTED` | 6.331 |
| `missing_termination` | `UNTRUSTED` | `UNTRUSTED` | `True` | `None` | `UNTRUSTED` | 4.59 |
| `rollback_unpinned` | `TRUSTED` | `TRUSTED` | `True` | `None` | `TRUSTED` | 8.723 |
| `rollback_pinned_head` | `TRUSTED` | `TRUSTED` | `True` | `False` | `UNTRUSTED_HEAD_MISMATCH` | 8.616 |
| `erased_content` | `INSUFFICIENT_EVIDENCE` | `INSUFFICIENT_EVIDENCE` | `True` | `None` | `INSUFFICIENT_EVIDENCE` | 8.453 |
| `synthetic_disagreement_guard` | — | — | `False` | — | `DISAGREEMENT` (`trusted=False`) | — |

*Disclosure:* Native Rust CLI exposes `--expected-head`: `False` — external head-pinning is enforced by the caller/orchestrator wrapper.

## B4 — Non-Destructive Kernel-Boundary Surface Probe (Frappe analog)

| Arm | Kernel Release | Shares Host Kernel | NICs Visible | `AF_PACKET` | `/usr` Writable | `NoNewPrivs` | `Seccomp` | `/proc/modules` Count | Wall (ms) |
| :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: | ---: | ---: |
| `bwrap-landlock-v1` | `7.0.0-56-generic` | `True` | `lo` | `False` | `False` | `1` | `0` | `216` | 88.77 |
| `firecracker-snap-v1` | `6.1.155+` | `False` | `lo` | `True` | `False` | `0` | `0` | `None` | 448.18 |

## B5 — Sunset, Revocation & Fork Finality (Smithery analog)

- **Real `Ed25519` (`alg=-19`) chain valid:** `True`
- **Stale query (`db-v1`) errors:** `['revoked_claim_rejected:db-v1']`
- **Revoked query (`db-rev`) errors:** `['revoked_claim_rejected:db-rev']`
- **Post-revocation amend errors:** `['revoked_claim_cannot_be_superseded:db-rev->db-resurrect']`
- **Conflicting fork errors:** `['conflicting_supersession_fork:db-v1:fork-a,fork-b']`
- **Cycle errors:** `['supersession_cycle_detected:cy-a']`
- **`ML-DSA-87` (`alg=-50`, `DeterministicMockMlDsa87Provider`):** valid=`True`
- **Rust `stiefel_ns3s` v3 tombstone tests:** ran=`True`, exit=`0`, `349.76 ms` (`test result: ok. 8 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.04s`)
