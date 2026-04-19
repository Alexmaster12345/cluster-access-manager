#!/usr/bin/env bash
# Cluster Access Manager — Host Client Installer
# Installs PAM integration on a Linux host.
# Usage: sudo bash install.sh --url http://scheduler:8090 --key <api_key> [--host host01]

set -euo pipefail

SCHEDULER_URL=""
API_KEY=""
HOST_NAME=""
CAM_DIR="/etc/cam"
PAM_SCRIPT="/usr/local/bin/cam-check"
PAM_SERVICE="sshd"
FAIL_OPEN=true   # if scheduler is unreachable, allow login (prevents lockout)

usage() {
  echo "Usage: sudo bash install.sh --url <scheduler_url> --key <api_key> [--host <hostname>] [--fail-closed]"
  echo ""
  echo "  --url          Scheduler URL, e.g. http://10.0.0.1:8090"
  echo "  --key          Host API key (generated when you added the host)"
  echo "  --host         Override hostname (default: \$(hostname))"
  echo "  --fail-closed  Deny access if scheduler is unreachable (default: fail-open)"
  exit 1
}

# ── Parse args ────────────────────────────────────────────────────────────────
while [[ $# -gt 0 ]]; do
  case "$1" in
    --url)        SCHEDULER_URL="$2"; shift 2;;
    --key)        API_KEY="$2"; shift 2;;
    --host)       HOST_NAME="$2"; shift 2;;
    --fail-closed) FAIL_OPEN=false; shift;;
    *) usage;;
  esac
done

[[ -z "$SCHEDULER_URL" || -z "$API_KEY" ]] && usage
[[ $EUID -ne 0 ]] && { echo "Error: run as root"; exit 1; }

HOST_NAME="${HOST_NAME:-$(hostname)}"

echo "==> Installing Cluster Access Manager host client"
echo "    Host:      $HOST_NAME"
echo "    Scheduler: $SCHEDULER_URL"
echo "    Fail mode: $([ "$FAIL_OPEN" = true ] && echo open || echo closed)"
echo ""

# ── Install Python3 / curl ────────────────────────────────────────────────────
if ! command -v python3 &>/dev/null; then
  echo "==> Installing python3..."
  if command -v dnf &>/dev/null; then dnf install -y python3
  elif command -v apt-get &>/dev/null; then apt-get install -y python3
  else echo "ERROR: Cannot install python3"; exit 1; fi
fi

# ── Write config ──────────────────────────────────────────────────────────────
echo "==> Writing config to $CAM_DIR/config.json"
mkdir -p "$CAM_DIR"
chmod 700 "$CAM_DIR"
cat > "$CAM_DIR/config.json" <<EOF
{
  "scheduler_url": "$SCHEDULER_URL",
  "host_name": "$HOST_NAME",
  "api_key": "$API_KEY",
  "timeout": 5
}
EOF
chmod 600 "$CAM_DIR/config.json"

# ── Install check script ──────────────────────────────────────────────────────
SCRIPT_DIR="$(dirname "$(realpath "$0")")"
echo "==> Installing check script to $PAM_SCRIPT"
cp "$SCRIPT_DIR/check_access.py" "$PAM_SCRIPT"
chmod 755 "$PAM_SCRIPT"

# ── Configure PAM ─────────────────────────────────────────────────────────────
PAM_FILE="/etc/pam.d/$PAM_SERVICE"
PAM_LINE="account required pam_exec.so seteuid $PAM_SCRIPT"

if [[ ! -f "$PAM_FILE" ]]; then
  echo "WARNING: $PAM_FILE not found — skipping PAM config"
  echo "Manually add this line to your PAM config:"
  echo "  $PAM_LINE"
else
  if grep -q "cam-check\|check_access" "$PAM_FILE"; then
    echo "==> PAM already configured in $PAM_FILE (skipping)"
  else
    echo "==> Backing up $PAM_FILE → ${PAM_FILE}.bak"
    cp "$PAM_FILE" "${PAM_FILE}.bak"

    echo "==> Adding CAM to $PAM_FILE"
    # Insert after the first 'account' line
    sed -i "/^account/a $PAM_LINE" "$PAM_FILE"
    echo "    Added: $PAM_LINE"
  fi
fi

# ── Test connection ───────────────────────────────────────────────────────────
echo ""
echo "==> Testing scheduler connection..."
if python3 -c "
import json, urllib.request
req = urllib.request.Request(
    '$SCHEDULER_URL/api/health',
    headers={'X-API-Key': '$API_KEY'}
)
try:
    r = urllib.request.urlopen(req, timeout=5)
    print('    OK — ' + r.read().decode())
except Exception as e:
    print('    WARNING: ' + str(e))
    print('    (Make sure the scheduler is running and reachable)')
" 2>&1; then :; fi

echo ""
echo "==> Installation complete!"
echo ""
echo "To verify PAM integration, try:"
echo "  sudo -u <username> python3 $PAM_SCRIPT"
echo ""
echo "To uninstall:"
echo "  sudo bash uninstall.sh"
