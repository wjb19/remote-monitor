#!/usr/bin/env bash
# One-shot installer for the Remote Monitor Lab generic station agent.
# Installs agent.py, systemd service, /etc/rmlab/station.env, and (unless
# RMLAB_INSTALL_SSH_KEY=0) appends the hub's public SSH key to the invoking
# user's authorized_keys so the hub can SSH in without a password.
#
# Usage:
#   curl -fsSL http://<hub>:8080/api/station-agent/install.sh | \
#     sudo RMLAB_HUB_URL='http://<hub>:8080' RMLAB_STATION_ID='<id>' \
#          RMLAB_STATION_TOKEN='<token>' RMLAB_SSH_USER="$USER" bash
set -euo pipefail

HUB_URL="${RMLAB_HUB_URL:-}"
STATION_ID="${RMLAB_STATION_ID:-}"
TOKEN="${RMLAB_STATION_TOKEN:-}"
INTERVAL_S="${RMLAB_INTERVAL_S:-15}"
INSTALL_SSH_KEY="${RMLAB_INSTALL_SSH_KEY:-1}"
SSH_USER="${RMLAB_SSH_USER:-${SUDO_USER:-${USER:-}}}"

if [[ -z "$HUB_URL" || -z "$STATION_ID" ]]; then
  echo "error: RMLAB_HUB_URL and RMLAB_STATION_ID must be set" >&2
  exit 2
fi

if [[ "$(id -u)" -ne 0 ]]; then
  echo "error: please run with sudo (or as root)" >&2
  exit 2
fi

BASE="${HUB_URL%/}"
echo "Installing rmlab station agent (station=${STATION_ID}, hub=${BASE})..."

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

curl -fsSL "${BASE}/api/station-agent/agent.py" -o "${TMP_DIR}/agent.py"
curl -fsSL "${BASE}/api/station-agent/service" -o "${TMP_DIR}/rmlab-station.service"

mkdir -p /opt/rmlab /etc/rmlab
install -m 0755 "${TMP_DIR}/agent.py" /opt/rmlab/station_agent.py
install -m 0644 "${TMP_DIR}/rmlab-station.service" /etc/systemd/system/rmlab-station.service

umask 077
{
  printf 'RMLAB_HUB_URL=%s\n' "$BASE"
  printf 'RMLAB_STATION_ID=%s\n' "$STATION_ID"
  printf 'RMLAB_STATION_TOKEN=%s\n' "$TOKEN"
  printf 'RMLAB_INTERVAL_S=%s\n' "$INTERVAL_S"
} > /etc/rmlab/station.env
chown root:root /etc/rmlab/station.env
chmod 0600 /etc/rmlab/station.env

if [[ "$INSTALL_SSH_KEY" != "0" && -n "$SSH_USER" ]]; then
  if PUBKEY="$(curl -fsSL "${BASE}/api/station-agent/ssh-key.pub" 2>/dev/null)" && [[ -n "$PUBKEY" ]]; then
    USER_HOME="$(getent passwd "$SSH_USER" | cut -d: -f6 || true)"
    if [[ -n "$USER_HOME" && -d "$USER_HOME" ]]; then
      SSH_DIR="${USER_HOME}/.ssh"
      AUTH_KEYS="${SSH_DIR}/authorized_keys"
      mkdir -p "$SSH_DIR"
      chmod 0700 "$SSH_DIR"
      touch "$AUTH_KEYS"
      chmod 0600 "$AUTH_KEYS"
      if ! grep -qxF "$PUBKEY" "$AUTH_KEYS"; then
        printf '%s\n' "$PUBKEY" >> "$AUTH_KEYS"
        echo "Added hub SSH public key for user ${SSH_USER}."
      else
        echo "Hub SSH public key already present for user ${SSH_USER}."
      fi
      USER_GROUP="$(id -gn "$SSH_USER" 2>/dev/null || echo "$SSH_USER")"
      chown -R "${SSH_USER}:${USER_GROUP}" "$SSH_DIR"
    fi
  else
    echo "Note: hub SSH public key unavailable; skipping authorized_keys." >&2
  fi
fi

systemctl daemon-reload
systemctl enable --now rmlab-station.service
systemctl --no-pager -n 10 status rmlab-station.service || true
