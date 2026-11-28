#!/usr/bin/env bash
# verify-firecracker-host.sh — Read-only host readiness probe for MandalaOS `gate-hard` (`firecracker-snap-v1`).
# Checks /dev/kvm, CPU virtualization extensions, SMT state, reviewed jq/firecracker binaries,
# taskset/nix availability, and optional 4-artifact snapshot directory digests.
set -euo pipefail

json_mode=0
snap_dir="${MANDALA_FC_SNAPSHOT_DIR:-}"
for arg in "$@"; do
  case "$arg" in
    --json) json_mode=1 ;;
    --snapshot-dir=*) snap_dir="${arg#*=}" ;;
    -h|--help)
      echo "Usage: $0 [--json] [--snapshot-dir=PATH]"
      exit 0
      ;;
  esac
done

sha256_or_null() {
  local p="$1"
  if [ -n "$p" ] && [ -f "$p" ]; then
    printf 'sha256:%s' "$(sha256sum "$p" | awk '{print $1}')"
  else
    printf ''
  fi
}

kvm_present=0
kvm_rw=0
[ -c /dev/kvm ] && kvm_present=1
[ -r /dev/kvm ] && [ -w /dev/kvm ] && kvm_rw=1

cpu_virt="none"
if grep -qE '\bvmx\b' /proc/cpuinfo 2>/dev/null; then
  cpu_virt="intel-vmx"
elif grep -qE '\bsvm\b' /proc/cpuinfo 2>/dev/null; then
  cpu_virt="amd-svm"
fi

smt_active="unknown"
if [ -r /sys/devices/system/cpu/smt/active ]; then
  smt_active="$(tr -d '\n' < /sys/devices/system/cpu/smt/active)"
fi

fc_bin="${MANDALA_FC_BIN:-$(command -v firecracker 2>/dev/null || true)}"
ch_bin="$(command -v cloud-hypervisor 2>/dev/null || true)"
jq_bin="$(command -v jq 2>/dev/null || true)"
taskset_bin="$(command -v taskset 2>/dev/null || true)"
nix_bin="$(command -v nix 2>/dev/null || true)"
wm_sandbox_bin="$(command -v wm-sandbox 2>/dev/null || ([ -x "${HOME:-}/bin/wm-sandbox" ] && echo "${HOME}/bin/wm-sandbox") || ([ -x "${HOME:-}/.local/bin/wm-sandbox" ] && echo "${HOME}/.local/bin/wm-sandbox") || true)"

fc_sha="$(sha256_or_null "$fc_bin")"
jq_sha="$(sha256_or_null "$jq_bin")"
wm_sandbox_sha="$(sha256_or_null "$wm_sandbox_bin")"

snap_ready=0
missing_artifacts=()
k_sha="" r_sha="" m_sha="" v_sha=""
if [ -n "$snap_dir" ] && [ -d "$snap_dir" ]; then
  k_sha="$(sha256_or_null "$snap_dir/kernel.bin")"
  r_sha="$(sha256_or_null "$snap_dir/rootfs.ext4")"
  m_sha="$(sha256_or_null "$snap_dir/mem.snap")"
  v_sha="$(sha256_or_null "$snap_dir/vmstate.snap")"
  [ -z "$k_sha" ] && missing_artifacts+=("kernel.bin")
  [ -z "$r_sha" ] && missing_artifacts+=("rootfs.ext4")
  [ -z "$m_sha" ] && missing_artifacts+=("mem.snap")
  [ -z "$v_sha" ] && missing_artifacts+=("vmstate.snap")
  if [ "${#missing_artifacts[@]}" -eq 0 ]; then
    snap_ready=1
  fi
else
  missing_artifacts=("kernel.bin" "rootfs.ext4" "mem.snap" "vmstate.snap")
fi

gate_hard_ready=0
if [ "$kvm_rw" = 1 ] && [ -n "$fc_sha" ] && [ -n "$jq_sha" ] && [ "$snap_ready" = 1 ]; then
  gate_hard_ready=1
fi

if [ "$json_mode" = 1 ]; then
  python3 - "$kvm_present" "$kvm_rw" "$cpu_virt" "$smt_active" "$fc_sha" "$ch_bin" "$jq_sha" "$taskset_bin" "$nix_bin" "$wm_sandbox_sha" "$snap_ready" "$k_sha" "$r_sha" "$m_sha" "$v_sha" "$gate_hard_ready" "${missing_artifacts[*]:-}" <<'PY'
import json, sys
(
    kvm_present, kvm_rw, cpu_virt, smt_active, fc_sha, ch_bin, jq_sha,
    taskset_bin, nix_bin, wm_sb_sha, snap_ready, k_sha, r_sha, m_sha, v_sha,
    gate_hard_ready, missing_str,
) = sys.argv[1:18]
missing = [m for m in missing_str.split() if m]
blockers = []
if kvm_rw != "1":
    blockers.append("dev_kvm_not_rw")
if not fc_sha:
    blockers.append("firecracker_binary_missing")
if not jq_sha:
    blockers.append("jq_binary_missing")
if snap_ready != "1":
    blockers.append("snapshot_artifacts_missing")
payload = {
    "schema": "mandala.gate_hard.host_probe.v1",
    "gate_hard_ready": gate_hard_ready == "1",
    "blockers": blockers,
    "hardware": {
        "kvm_present": kvm_present == "1",
        "kvm_rw": kvm_rw == "1",
        "cpu_virt": cpu_virt,
        "smt_active": smt_active,
    },
    "binaries": {
        "firecracker_sha256": fc_sha or None,
        "cloud_hypervisor_present": bool(ch_bin),
        "jq_sha256": jq_sha or None,
        "taskset_present": bool(taskset_bin),
        "nix_present": bool(nix_bin),
        "wm_sandbox_sha256": wm_sb_sha or None,
    },
    "snapshot": {
        "ready": snap_ready == "1",
        "missing_artifacts": missing,
        "digests": {
            "kernel.bin": k_sha or None,
            "rootfs.ext4": r_sha or None,
            "mem.snap": m_sha or None,
            "vmstate.snap": v_sha or None,
        },
    },
}
print(json.dumps(payload, sort_keys=True))
PY
else
  echo "MandalaOS gate-hard host probe:"
  echo "  /dev/kvm:       present=$kvm_present rw=$kvm_rw (virt=$cpu_virt, smt_active=$smt_active)"
  echo "  firecracker:    ${fc_sha:-MISSING}"
  echo "  jq:             ${jq_sha:-MISSING}"
  echo "  wm-sandbox:     ${wm_sandbox_sha:-MISSING}"
  echo "  taskset / nix:  taskset=$([ -n "$taskset_bin" ] && echo ok || echo missing), nix=$([ -n "$nix_bin" ] && echo ok || echo missing)"
  echo "  snapshot ready: $snap_ready (missing: ${missing_artifacts[*]:-none})"
  echo "  gate_hard_ready: $gate_hard_ready"
fi
