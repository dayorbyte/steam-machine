#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"

mkdir -p "${SYSTEMD_USER_DIR}"

ln -sf "${SCRIPT_DIR}/systemd/trmnl-display.service" "${SYSTEMD_USER_DIR}/trmnl-display.service"
ln -sf "${SCRIPT_DIR}/systemd/trmnl-display.timer" "${SYSTEMD_USER_DIR}/trmnl-display.timer"

# Ensure user services keep running in Gaming Mode and when logged out
loginctl enable-linger "${USER}" 2>/dev/null || true

systemctl --user daemon-reload
systemctl --user enable --now trmnl-display.timer

echo "Enabled trmnl-display.timer:"
systemctl --user list-timers trmnl-display.timer --no-pager
