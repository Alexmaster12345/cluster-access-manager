#!/usr/bin/env bash
# Cluster Access Manager — Host Client Uninstaller
set -euo pipefail
[[ $EUID -ne 0 ]] && { echo "Error: run as root"; exit 1; }

PAM_SCRIPT="/usr/local/bin/cam-check"
CAM_DIR="/etc/cam"
PAM_SERVICE="sshd"
PAM_FILE="/etc/pam.d/$PAM_SERVICE"

echo "==> Removing Cluster Access Manager host client"

[[ -f "$PAM_SCRIPT" ]] && { rm -f "$PAM_SCRIPT"; echo "Removed $PAM_SCRIPT"; }
[[ -d "$CAM_DIR" ]]    && { rm -rf "$CAM_DIR";   echo "Removed $CAM_DIR"; }

if [[ -f "$PAM_FILE" ]] && grep -q "cam-check\|check_access" "$PAM_FILE"; then
  sed -i '/cam-check\|check_access/d' "$PAM_FILE"
  echo "Removed CAM line from $PAM_FILE"
fi

echo "==> Done"
