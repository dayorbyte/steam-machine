#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
CONFIG_DIR="${HOME}/.config/tv-checker"
ENV_FILE="${CONFIG_DIR}/env"

mkdir -p "${SYSTEMD_USER_DIR}" "${CONFIG_DIR}"

if [[ ! -f "${ENV_FILE}" ]]; then
  cp "${SCRIPT_DIR}/config.env.example" "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  echo "Created ${ENV_FILE} (chmod 600)."
  echo "Edit it with your NOTION_TOKEN and TMDB_TOKEN, then re-run this script or enable the timer."
else
  chmod 600 "${ENV_FILE}"
fi

ln -sf "${SCRIPT_DIR}/systemd/tv-checker.service" "${SYSTEMD_USER_DIR}/tv-checker.service"
ln -sf "${SCRIPT_DIR}/systemd/tv-checker.timer" "${SYSTEMD_USER_DIR}/tv-checker.timer"

systemctl --user daemon-reload

if grep -q "replace_me" "${ENV_FILE}"; then
  echo "Units linked, but ${ENV_FILE} still has placeholder tokens."
  echo "Fill in NOTION_TOKEN and TMDB_TOKEN, test with:"
  echo "  python3 ${SCRIPT_DIR}/check_shows.py --dry-run"
  echo "Then enable the timer with:"
  echo "  systemctl --user enable --now tv-checker.timer"
else
  systemctl --user enable --now tv-checker.timer
  echo "Enabled tv-checker.timer:"
  systemctl --user list-timers tv-checker.timer --no-pager
fi
