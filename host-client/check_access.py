#!/usr/bin/env python3
"""
Cluster Access Manager — Host Client
Called by PAM via pam_exec to validate SSH login requests.

PAM sets: PAM_USER, PAM_SERVICE, PAM_TYPE
This script reads the host config, contacts the CAM API,
and exits 0 (allow) or 1 (deny).
"""
import json
import os
import socket
import sys
import urllib.error
import urllib.request

CONFIG_FILE = "/etc/cam/config.json"
DEFAULT_CONFIG = {
    "scheduler_url": "http://localhost:8090",
    "host_name": "",      # defaults to socket.gethostname()
    "api_key": "",
    "timeout": 5,
}


def load_config() -> dict:
    cfg = DEFAULT_CONFIG.copy()
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE) as f:
                cfg.update(json.load(f))
        except Exception as e:
            _deny(f"Failed to read {CONFIG_FILE}: {e}")
    return cfg


def _deny(message: str) -> None:
    print(f"[cam] Access denied: {message}", file=sys.stderr)
    sys.exit(1)


def _allow(message: str) -> None:
    print(f"[cam] Access granted: {message}", file=sys.stderr)
    sys.exit(0)


def main() -> None:
    pam_type = os.environ.get("PAM_TYPE", "")
    # Only intercept account or auth phase — skip other PAM types
    if pam_type not in ("account", "auth", ""):
        sys.exit(0)

    pam_user = os.environ.get("PAM_USER", "").strip()
    if not pam_user:
        _deny("PAM_USER not set")

    # Always allow root (emergency access)
    if pam_user == "root":
        sys.exit(0)

    cfg = load_config()

    host_name = cfg.get("host_name") or socket.gethostname()
    scheduler_url = cfg["scheduler_url"].rstrip("/")
    api_key = cfg.get("api_key", "")
    timeout = int(cfg.get("timeout", 5))

    if not api_key:
        _deny("No API key configured in /etc/cam/config.json")

    payload = json.dumps({"host": host_name, "user": pam_user}).encode()
    req = urllib.request.Request(
        f"{scheduler_url}/api/check-access",
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-API-Key": api_key,
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        _deny(f"Scheduler error {e.code}: {body}")
    except Exception as e:
        # Fail-open: if scheduler is unreachable, allow access to prevent lockout
        print(f"[cam] WARNING: scheduler unreachable ({e}) — failing open", file=sys.stderr)
        sys.exit(0)

    if data.get("allowed"):
        _allow(data.get("message", "reservation valid"))
    else:
        msg = data.get("message", "no active reservation")
        current = data.get("current_user")
        avail = data.get("available_at")
        if current:
            msg += f"\nCurrently in use by: {current}"
        if avail:
            msg += f"\nAvailable at: {avail}"
        _deny(msg)


if __name__ == "__main__":
    main()
