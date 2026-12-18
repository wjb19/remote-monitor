#!/usr/bin/env bash
# Create a locked-down SSH user on the hub that can ONLY forward the dashboard
# port (127.0.0.1:8080) for the Remote Monitor Field Android app.
#
# Usage:
#   sudo ./scripts/setup-tunnel-user.sh "ssh-ed25519 AAAA... rmlab-field"
#   sudo ./scripts/setup-tunnel-user.sh /path/to/id_ed25519.pub
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "error: run with sudo" >&2
  exit 2
fi

TUNNEL_USER="${RMLAB_TUNNEL_USER:-rmlab-tunnel}"
DASH_PORT="${RMLAB_PORT:-8080}"
PUBKEY_ARG="${1:-}"

if ! id "$TUNNEL_USER" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "/home/${TUNNEL_USER}" --shell /usr/sbin/nologin "$TUNNEL_USER"
  passwd -l "$TUNNEL_USER" >/dev/null 2>&1 || true
  echo "Created locked-down user ${TUNNEL_USER}."
else
  usermod --shell /usr/sbin/nologin "$TUNNEL_USER"
  echo "User ${TUNNEL_USER} already exists (shell ensured nologin)."
fi

SSH_DIR="/home/${TUNNEL_USER}/.ssh"
AUTH_KEYS="${SSH_DIR}/authorized_keys"
install -d -m 0700 -o "$TUNNEL_USER" -g "$TUNNEL_USER" "$SSH_DIR"
touch "$AUTH_KEYS"
chown "${TUNNEL_USER}:${TUNNEL_USER}" "$AUTH_KEYS"
chmod 0600 "$AUTH_KEYS"

if [[ -n "$PUBKEY_ARG" ]]; then
  if [[ -f "$PUBKEY_ARG" ]]; then
    PUBKEY="$(head -n 1 "$PUBKEY_ARG" | tr -d '\r')"
  else
    PUBKEY="$(printf '%s' "$PUBKEY_ARG" | tr -d '\r')"
  fi
  if [[ -n "$PUBKEY" ]]; then
    if ! grep -qxF "$PUBKEY" "$AUTH_KEYS"; then
      printf '%s\n' "$PUBKEY" >> "$AUTH_KEYS"
      chown "${TUNNEL_USER}:${TUNNEL_USER}" "$AUTH_KEYS"
      echo "Added public key to ${AUTH_KEYS}."
    else
      echo "Public key already present in ${AUTH_KEYS}."
    fi
  fi
else
  echo "No public key argument supplied. Append your phone's public key to ${AUTH_KEYS}."
fi

CONF="/etc/ssh/sshd_config.d/99-rmlab-tunnel.conf"
cat > "$CONF" <<EOF
# Managed by remote-monitor/scripts/setup-tunnel-user.sh
Match User ${TUNNEL_USER}
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    AllowTcpForwarding local
    PermitOpen 127.0.0.1:${DASH_PORT}
    GatewayPorts no
    X11Forwarding no
    AllowAgentForwarding no
    PermitTTY no
    ForceCommand /usr/sbin/nologin
EOF
chmod 0644 "$CONF"

sshd -t
if systemctl is-active --quiet ssh; then
  systemctl reload ssh
elif systemctl is-active --quiet sshd; then
  systemctl reload sshd
fi
echo "SSH tunnel user ${TUNNEL_USER} configured (PermitOpen 127.0.0.1:${DASH_PORT})."
