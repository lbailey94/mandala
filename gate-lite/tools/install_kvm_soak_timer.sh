#!/usr/bin/env bash
# Install (or refresh) the gentle Lakshmi-throttled 72h M10 Firecracker KVM soak user timer.
#
# Runs 10 concurrent KVM cycles every 10 minutes (= 4,320 cycles over 72h) with
# rolling JSON checkpoints and M9 dual-verified receipt reconciliation, skipping
# cleanly whenever Lakshmi's homeostat regime is outside `optimal`.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
STATE_DIR="${MANDALA_SOAK_STATE_DIR:-$HOME/.local/state/mandala}"
CHECKPOINT="$STATE_DIR/soak_m10_72h.json"
RECEIPTS_DIR="$STATE_DIR/soak_m10_receipts"
INTERVAL="10min"
ITERATIONS="10"
CONCURRENCY="2"
MAX_HOURS="72"
PYTHON="$REPO/.venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
  PYTHON="$(command -v python3 || true)"
fi
DRY_RUN=0
UNINSTALL=0

usage() {
  cat <<EOF
usage: $(basename "$0") [--interval RATE] [--iterations N] [--concurrency N] [--max-hours H] [--checkpoint PATH] [--dry-run] [--uninstall]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --interval) INTERVAL="$2"; shift 2 ;;
    --iterations) ITERATIONS="$2"; shift 2 ;;
    --concurrency) CONCURRENCY="$2"; shift 2 ;;
    --max-hours) MAX_HOURS="$2"; shift 2 ;;
    --checkpoint) CHECKPOINT="$2"; shift 2 ;;
    --receipts-dir) RECEIPTS_DIR="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$PYTHON" || ! -x "$PYTHON" ]]; then
  echo "python3 not found" >&2
  exit 1
fi

UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVICE="$UNIT_DIR/mandala-kvm-soak.service"
TIMER="$UNIT_DIR/mandala-kvm-soak.timer"

render_service() {
  cat <<EOF
[Unit]
Description=Mandala M10 Lakshmi-throttled Firecracker KVM soak batch (72h rolling)
Documentation=file://$REPO/tools/soak_firecracker_m10.py

[Service]
Type=oneshot
WorkingDirectory=$REPO
Environment=PYTHONPATH=$REPO
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Nice=10
IOSchedulingClass=best-effort
TimeoutStartSec=120
ExecStart="$PYTHON" "$REPO/tools/soak_firecracker_m10.py" --iterations $ITERATIONS --concurrency $CONCURRENCY --lakshmi-gate --max-hours $MAX_HOURS --checkpoint-file "$CHECKPOINT" --save-receipts-dir "$RECEIPTS_DIR"
EOF
}

render_timer() {
  cat <<EOF
[Unit]
Description=Run Mandala M10 Firecracker KVM soak every $INTERVAL (Lakshmi-throttled 72h)

[Timer]
OnBootSec=3min
OnUnitActiveSec=$INTERVAL
RandomizedDelaySec=15s
Persistent=false
Unit=mandala-kvm-soak.service

[Install]
WantedBy=timers.target
EOF
}

if [[ "$DRY_RUN" == "1" ]]; then
  echo "== $SERVICE =="
  render_service
  echo
  echo "== $TIMER =="
  render_timer
  exit 0
fi

if [[ "$UNINSTALL" == "1" ]]; then
  systemctl --user disable --now mandala-kvm-soak.timer 2>/dev/null || true
  rm -f "$SERVICE" "$TIMER"
  systemctl --user daemon-reload
  echo "removed mandala-kvm-soak timer and service"
  exit 0
fi

mkdir -p "$UNIT_DIR" "$STATE_DIR" "$RECEIPTS_DIR"
render_service > "$SERVICE"
render_timer > "$TIMER"
systemctl --user daemon-reload
systemctl --user enable --now mandala-kvm-soak.timer
systemctl --user list-timers mandala-kvm-soak.timer --no-pager
