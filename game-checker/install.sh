#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
CONFIG_DIR="${HOME}/.config/game-checker"
STATE_DIR="${HOME}/.local/state/game-checker"
ENV_FILE="${CONFIG_DIR}/env"

mkdir -p "${SYSTEMD_USER_DIR}" "${CONFIG_DIR}" "${STATE_DIR}"

if [[ ! -f "${ENV_FILE}" ]]; then
  cp "${SCRIPT_DIR}/config.env.example" "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  echo "Created ${ENV_FILE} (chmod 600)."
  echo "Edit it with NOTION_TOKEN, IGDB_CLIENT_ID, and IGDB_CLIENT_SECRET, then re-run this script."
else
  chmod 600 "${ENV_FILE}"
fi

ln -sf "${SCRIPT_DIR}/systemd/game-checker.service" "${SYSTEMD_USER_DIR}/game-checker.service"
ln -sf "${SCRIPT_DIR}/systemd/game-checker.timer" "${SYSTEMD_USER_DIR}/game-checker.timer"

systemctl --user daemon-reload

if grep -q "replace_me" "${ENV_FILE}"; then
  echo "Units linked, but ${ENV_FILE} still has placeholder credentials."
  echo "Fill in your tokens, test with:"
  echo "  python3 ${SCRIPT_DIR}/check_games.py --dry-run"
  echo "Then enable the timer with:"
  echo "  systemctl --user enable --now game-checker.timer"
else
  systemctl --user enable --now game-checker.timer
  echo "Enabled game-checker.timer:"
  systemctl --user list-timers game-checker.timer --no-pager
fi
