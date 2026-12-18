#!/usr/bin/env bash
# Deploy the zero-dependency Python 3 station agent to a Linux device (e.g. Raspberry Pi).
#
# Usage:
#   ./scripts/deploy-station.sh <user@host> <station_id> [hub_url] [token]
#
# Example:
#   RMLAB_STATION_TOKEN='...' ./scripts/deploy-station.sh pi@192.168.1.42 garden-pi http://192.168.1.12:8080
set -euo pipefail

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 <user@host> <station_id> [hub_url] [token]" >&2
  exit 2
fi

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TARGET="$1"
STATION_ID="$2"
HUB_URL="${3:-${RMLAB_HUB_URL:-http://$(hostname -I | awk '{print $1}'):8080}}"
TOKEN="${4:-${RMLAB_STATION_TOKEN:-}}"
INTERVAL_S="${RMLAB_INTERVAL_S:-15}"

echo "Deploying rmlab station agent to $TARGET (station=$STATION_ID hub=$HUB_URL)..."

scp "$ROOT/services/station_agent/agent.py" "$TARGET:/tmp/rmlab-station-agent.py"
scp "$ROOT/services/station_agent/rmlab-station.service" "$TARGET:/tmp/rmlab-station.service"

# Upload env file with restricted permissions so the token stays out of remote shell args.
TMP_ENV="$(mktemp)"
trap 'rm -f "$TMP_ENV"' EXIT
chmod 600 "$TMP_ENV"
{
  printf 'RMLAB_HUB_URL=%s\n' "$HUB_URL"
  printf 'RMLAB_STATION_ID=%s\n' "$STATION_ID"
  printf 'RMLAB_STATION_TOKEN=%s\n' "$TOKEN"
  printf 'RMLAB_INTERVAL_S=%s\n' "$INTERVAL_S"
} > "$TMP_ENV"
scp "$TMP_ENV" "$TARGET:/tmp/rmlab-station.env"

ssh "$TARGET" 'bash -s' <<'EOF'
set -euo pipefail
sudo mkdir -p /opt/rmlab /etc/rmlab
sudo install -m 0755 /tmp/rmlab-station-agent.py /opt/rmlab/station_agent.py
sudo install -m 0644 /tmp/rmlab-station.service /etc/systemd/system/rmlab-station.service
sudo install -m 0600 -o root -g root /tmp/rmlab-station.env /etc/rmlab/station.env
rm -f /tmp/rmlab-station-agent.py /tmp/rmlab-station.service /tmp/rmlab-station.env
sudo systemctl daemon-reload
sudo systemctl enable --now rmlab-station.service
sudo systemctl --no-pager -n 10 status rmlab-station.service || true
EOF
