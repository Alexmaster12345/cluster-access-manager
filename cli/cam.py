#!/usr/bin/env python3
"""
cam — Cluster Access Manager CLI
Usage:
  cam reserve <host_or_group> <start_hour> <end_hour> [--date YYYY-MM-DD]
  cam cancel <reservation_id>
  cam show <host>
  cam list-hosts [--group GROUP]
  cam whoami
  cam config set-url <url>
  cam config set-user <username>
  cam config show
"""
from __future__ import annotations
import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta, date

CONFIG_FILE = os.path.expanduser("~/.config/cam/config.json")
DEFAULT_CFG = {
    "scheduler_url": "http://localhost:8090",
    "username": "",
    "admin_key": "",
}


# ── Config ────────────────────────────────────────────────────────────────────

def load_cfg() -> dict:
    cfg = DEFAULT_CFG.copy()
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE) as f:
                cfg.update(json.load(f))
        except Exception:
            pass
    return cfg


def save_cfg(cfg: dict) -> None:
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)
    print(f"Config saved to {CONFIG_FILE}")


# ── HTTP helpers ──────────────────────────────────────────────────────────────

def _request(method: str, url: str, body: dict = None,
             admin_key: str = "") -> dict:
    data = json.dumps(body).encode() if body else None
    headers = {"Content-Type": "application/json"}
    if admin_key:
        headers["X-Admin-Key"] = admin_key
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read())
            msg = err.get("message") or err.get("error") or str(e)
        except Exception:
            msg = str(e)
        die(f"Error {e.code}: {msg}")
    except Exception as e:
        die(f"Cannot reach scheduler: {e}")


def die(msg: str) -> None:
    print(f"\033[31mError:\033[0m {msg}", file=sys.stderr)
    sys.exit(1)


def ok(msg: str) -> None:
    print(f"\033[32m✓\033[0m {msg}")


def info(msg: str) -> None:
    print(f"\033[34m→\033[0m {msg}")


# ── Formatting ────────────────────────────────────────────────────────────────

def fmt_dt(iso: str) -> str:
    if not iso:
        return "—"
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return d.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return iso


def fmt_host_row(h: dict) -> str:
    st = h.get("current_status", h.get("status", ""))
    color = {"available": "\033[32m", "reserved": "\033[33m",
             "offline": "\033[90m", "maintenance": "\033[33m"}.get(st, "")
    reset = "\033[0m"
    user = f" (by {h['current_user']})" if h.get("current_user") else ""
    until = f" until {fmt_dt(h.get('available_at'))}" if h.get("available_at") else ""
    grp = f" [{h['group_name']}]" if h.get("group_name") else ""
    return (f"  {h['name']:<14} {h['hostname']:<20} {color}{st:<12}{reset}"
            f"{grp}{user}{until}")


# ── Commands ──────────────────────────────────────────────────────────────────

def cmd_reserve(args, cfg: dict) -> None:
    username = cfg.get("username") or die("Set username first: cam config set-user <name>")
    url = cfg["scheduler_url"]

    host_or_group = args.host_or_group
    start_hour = int(args.start_hour)
    end_hour = int(args.end_hour)

    if not (0 <= start_hour <= 23 and 0 <= end_hour <= 24):
        die("Hours must be 0–23 (start) and 1–24 (end)")
    if end_hour <= start_hour:
        die("End hour must be greater than start hour")

    target_date = date.today() if not args.date else date.fromisoformat(args.date)
    start_dt = datetime(target_date.year, target_date.month, target_date.day,
                        start_hour, 0, tzinfo=timezone.utc)
    end_dt = datetime(target_date.year, target_date.month, target_date.day,
                      end_hour % 24, 0, tzinfo=timezone.utc)
    if end_hour == 24:
        end_dt = start_dt.replace(hour=0, minute=0) + timedelta(days=1)

    # Determine host vs group
    hosts_data = _request("GET", f"{url}/api/hosts")
    known_hosts = {h["name"] for h in hosts_data}
    groups_data = _request("GET", f"{url}/api/groups")
    known_groups = set(groups_data)

    body = {
        "username": username,
        "start_time": start_dt.isoformat(),
        "end_time": end_dt.isoformat(),
        "notes": getattr(args, "notes", "") or "",
    }

    if host_or_group in known_hosts:
        body["host"] = host_or_group
        target_label = host_or_group
    elif host_or_group in known_groups:
        body["group"] = host_or_group
        target_label = f"group:{host_or_group}"
    else:
        # Try as host anyway
        body["host"] = host_or_group
        target_label = host_or_group

    info(f"Reserving {target_label} for {username} "
         f"on {target_date} {start_hour:02d}:00–{end_hour:02d}:00 UTC")

    data = _request("POST", f"{url}/api/reservations", body)
    ok(f"Reservation #{data['id']} — {data['host']} for {username} "
       f"({start_hour:02d}:00–{end_hour:02d}:00 UTC)")


def cmd_cancel(args, cfg: dict) -> None:
    url = cfg["scheduler_url"]
    username = cfg.get("username", "")
    res_id = args.reservation_id

    # Get reservation first to show info
    r = _request("GET", f"{url}/api/reservations/{res_id}")
    info(f"Cancelling reservation #{res_id}: {r.get('host_name')} for {r.get('username')} "
         f"({fmt_dt(r.get('start_time'))} – {fmt_dt(r.get('end_time'))})")

    if not username and not cfg.get("admin_key"):
        username = input("Your username: ").strip()

    body = {"username": username} if username else {}
    headers = {}
    if cfg.get("admin_key"):
        headers["X-Admin-Key"] = cfg["admin_key"]

    data = _request("DELETE", f"{url}/api/reservations/{res_id}", body)
    if data.get("ok"):
        ok(f"Reservation #{res_id} cancelled")
    else:
        die("Failed to cancel")


def cmd_show(args, cfg: dict) -> None:
    url = cfg["scheduler_url"]
    host_name = args.host

    # Find host
    hosts = _request("GET", f"{url}/api/hosts")
    host = next((h for h in hosts if h["name"] == host_name), None)
    if not host:
        die(f"Host '{host_name}' not found")

    st = host.get("current_status", host.get("status", ""))
    print(f"\n  Host:     {host['name']}")
    print(f"  Address:  {host['hostname']}:{host['port']}")
    print(f"  Group:    {host.get('group_name') or '—'}")
    print(f"  OS:       {host.get('os') or '—'}")
    print(f"  Status:   {st}", end="")
    if host.get("current_user"):
        print(f"  (user: {host['current_user']}, until: {fmt_dt(host.get('available_at'))})", end="")
    print()

    # Upcoming reservations
    now = datetime.now(timezone.utc)
    reservations = _request("GET", f"{url}/api/reservations?host_id={host['id']}&status=active")
    upcoming = [r for r in reservations if datetime.fromisoformat(
        r["end_time"].replace("Z", "+00:00")) > now]

    if upcoming:
        print(f"\n  Upcoming reservations:")
        print(f"  {'#':<6} {'User':<16} {'Start':<18} {'End':<18}")
        print(f"  {'-'*58}")
        for r in upcoming:
            print(f"  {r['id']:<6} {r['username']:<16} "
                  f"{fmt_dt(r['start_time']):<18} {fmt_dt(r['end_time']):<18}")
    else:
        print("\n  No upcoming reservations")
    print()


def cmd_list_hosts(args, cfg: dict) -> None:
    url = cfg["scheduler_url"]
    hosts = _request("GET", f"{url}/api/hosts")

    group_filter = getattr(args, "group", None)
    if group_filter:
        hosts = [h for h in hosts if h.get("group_name") == group_filter]

    if not hosts:
        print("No hosts found")
        return

    # Group by group_name
    groups: dict = {}
    for h in hosts:
        g = h.get("group_name") or "(ungrouped)"
        groups.setdefault(g, []).append(h)

    print()
    for g, hs in sorted(groups.items()):
        print(f"  \033[34m{g}\033[0m")
        print(f"  {'Name':<14} {'Hostname':<20} {'Status':<12} {'Info'}")
        print(f"  {'-'*60}")
        for h in hs:
            print(fmt_host_row(h))
        print()


def cmd_whoami(args, cfg: dict) -> None:
    username = cfg.get("username")
    if not username:
        print("Username not set. Run: cam config set-user <name>")
        return
    url = cfg["scheduler_url"]
    print(f"\n  Username:  {username}")
    print(f"  Scheduler: {url}")

    # My active reservations
    reservations = _request("GET", f"{url}/api/reservations?username={username}&status=active")
    now = datetime.now(timezone.utc)
    mine = [r for r in reservations
            if datetime.fromisoformat(r["end_time"].replace("Z", "+00:00")) > now]
    if mine:
        print(f"\n  Your reservations:")
        for r in mine:
            now_ts = datetime.now(timezone.utc)
            start = datetime.fromisoformat(r["start_time"].replace("Z", "+00:00"))
            active = start <= now_ts
            marker = "▶ " if active else "  "
            print(f"  {marker}#{r['id']}: {r['host_name']:<14} "
                  f"{fmt_dt(r['start_time'])} – {fmt_dt(r['end_time'])}")
    else:
        print("\n  No active or upcoming reservations")
    print()


def cmd_config(args, cfg: dict) -> None:
    sub = args.subcommand

    if sub == "show":
        print(f"\n  Scheduler URL: {cfg['scheduler_url']}")
        print(f"  Username:      {cfg.get('username') or '(not set)'}")
        print(f"  Admin key:     {'(set)' if cfg.get('admin_key') else '(not set)'}")
        print(f"  Config file:   {CONFIG_FILE}\n")

    elif sub == "set-url":
        cfg["scheduler_url"] = args.value.rstrip("/")
        save_cfg(cfg)

    elif sub == "set-user":
        cfg["username"] = args.value
        save_cfg(cfg)

    elif sub == "set-admin-key":
        cfg["admin_key"] = args.value
        save_cfg(cfg)

    else:
        die(f"Unknown config subcommand: {sub}")


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        prog="cam",
        description="Cluster Access Manager — SSH Host Scheduler CLI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  cam list-hosts
  cam list-hosts --group gpu-hosts
  cam reserve host03 14 16
  cam reserve gpu-hosts 09 12 --date 2026-04-21
  cam show host03
  cam cancel 25
  cam whoami
  cam config set-url http://10.0.0.1:8090
  cam config set-user alice
        """,
    )
    sub = parser.add_subparsers(dest="command")

    # reserve
    p_res = sub.add_parser("reserve", help="Reserve a host or group")
    p_res.add_argument("host_or_group", help="Host name or group name")
    p_res.add_argument("start_hour", type=int, help="Start hour (0–23, UTC)")
    p_res.add_argument("end_hour", type=int, help="End hour (1–24, UTC)")
    p_res.add_argument("--date", help="Date YYYY-MM-DD (default: today)")
    p_res.add_argument("--notes", help="Optional notes")

    # cancel
    p_can = sub.add_parser("cancel", help="Cancel a reservation")
    p_can.add_argument("reservation_id", type=int, help="Reservation ID")

    # show
    p_show = sub.add_parser("show", help="Show host schedule")
    p_show.add_argument("host", help="Host name")

    # list-hosts
    p_lh = sub.add_parser("list-hosts", help="List all hosts")
    p_lh.add_argument("--group", help="Filter by group name")

    # whoami
    sub.add_parser("whoami", help="Show your reservations")

    # config
    p_cfg = sub.add_parser("config", help="Manage CLI config")
    cfg_sub = p_cfg.add_subparsers(dest="subcommand")
    cfg_sub.add_parser("show")
    p_url = cfg_sub.add_parser("set-url")
    p_url.add_argument("value")
    p_usr = cfg_sub.add_parser("set-user")
    p_usr.add_argument("value")
    p_adm = cfg_sub.add_parser("set-admin-key")
    p_adm.add_argument("value")

    args = parser.parse_args()
    cfg = load_cfg()

    dispatch = {
        "reserve": cmd_reserve,
        "cancel": cmd_cancel,
        "show": cmd_show,
        "list-hosts": cmd_list_hosts,
        "whoami": cmd_whoami,
        "config": cmd_config,
    }

    if not args.command:
        parser.print_help()
        sys.exit(0)

    fn = dispatch.get(args.command)
    if fn:
        fn(args, cfg)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
