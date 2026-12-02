#!/usr/bin/env bash
# Install 24/7 VPS gate-lite 72h churn soak + M9 dual-verified billing mirror user timers.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
STATE_DIR="${MANDALA_VPS_STATE_DIR:-$HOME/.local/state/mandala}"
CHECKPOINT="$STATE_DIR/vps_soak_72h.json"
RECEIPTS_DIR="$STATE_DIR/vps_soak_receipts"
BILLING_MIRROR="$STATE_DIR/vps_billing_mirror.json"
BILLING_SUMMARY="$STATE_DIR/vps_billing_summary.json"
BILLING_HISTORY="$STATE_DIR/vps_billing_mirror_history.jsonl"
INTERVAL="10min"
BILLING_INTERVAL="15min"
ITERATIONS="10"
MAX_HOURS="72"
PYTHON="$REPO/.venv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
  PYTHON="$(command -v python3 || true)"
fi

UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$UNIT_DIR" "$STATE_DIR" "$RECEIPTS_DIR"

cat >"$UNIT_DIR/mandala-vps-soak.service" <<EOF
[Unit]
Description=Mandala VPS 24/7 gate-lite (bwrap-landlock-v1 + bwrap-egress-v1) 72h churn soak

[Service]
Type=oneshot
WorkingDirectory=$REPO
Environment=PYTHONPATH=$REPO
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Nice=10
TimeoutStartSec=120
ExecStart="$PYTHON" "$REPO/tools/soak_gatelite_vps.py" --iterations $ITERATIONS --max-hours $MAX_HOURS --checkpoint-file "$CHECKPOINT" --save-receipts-dir "$RECEIPTS_DIR"
EOF

cat >"$UNIT_DIR/mandala-vps-soak.timer" <<EOF
[Unit]
Description=Run Mandala VPS gate-lite churn soak every $INTERVAL (72h rolling)

[Timer]
OnBootSec=2min
OnUnitActiveSec=$INTERVAL
RandomizedDelaySec=15s
Persistent=false
Unit=mandala-vps-soak.service

[Install]
WantedBy=timers.target
EOF

cat >"$UNIT_DIR/mandala-billing-mirror.service" <<EOF
[Unit]
Description=Mandala VPS M9 Dual-Verified CPR 0.5 Billing Statement Mirror

[Service]
Type=oneshot
WorkingDirectory=$REPO
Environment=PYTHONPATH=$REPO
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Nice=10
TimeoutStartSec=120
ExecStart="$PYTHON" "$REPO/tools/vps_billing_mirror.py" --receipts-dir "$RECEIPTS_DIR" --require-rust --allow-empty --out-json "$BILLING_MIRROR" --summary-out-json "$BILLING_SUMMARY" --history-jsonl "$BILLING_HISTORY"
EOF

cat >"$UNIT_DIR/mandala-billing-mirror.timer" <<EOF
[Unit]
Description=Refresh Mandala VPS M9 Dual-Verified Billing Statement Mirror every $BILLING_INTERVAL

[Timer]
OnBootSec=3min
OnUnitActiveSec=$BILLING_INTERVAL
Persistent=false
Unit=mandala-billing-mirror.service

[Install]
WantedBy=timers.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now mandala-vps-soak.timer mandala-billing-mirror.timer
systemctl --user list-timers mandala-vps-soak.timer mandala-billing-mirror.timer --no-pager
