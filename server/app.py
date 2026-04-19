#!/usr/bin/env python3
"""Cluster Access Manager — Central Scheduler Server."""
from __future__ import annotations
import argparse
import logging
import secrets
import sys
import threading
import time
from datetime import datetime, timezone, timedelta
from typing import Optional

from flask import Flask, jsonify, request, Response
from wsgiref.simple_server import make_server, WSGIServer
from socketserver import ThreadingMixIn

from config import Config
from db import DB as PostgresDB
from db_sqlite import DB as SQLiteDB

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False

_db: Optional[DB] = None
_cfg: Optional[Config] = None
logger = logging.getLogger(__name__)


# ── Auth helpers ──────────────────────────────────────────────────────────────

def _is_admin() -> bool:
    return request.headers.get("X-Admin-Key") == _cfg.admin_key


def _host_from_key() -> Optional[dict]:
    key = request.headers.get("X-API-Key", "")
    if not key or not _db:
        return None
    return _db.get_host_by_api_key(key)


# ── Datetime helpers ──────────────────────────────────────────────────────────

def _iso(dt) -> str:
    if dt is None:
        return None
    if hasattr(dt, "isoformat"):
        return dt.isoformat()
    return str(dt)


def _serialize(obj: dict) -> dict:
    return {k: _iso(v) if isinstance(v, datetime) else v for k, v in obj.items()}


# ── CORS ──────────────────────────────────────────────────────────────────────

@app.after_request
def cors(r):
    r.headers["Access-Control-Allow-Origin"] = "*"
    r.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    r.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Admin-Key, X-API-Key"
    return r


# ── Health ────────────────────────────────────────────────────────────────────

@app.route("/api/health")
def health():
    return jsonify({"status": "ok", "time": datetime.now(timezone.utc).isoformat()})


# ── Stats ─────────────────────────────────────────────────────────────────────

@app.route("/api/stats")
def stats():
    if not _db:
        return jsonify({"error": "no db"}), 503
    return jsonify(_db.get_stats())


# ── Hosts ─────────────────────────────────────────────────────────────────────

@app.route("/api/hosts", methods=["GET"])
def list_hosts():
    if not _db:
        return jsonify([])
    now = datetime.now(timezone.utc)
    hosts = _db.list_hosts()
    for h in hosts:
        res = _db.get_active_reservation(h["id"], now)
        if h["status"] != "active":
            h["current_status"] = h["status"]
            h["current_user"] = None
            h["available_at"] = None
        elif res:
            h["current_status"] = "reserved"
            h["current_user"] = res["username"]
            h["available_at"] = _iso(res["end_time"])
        else:
            h["current_status"] = "available"
            h["current_user"] = None
            h["available_at"] = None
    return jsonify([_serialize(h) for h in hosts])


@app.route("/api/hosts/<int:host_id>", methods=["GET"])
def get_host(host_id: int):
    if not _db:
        return jsonify({"error": "no db"}), 503
    h = _db.get_host(host_id)
    if not h:
        return jsonify({"error": "not found"}), 404
    return jsonify(_serialize(h))


@app.route("/api/hosts", methods=["POST"])
def add_host():
    if not _is_admin():
        return jsonify({"error": "admin key required"}), 403
    data = request.get_json(force=True) or {}
    name = data.get("name", "").strip()
    hostname = data.get("hostname", "").strip()
    if not name or not hostname:
        return jsonify({"error": "name and hostname required"}), 400
    api_key = data.get("api_key") or secrets.token_hex(24)
    try:
        host_id = _db.add_host(
            name=name,
            hostname=hostname,
            port=int(data.get("port", 22)),
            group_name=data.get("group_name") or None,
            description=data.get("description", ""),
            os=data.get("os", "Linux"),
            api_key=api_key,
        )
        logger.info("Host added: %s (%s)", name, hostname)
        return jsonify({"id": host_id, "api_key": api_key}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/hosts/<int:host_id>", methods=["PUT"])
def update_host(host_id: int):
    if not _is_admin():
        return jsonify({"error": "admin key required"}), 403
    data = request.get_json(force=True) or {}
    ok = _db.update_host(host_id, **data)
    return jsonify({"ok": ok})


@app.route("/api/hosts/<int:host_id>", methods=["DELETE"])
def delete_host(host_id: int):
    if not _is_admin():
        return jsonify({"error": "admin key required"}), 403
    ok = _db.delete_host(host_id)
    return jsonify({"ok": ok})


@app.route("/api/hosts/<int:host_id>/schedule", methods=["GET"])
def host_schedule(host_id: int):
    if not _db:
        return jsonify([])
    now = datetime.now(timezone.utc)
    reservations = _db.list_reservations(
        host_id=host_id,
        status="active",
        from_time=now,
    )
    return jsonify([_serialize(r) for r in reservations])


# ── Groups ────────────────────────────────────────────────────────────────────

@app.route("/api/groups")
def list_groups():
    if not _db:
        return jsonify([])
    return jsonify(_db.list_groups())


@app.route("/api/groups/<group>/availability", methods=["GET"])
def group_availability(group: str):
    """Find an available host in a group for the requested time window."""
    if not _db:
        return jsonify({"error": "no db"}), 503
    try:
        start = datetime.fromisoformat(request.args["start"])
        end = datetime.fromisoformat(request.args["end"])
    except (KeyError, ValueError):
        return jsonify({"error": "start and end ISO timestamps required"}), 400
    host = _db.find_available_in_group(group, start, end)
    if not host:
        return jsonify({"available": False, "host": None})
    return jsonify({"available": True, "host": _serialize(host)})


# ── Reservations ─────────────────────────────────────────────────────────────

@app.route("/api/reservations", methods=["GET"])
def list_reservations():
    if not _db:
        return jsonify([])
    now = datetime.now(timezone.utc)
    host_id = request.args.get("host_id", type=int)
    username = request.args.get("username")
    status = request.args.get("status", "active")
    show_past = request.args.get("past", "false").lower() == "true"
    from_time = None if show_past else now - timedelta(minutes=1)
    rows = _db.list_reservations(
        host_id=host_id,
        username=username,
        status=status,
        from_time=from_time,
    )
    return jsonify([_serialize(r) for r in rows])


@app.route("/api/reservations", methods=["POST"])
def create_reservation():
    if not _db:
        return jsonify({"error": "no db"}), 503
    data = request.get_json(force=True) or {}
    username = data.get("username", "").strip()
    if not username:
        return jsonify({"error": "username required"}), 400

    host_name = data.get("host", "").strip()
    group_name = data.get("group", "").strip()

    try:
        start = datetime.fromisoformat(data["start_time"])
        end = datetime.fromisoformat(data["end_time"])
    except (KeyError, ValueError):
        return jsonify({"error": "start_time and end_time (ISO format) required"}), 400

    if end <= start:
        return jsonify({"error": "end_time must be after start_time"}), 400
    if (end - start).total_seconds() > 24 * 3600:
        return jsonify({"error": "reservation cannot exceed 24 hours"}), 400

    # Ensure timezone-aware
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)

    # Resolve host
    if group_name and not host_name:
        host = _db.find_available_in_group(group_name, start, end)
        if not host:
            return jsonify({"error": f"No available host in group '{group_name}' for that time"}), 409
    elif host_name:
        host = _db.get_host_by_name(host_name)
        if not host:
            return jsonify({"error": f"Host '{host_name}' not found"}), 404
        if host["status"] != "active":
            return jsonify({"error": f"Host '{host_name}' is {host['status']}"}), 409
    else:
        return jsonify({"error": "host or group required"}), 400

    # Conflict check
    conflicts = _db.get_conflicts(host["id"], start, end)
    if conflicts:
        c = conflicts[0]
        return jsonify({
            "error": "conflict",
            "message": f"Host '{host['name']}' is already reserved by {c['username']} "
                       f"from {_iso(c['start_time'])} to {_iso(c['end_time'])}",
        }), 409

    res_id = _db.create_reservation(
        username=username,
        host_id=host["id"],
        start=start,
        end=end,
        notes=data.get("notes", ""),
    )
    logger.info("Reservation #%d: %s on %s %s→%s", res_id, username, host["name"], start, end)
    return jsonify({"id": res_id, "host": host["name"], "host_id": host["id"]}), 201


@app.route("/api/reservations/<int:res_id>", methods=["GET"])
def get_reservation(res_id: int):
    if not _db:
        return jsonify({"error": "no db"}), 503
    r = _db.get_reservation(res_id)
    if not r:
        return jsonify({"error": "not found"}), 404
    return jsonify(_serialize(r))


@app.route("/api/reservations/<int:res_id>", methods=["DELETE"])
def cancel_reservation(res_id: int):
    if not _db:
        return jsonify({"error": "no db"}), 503
    r = _db.get_reservation(res_id)
    if not r:
        return jsonify({"error": "not found"}), 404
    data = request.get_json(force=True) or {}
    username = data.get("username", "")
    if not _is_admin() and r["username"] != username:
        return jsonify({"error": "not authorized — cancel your own reservations only"}), 403
    ok = _db.cancel_reservation(res_id)
    if ok:
        logger.info("Reservation #%d cancelled by %s", res_id, username or "admin")
    return jsonify({"ok": ok})


# ── Schedule view ─────────────────────────────────────────────────────────────

@app.route("/api/schedule/today")
def schedule_today():
    """All reservations for today (UTC) — used for Gantt view."""
    if not _db:
        return jsonify([])
    now = datetime.now(timezone.utc)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    rows = _db.list_reservations(status="active", from_time=day_start, to_time=day_end)
    return jsonify([_serialize(r) for r in rows])


# ── PAM check-access ─────────────────────────────────────────────────────────

@app.route("/api/check-access", methods=["POST"])
def check_access():
    """
    Called by the host-client PAM script.
    Request:  { "host": "<hostname>", "user": "<unix_username>" }
    Auth:     X-API-Key: <host api_key>
    Response: { "allowed": bool, "message": "..." }
    """
    data = request.get_json(force=True) or {}
    host_name = data.get("host", "").strip()
    username = data.get("user", "").strip()
    client_ip = request.headers.get("X-Forwarded-For") or request.remote_addr

    if not host_name or not username:
        return jsonify({"allowed": False, "message": "host and user required"}), 400

    # Validate host API key
    caller_host = _host_from_key()
    if caller_host is None:
        return jsonify({"allowed": False, "message": "invalid host API key"}), 401

    if not _db:
        return jsonify({"allowed": False, "message": "scheduler unavailable"}), 503

    host = _db.get_host_by_name(host_name)
    if not host:
        _db.log_access(username, None, "denied", f"unknown host: {host_name}", client_ip)
        return jsonify({"allowed": False, "message": f"Host '{host_name}' not registered"})

    if host["status"] != "active":
        _db.log_access(username, host["id"], "denied", f"host {host['status']}", client_ip)
        return jsonify({"allowed": False, "message": f"Host is {host['status']}"})

    now = datetime.now(timezone.utc)
    res = _db.get_active_reservation(host["id"], now)

    if res and res["username"] == username:
        _db.log_access(username, host["id"], "allowed",
                       f"reservation #{res['id']} until {_iso(res['end_time'])}", client_ip)
        return jsonify({
            "allowed": True,
            "message": f"Access granted until {_iso(res['end_time'])}",
            "reservation_id": res["id"],
            "until": _iso(res["end_time"]),
        })
    elif res:
        msg = (f"Host reserved by {res['username']} "
               f"until {_iso(res['end_time'])}")
        _db.log_access(username, host["id"], "denied", msg, client_ip)
        return jsonify({"allowed": False, "message": msg,
                        "current_user": res["username"],
                        "available_at": _iso(res["end_time"])})
    else:
        msg = f"No active reservation for {username} on {host_name}"
        _db.log_access(username, host["id"], "denied", msg, client_ip)
        return jsonify({"allowed": False, "message": msg})


# ── Logs ──────────────────────────────────────────────────────────────────────

@app.route("/api/logs")
def get_logs():
    if not _is_admin():
        return jsonify({"error": "admin key required"}), 403
    if not _db:
        return jsonify([])
    limit = request.args.get("limit", 200, type=int)
    rows = _db.list_logs(limit)
    return jsonify([_serialize(r) for r in rows])


# ── Dashboard ─────────────────────────────────────────────────────────────────

@app.route("/")
@app.route("/index.html")
def index():
    return Response(_INDEX_HTML, mimetype="text/html")


# ── Server ────────────────────────────────────────────────────────────────────

class _ThreadedWSGI(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def _cleanup_loop(interval: int) -> None:
    while True:
        time.sleep(interval)
        try:
            n = _db.expire_old()
            if n:
                logger.debug("Expired %d reservation(s)", n)
        except Exception as e:
            logger.debug("Cleanup error: %s", e)


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s.%(msecs)03d [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Cluster Access Manager — Scheduler")
    parser.add_argument("--no-db", dest="no_db", action="store_true",
                        help="run without PostgreSQL")
    args = parser.parse_args()

    global _db, _cfg
    _cfg = Config()
    _setup_logging(_cfg.log_level)
    logger.info("Cluster Access Manager starting on %s:%d", _cfg.host, _cfg.port)

    if args.no_db or _cfg.database_url.startswith("sqlite"):
        _db = SQLiteDB.connect(_cfg.database_url if _cfg.database_url.startswith("sqlite") else "sqlite://")
        logger.info("Using SQLite (in-memory) — data will not persist across restarts")
    else:
        try:
            _db = PostgresDB.connect(_cfg.database_url)
            logger.info("PostgreSQL connected")
        except Exception as e:
            logger.warning("PostgreSQL unavailable (%s) — falling back to SQLite", e)
            _db = SQLiteDB.connect("sqlite://")

    threading.Thread(target=_cleanup_loop, args=(_cfg.cleanup_interval,), daemon=True).start()

    server = make_server(_cfg.host, _cfg.port, app, server_class=_ThreadedWSGI)
    logger.info("Dashboard at http://%s:%d", _cfg.host, _cfg.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down")
        if _db:
            _db.close()


# ── Embedded dashboard HTML ───────────────────────────────────────────────────

_INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>Cluster Access Manager</title>
<style>
:root{
  --bg:#0d1117;--surface:#161b22;--border:#30363d;--border2:#21262d;
  --text:#e6edf3;--muted:#8b949e;--primary:#58a6ff;
  --green:#3fb950;--orange:#f0883e;--red:#f85149;--purple:#bc8cff;--yellow:#d29922;
}
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;display:flex;min-height:100vh}
.sidebar{width:230px;background:var(--surface);border-right:1px solid var(--border);
  display:flex;flex-direction:column;padding:1.25rem 0;flex-shrink:0;position:fixed;height:100vh;z-index:10}
.logo{padding:0 1.25rem 1.5rem;border-bottom:1px solid var(--border);margin-bottom:.75rem}
.logo-title{font-size:1.05rem;font-weight:700;color:var(--primary);letter-spacing:.5px}
.logo-sub{font-size:.7rem;color:var(--muted);margin-top:.15rem}
.nav-item{display:flex;align-items:center;gap:.6rem;padding:.55rem 1.25rem;font-size:.875rem;
  color:var(--muted);cursor:pointer;transition:all .15s;border-left:2px solid transparent}
.nav-item:hover{color:var(--text);background:rgba(88,166,255,.06)}
.nav-item.active{color:var(--primary);background:rgba(88,166,255,.1);border-left-color:var(--primary)}
.nav-icon{font-size:1rem;width:1.2rem;text-align:center}
.sidebar-footer{margin-top:auto;padding:1rem 1.25rem;border-top:1px solid var(--border)}
.live-dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--green);margin-right:.4rem;animation:pulse 1.4s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.25}}
.main{margin-left:230px;flex:1;padding:1.75rem;overflow-y:auto}
.page{display:none}.page.active{display:block}
.page-header{margin-bottom:1.5rem}
.page-title{font-size:1.3rem;font-weight:600}
.page-sub{font-size:.82rem;color:var(--muted);margin-top:.2rem}
/* Cards */
.cards{display:grid;grid-template-columns:repeat(4,1fr);gap:1rem;margin-bottom:1.5rem}
.card{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:1.1rem 1.25rem;position:relative;overflow:hidden}
.card::before{content:'';position:absolute;top:0;left:0;right:0;height:2px}
.card.blue::before{background:linear-gradient(90deg,var(--primary),transparent)}
.card.green::before{background:linear-gradient(90deg,var(--green),transparent)}
.card.orange::before{background:linear-gradient(90deg,var(--orange),transparent)}
.card.purple::before{background:linear-gradient(90deg,var(--purple),transparent)}
.card-icon{font-size:1.4rem;margin-bottom:.5rem;opacity:.85}
.card-val{font-size:1.9rem;font-weight:700;line-height:1;margin-bottom:.3rem}
.card.blue .card-val{color:var(--primary)}.card.green .card-val{color:var(--green)}
.card.orange .card-val{color:var(--orange)}.card.purple .card-val{color:var(--purple)}
.card-label{font-size:.78rem;color:var(--muted)}
/* Host grid */
.host-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:.85rem;margin-bottom:1.5rem}
.host-card{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:1rem 1.1rem;transition:border-color .15s}
.host-card:hover{border-color:rgba(88,166,255,.3)}
.host-card.reserved{border-left:3px solid var(--orange)}
.host-card.available{border-left:3px solid var(--green)}
.host-card.offline{border-left:3px solid var(--muted);opacity:.6}
.host-card.maintenance{border-left:3px solid var(--yellow);opacity:.7}
.hc-header{display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:.5rem}
.hc-name{font-weight:600;font-size:.95rem}
.hc-group{font-size:.7rem;color:var(--muted);background:var(--border2);padding:.1rem .4rem;border-radius:3px;font-family:monospace}
.hc-hostname{font-size:.78rem;color:var(--muted);font-family:monospace;margin-bottom:.5rem}
.hc-status{font-size:.78rem;display:flex;align-items:center;gap:.3rem}
.dot{width:7px;height:7px;border-radius:50%;flex-shrink:0}
.dot.available{background:var(--green)}.dot.reserved{background:var(--orange);animation:pulse 1.4s infinite}
.dot.offline,.dot.maintenance{background:var(--muted)}
.hc-user{font-size:.75rem;color:var(--orange);margin-top:.25rem;font-family:monospace}
.hc-until{font-size:.72rem;color:var(--muted)}
/* Table */
.table-card{background:var(--surface);border:1px solid var(--border);border-radius:10px;overflow:hidden;margin-bottom:1.5rem}
.table-header{padding:.9rem 1.25rem;border-bottom:1px solid var(--border);
  display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:.5rem}
.table-title{font-size:.875rem;font-weight:600}
table{width:100%;border-collapse:collapse}
th{color:var(--muted);font-size:.74rem;text-transform:uppercase;letter-spacing:.5px;
  padding:.55rem 1rem;border-bottom:1px solid var(--border);text-align:left;font-weight:500}
td{padding:.55rem 1rem;border-bottom:1px solid var(--border2);font-size:.83rem;vertical-align:middle}
tr:last-child td{border-bottom:none}
tr:hover td{background:rgba(255,255,255,.02)}
.empty{color:var(--muted);text-align:center;padding:2.5rem;font-size:.875rem}
.mono{font-family:"SF Mono",Consolas,monospace;font-size:.8rem}
/* Badges */
.badge{display:inline-flex;align-items:center;gap:.3rem;padding:.18rem .55rem;
  border-radius:4px;font-size:.72rem;font-weight:600;letter-spacing:.3px}
.badge-allowed{background:#0d2117;color:var(--green);border:1px solid rgba(63,185,80,.25)}
.badge-denied{background:#2d1b1b;color:var(--red);border:1px solid rgba(248,81,73,.25)}
.badge-active{background:#1e2a1e;color:var(--green);border:1px solid rgba(63,185,80,.2)}
.badge-cancelled{background:#1e1e1e;color:var(--muted);border:1px solid var(--border)}
.badge-expired{background:#1e1e1e;color:var(--muted);border:1px solid var(--border)}
/* Buttons */
.btn{display:inline-flex;align-items:center;gap:.35rem;padding:.4rem .85rem;border-radius:6px;
  font-size:.82rem;cursor:pointer;border:none;transition:all .15s}
.btn-primary{background:var(--primary);color:#000;font-weight:600}
.btn-primary:hover{background:#79b8ff}
.btn-danger{background:transparent;color:var(--red);border:1px solid rgba(248,81,73,.3);font-weight:500}
.btn-danger:hover{background:rgba(248,81,73,.1)}
.btn-sm{padding:.25rem .6rem;font-size:.78rem}
.btn-ghost{background:transparent;color:var(--muted);border:1px solid var(--border)}
.btn-ghost:hover{color:var(--text);border-color:var(--primary)}
/* Form / Modal */
.modal-bg{display:none;position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:100;
  align-items:center;justify-content:center}
.modal-bg.open{display:flex}
.modal{background:var(--surface);border:1px solid var(--border);border-radius:12px;
  padding:1.75rem;width:480px;max-width:95vw}
.modal h3{font-size:1rem;font-weight:600;margin-bottom:1.25rem}
.form-row{margin-bottom:1rem}
.form-row label{display:block;font-size:.8rem;color:var(--muted);margin-bottom:.35rem}
.form-control{width:100%;background:var(--bg);border:1px solid var(--border);border-radius:6px;
  color:var(--text);padding:.45rem .75rem;font-size:.875rem;outline:none}
.form-control:focus{border-color:var(--primary)}
.form-row-2{display:grid;grid-template-columns:1fr 1fr;gap:.75rem}
.modal-footer{display:flex;justify-content:flex-end;gap:.75rem;margin-top:1.5rem}
/* Gantt */
.gantt-wrap{overflow-x:auto}
.gantt{min-width:800px}
.gantt-header{display:flex;margin-bottom:.5rem}
.gantt-label{width:130px;flex-shrink:0;font-size:.75rem;color:var(--muted);font-weight:500}
.gantt-hours{flex:1;display:grid;grid-template-columns:repeat(24,1fr)}
.gantt-hour{font-size:.68rem;color:var(--muted);text-align:center}
.gantt-row{display:flex;align-items:center;margin-bottom:.4rem;height:28px}
.gantt-name{width:130px;flex-shrink:0;font-size:.8rem;font-family:monospace;color:var(--text)}
.gantt-track{flex:1;background:var(--border2);border-radius:4px;height:22px;position:relative;overflow:hidden}
.gantt-block{position:absolute;height:100%;border-radius:3px;display:flex;align-items:center;
  padding:0 6px;font-size:.68rem;white-space:nowrap;overflow:hidden;cursor:default}
.gantt-block:hover{opacity:.85}
/* Controls */
.controls{display:flex;gap:.5rem;align-items:center}
.search{background:var(--bg);border:1px solid var(--border);border-radius:6px;
  color:var(--text);padding:.35rem .7rem;font-size:.8rem;outline:none;width:200px}
.search:focus{border-color:var(--primary)}
select.form-control{cursor:pointer}
/* Admin form */
.section-card{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:1.25rem;margin-bottom:1.5rem}
.section-card h3{font-size:.9rem;font-weight:600;margin-bottom:1rem;color:var(--text)}
/* Scrollbar */
::-webkit-scrollbar{width:6px;height:6px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:var(--border);border-radius:3px}
/* Alert / toast */
.toast{position:fixed;bottom:1.5rem;right:1.5rem;background:var(--surface);border:1px solid var(--border);
  border-radius:8px;padding:.75rem 1.1rem;font-size:.85rem;z-index:200;opacity:0;
  transition:opacity .3s;max-width:340px}
.toast.show{opacity:1}
.toast.success{border-color:var(--green);color:var(--green)}
.toast.error{border-color:var(--red);color:var(--red)}
.api-key-section{background:rgba(88,166,255,.04);border:1px solid rgba(88,166,255,.15);
  border-radius:8px;padding:.85rem 1rem;margin-bottom:1.5rem;font-size:.82rem}
.api-key-section input{background:var(--bg);border:1px solid var(--border);border-radius:4px;
  color:var(--text);padding:.3rem .6rem;font-size:.8rem;outline:none;width:260px;margin:0 .5rem}
.api-key-section input:focus{border-color:var(--primary)}
</style>
</head>
<body>

<aside class="sidebar">
  <div class="logo">
    <div class="logo-title">🔐 Cluster Access Manager</div>
    <div class="logo-sub">SSH Host Scheduler</div>
  </div>
  <nav>
    <div class="nav-item active" onclick="nav('dashboard',this)"><span class="nav-icon">📊</span>Dashboard</div>
    <div class="nav-item" onclick="nav('reservations',this)"><span class="nav-icon">📅</span>Reservations</div>
    <div class="nav-item" onclick="nav('schedule',this)"><span class="nav-icon">🗓️</span>Schedule</div>
    <div class="nav-item" onclick="nav('hosts',this)"><span class="nav-icon">🖥️</span>Hosts</div>
    <div class="nav-item" onclick="nav('logs',this)"><span class="nav-icon">📜</span>Access Logs</div>
  </nav>
  <div class="sidebar-footer">
    <span class="live-dot"></span><span style="font-size:.78rem;color:var(--muted)">Live · 10s refresh</span>
  </div>
</aside>

<main class="main">

  <!-- ── Dashboard ── -->
  <div class="page active" id="page-dashboard">
    <div class="page-header">
      <div class="page-title">Dashboard</div>
      <div class="page-sub" id="dash-updated">Loading…</div>
    </div>
    <div class="cards">
      <div class="card blue"><div class="card-icon">🖥️</div><div class="card-val" id="s-total">—</div><div class="card-label">Total Hosts</div></div>
      <div class="card green"><div class="card-icon">✅</div><div class="card-val" id="s-avail">—</div><div class="card-label">Available Now</div></div>
      <div class="card orange"><div class="card-icon">🔒</div><div class="card-val" id="s-reserved">—</div><div class="card-label">Reserved Now</div></div>
      <div class="card purple"><div class="card-icon">📅</div><div class="card-val" id="s-upcoming">—</div><div class="card-label">Upcoming</div></div>
    </div>
    <div class="table-header" style="background:var(--surface);border:1px solid var(--border);border-radius:10px 10px 0 0;border-bottom:none;padding:.9rem 1.25rem">
      <span style="font-size:.875rem;font-weight:600">Host Status</span>
      <button class="btn btn-primary btn-sm" onclick="openReserveModal()">+ Reserve</button>
    </div>
    <div style="background:var(--surface);border:1px solid var(--border);border-radius:0 0 10px 10px;padding:1rem">
      <div class="host-grid" id="host-grid"><div class="empty">Loading hosts…</div></div>
    </div>
  </div>

  <!-- ── Reservations ── -->
  <div class="page" id="page-reservations">
    <div class="page-header">
      <div class="page-title">Reservations</div>
      <div class="page-sub">Active and upcoming SSH access reservations</div>
    </div>
    <div class="api-key-section">
      Your username: <input id="me-username" placeholder="e.g. alice" oninput="saveUsername()">
      <span style="color:var(--muted)">— used when creating or cancelling reservations</span>
    </div>
    <div class="table-card">
      <div class="table-header">
        <span class="table-title">Active &amp; Upcoming</span>
        <div class="controls">
          <input class="search" id="res-search" placeholder="Search user, host…" oninput="renderReservations()">
          <button class="btn btn-primary btn-sm" onclick="openReserveModal()">+ Reserve</button>
        </div>
      </div>
      <table>
        <thead><tr><th>#</th><th>User</th><th>Host</th><th>Group</th><th>Start</th><th>End</th><th>Status</th><th>Action</th></tr></thead>
        <tbody id="res-tbody"><tr><td colspan="8" class="empty">Loading…</td></tr></tbody>
      </table>
    </div>
  </div>

  <!-- ── Schedule ── -->
  <div class="page" id="page-schedule">
    <div class="page-header">
      <div class="page-title">Today's Schedule</div>
      <div class="page-sub" id="sched-date">—</div>
    </div>
    <div class="table-card" style="overflow:visible">
      <div class="table-header">
        <span class="table-title">Host Timeline (UTC)</span>
        <span style="font-size:.78rem;color:var(--muted)">Each row = one host · Blocks = reservations</span>
      </div>
      <div style="padding:1rem 1.25rem">
        <div class="gantt-wrap">
          <div class="gantt" id="gantt-chart"><div class="empty">Loading…</div></div>
        </div>
      </div>
    </div>
  </div>

  <!-- ── Hosts (admin) ── -->
  <div class="page" id="page-hosts">
    <div class="page-header">
      <div class="page-title">Hosts</div>
      <div class="page-sub">Manage registered SSH hosts</div>
    </div>
    <div class="api-key-section">
      Admin key: <input id="admin-key" type="password" placeholder="admin key" oninput="saveAdminKey()">
      <span style="color:var(--muted)">— required for add / delete operations</span>
    </div>
    <div class="section-card">
      <h3>Add Host</h3>
      <div class="form-row-2" style="display:grid;grid-template-columns:1fr 1fr 1fr 1fr;gap:.75rem;align-items:end">
        <div><label>Name *</label><input class="form-control" id="h-name" placeholder="host01"></div>
        <div><label>Hostname / IP *</label><input class="form-control" id="h-hostname" placeholder="192.168.1.10"></div>
        <div><label>Port</label><input class="form-control" id="h-port" placeholder="22" value="22"></div>
        <div><label>Group</label><input class="form-control" id="h-group" placeholder="gpu-hosts"></div>
      </div>
      <div class="form-row-2" style="display:grid;grid-template-columns:1fr 1fr;gap:.75rem;margin-top:.75rem;align-items:end">
        <div><label>OS</label><input class="form-control" id="h-os" placeholder="Rocky Linux 9"></div>
        <div><label>Description</label><input class="form-control" id="h-desc" placeholder="GPU node #1"></div>
      </div>
      <div style="margin-top:1rem"><button class="btn btn-primary" onclick="addHost()">Add Host</button></div>
    </div>
    <div class="table-card">
      <div class="table-header"><span class="table-title">Registered Hosts</span></div>
      <table>
        <thead><tr><th>Name</th><th>Hostname</th><th>Port</th><th>Group</th><th>OS</th><th>Status</th><th>API Key</th><th>Action</th></tr></thead>
        <tbody id="hosts-tbody"><tr><td colspan="8" class="empty">Loading…</td></tr></tbody>
      </table>
    </div>
  </div>

  <!-- ── Logs ── -->
  <div class="page" id="page-logs">
    <div class="page-header">
      <div class="page-title">Access Logs</div>
      <div class="page-sub">SSH login attempts — allowed and denied</div>
    </div>
    <div class="api-key-section">
      Admin key: <input id="admin-key-logs" type="password" placeholder="admin key" oninput="saveAdminKey()">
    </div>
    <div class="table-card">
      <div class="table-header">
        <span class="table-title">Recent Events</span>
        <button class="btn btn-ghost btn-sm" onclick="loadLogs()">↻ Refresh</button>
      </div>
      <table>
        <thead><tr><th>Time</th><th>User</th><th>Host</th><th>Action</th><th>Reason</th><th>IP</th></tr></thead>
        <tbody id="logs-tbody"><tr><td colspan="6" class="empty">Enter admin key above to load logs</td></tr></tbody>
      </table>
    </div>
  </div>

</main>

<!-- ── Reserve Modal ── -->
<div class="modal-bg" id="reserve-modal">
  <div class="modal">
    <h3>📅 New Reservation</h3>
    <div class="form-row">
      <label>Your Username *</label>
      <input class="form-control" id="r-user" placeholder="alice">
    </div>
    <div class="form-row">
      <label>Host or Group *</label>
      <input class="form-control" id="r-host" placeholder="host03  or  gpu-hosts  (group)">
    </div>
    <div class="form-row">
      <label>Date</label>
      <input class="form-control" type="date" id="r-date">
    </div>
    <div class="form-row-2">
      <div><label>Start time</label><input class="form-control" type="time" id="r-start" value="09:00"></div>
      <div><label>End time</label><input class="form-control" type="time" id="r-end" value="17:00"></div>
    </div>
    <div class="form-row">
      <label>Notes</label>
      <input class="form-control" id="r-notes" placeholder="optional">
    </div>
    <div id="r-error" style="color:var(--red);font-size:.82rem;margin-top:.5rem;display:none"></div>
    <div class="modal-footer">
      <button class="btn btn-ghost" onclick="closeModal()">Cancel</button>
      <button class="btn btn-primary" onclick="submitReservation()">Reserve</button>
    </div>
  </div>
</div>

<!-- Toast -->
<div class="toast" id="toast"></div>

<script>
// ── State ─────────────────────────────────────────────────────────────────────
let allHosts = [];
let allReservations = [];
let adminKey = localStorage.getItem('cam_admin_key') || '';
let myUsername = localStorage.getItem('cam_username') || '';

const COLORS = [
  'rgba(88,166,255,.75)','rgba(63,185,80,.75)','rgba(240,136,62,.75)',
  'rgba(188,140,255,.75)','rgba(248,81,73,.75)','rgba(255,235,100,.75)',
  'rgba(86,207,225,.75)','rgba(255,130,180,.75)',
];
const userColors = {};
let colorIdx = 0;
function userColor(u) {
  if (!userColors[u]) userColors[u] = COLORS[colorIdx++ % COLORS.length];
  return userColors[u];
}

// ── Navigation ────────────────────────────────────────────────────────────────
function nav(page, el) {
  document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.nav-item').forEach(n => n.classList.remove('active'));
  document.getElementById('page-' + page).classList.add('active');
  if (el) el.classList.add('active');
  if (page === 'schedule') renderGantt();
  if (page === 'logs') loadLogs();
  if (page === 'hosts') renderHostsAdmin();
}

// ── Persist settings ──────────────────────────────────────────────────────────
function saveAdminKey() {
  adminKey = document.getElementById('admin-key')?.value ||
             document.getElementById('admin-key-logs')?.value || adminKey;
  localStorage.setItem('cam_admin_key', adminKey);
  if (document.getElementById('admin-key')) document.getElementById('admin-key').value = adminKey;
  if (document.getElementById('admin-key-logs')) document.getElementById('admin-key-logs').value = adminKey;
}
function saveUsername() {
  myUsername = document.getElementById('me-username').value;
  localStorage.setItem('cam_username', myUsername);
}

// ── Helpers ───────────────────────────────────────────────────────────────────
function fmt(dt) {
  if (!dt) return '—';
  const d = new Date(dt);
  return d.toLocaleDateString() + ' ' + d.toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit'});
}
function fmtTime(dt) {
  if (!dt) return '';
  return new Date(dt).toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit'});
}
function toast(msg, type='success') {
  const t = document.getElementById('toast');
  t.textContent = msg; t.className = 'toast show ' + type;
  setTimeout(() => t.classList.remove('show'), 3500);
}

// ── Fetch helpers ─────────────────────────────────────────────────────────────
async function api(path, opts={}) {
  const headers = {'Content-Type':'application/json'};
  if (adminKey) headers['X-Admin-Key'] = adminKey;
  const r = await fetch(path, {...opts, headers: {...headers, ...opts.headers}});
  return r;
}

// ── Dashboard ─────────────────────────────────────────────────────────────────
async function loadDashboard() {
  try {
    const [stats, hosts] = await Promise.all([
      fetch('/api/stats').then(r=>r.json()),
      fetch('/api/hosts').then(r=>r.json()),
    ]);
    document.getElementById('s-total').textContent = stats.total_hosts ?? '—';
    document.getElementById('s-avail').textContent = stats.available_now ?? '—';
    document.getElementById('s-reserved').textContent = stats.reserved_now ?? '—';
    document.getElementById('s-upcoming').textContent = stats.upcoming_reservations ?? '—';
    document.getElementById('dash-updated').textContent = 'Updated ' + new Date().toLocaleTimeString();
    allHosts = hosts;
    renderHostGrid();
  } catch(e) {}
}

function renderHostGrid() {
  const grid = document.getElementById('host-grid');
  if (!allHosts.length) { grid.innerHTML = '<div class="empty">No hosts registered</div>'; return; }
  grid.innerHTML = allHosts.map(h => {
    const st = h.current_status || h.status;
    const dotClass = st;
    let statusLine = '';
    if (st === 'reserved') {
      statusLine = `<div class="hc-user">👤 ${h.current_user}</div>` +
                   `<div class="hc-until">until ${fmtTime(h.available_at)}</div>`;
    }
    return `<div class="host-card ${st}" title="${h.hostname}:${h.port}">
      <div class="hc-header">
        <div class="hc-name">${h.name}</div>
        ${h.group_name ? `<div class="hc-group">${h.group_name}</div>` : ''}
      </div>
      <div class="hc-hostname">${h.hostname}</div>
      <div class="hc-status"><span class="dot ${dotClass}"></span>${st}</div>
      ${statusLine}
    </div>`;
  }).join('');
}

// ── Reservations ──────────────────────────────────────────────────────────────
async function loadReservations() {
  try {
    const r = await fetch('/api/reservations?status=active');
    allReservations = await r.json();
    renderReservations();
  } catch(e) {}
}

function renderReservations() {
  const q = (document.getElementById('res-search')?.value || '').toLowerCase();
  let rows = allReservations;
  if (q) rows = rows.filter(r =>
    r.username.toLowerCase().includes(q) ||
    r.host_name.toLowerCase().includes(q) ||
    (r.group_name||'').toLowerCase().includes(q)
  );
  const tbody = document.getElementById('res-tbody');
  if (!rows.length) { tbody.innerHTML = '<tr><td colspan="8" class="empty">No active reservations</td></tr>'; return; }
  tbody.innerHTML = rows.map(r => `
    <tr>
      <td class="mono">#${r.id}</td>
      <td><span class="mono" style="color:${userColor(r.username)}">${r.username}</span></td>
      <td class="mono">${r.host_name}</td>
      <td>${r.group_name || '<span style="color:var(--muted)">—</span>'}</td>
      <td class="mono">${fmt(r.start_time)}</td>
      <td class="mono">${fmt(r.end_time)}</td>
      <td><span class="badge badge-${r.status}">${r.status}</span></td>
      <td><button class="btn btn-danger btn-sm" onclick="cancelReservation(${r.id},'${r.username}')">Cancel</button></td>
    </tr>`).join('');
}

async function cancelReservation(id, owner) {
  const u = myUsername || prompt('Your username (to confirm you own this reservation):');
  if (!u) return;
  const r = await api(`/api/reservations/${id}`, {
    method:'DELETE', body: JSON.stringify({username: u})
  });
  const data = await r.json();
  if (r.ok) { toast(`Reservation #${id} cancelled`); loadReservations(); loadDashboard(); }
  else toast(data.error || data.message || 'Failed', 'error');
}

// ── Schedule / Gantt ──────────────────────────────────────────────────────────
async function renderGantt() {
  const gantt = document.getElementById('gantt-chart');
  gantt.innerHTML = '<div class="empty">Loading…</div>';
  document.getElementById('sched-date').textContent =
    'Date: ' + new Date().toLocaleDateString(undefined,{weekday:'long',year:'numeric',month:'long',day:'numeric'}) + ' (UTC)';
  try {
    const [hosts, reservations] = await Promise.all([
      fetch('/api/hosts').then(r=>r.json()),
      fetch('/api/schedule/today').then(r=>r.json()),
    ]);
    if (!hosts.length) { gantt.innerHTML = '<div class="empty">No hosts</div>'; return; }

    // Group reservations by host_id
    const byHost = {};
    reservations.forEach(r => {
      if (!byHost[r.host_id]) byHost[r.host_id] = [];
      byHost[r.host_id].push(r);
    });

    const now = new Date();
    const todayStart = new Date(now); todayStart.setUTCHours(0,0,0,0);

    // Hour labels
    const hours = Array.from({length:24},(_,i)=>String(i).padStart(2,'0')+':00');
    let html = `<div class="gantt-header">
      <div class="gantt-label"></div>
      <div class="gantt-hours">${hours.map(h=>`<div class="gantt-hour">${h}</div>`).join('')}</div>
    </div>`;

    // Current time marker as percentage
    const dayPct = (now - todayStart) / 86400000 * 100;

    hosts.forEach(h => {
      const resos = byHost[h.id] || [];
      const blocks = resos.map(r => {
        const s = new Date(r.start_time);
        const e = new Date(r.end_time);
        const left = Math.max(0, (s - todayStart) / 86400000 * 100);
        const width = Math.min(100 - left, (e - s) / 86400000 * 100);
        const c = userColor(r.username);
        return `<div class="gantt-block" style="left:${left.toFixed(2)}%;width:${width.toFixed(2)}%;background:${c}"
          title="${r.username}: ${fmtTime(r.start_time)}–${fmtTime(r.end_time)}">${r.username}</div>`;
      }).join('');

      html += `<div class="gantt-row">
        <div class="gantt-name">${h.name}</div>
        <div class="gantt-track">
          ${blocks}
          <div style="position:absolute;left:${dayPct.toFixed(2)}%;top:0;bottom:0;width:1px;background:var(--red);opacity:.7;pointer-events:none"></div>
        </div>
      </div>`;
    });

    gantt.innerHTML = html;
  } catch(e) {
    gantt.innerHTML = '<div class="empty">Failed to load schedule</div>';
  }
}

// ── Hosts admin ───────────────────────────────────────────────────────────────
function renderHostsAdmin() {
  const tbody = document.getElementById('hosts-tbody');
  if (!allHosts.length) { tbody.innerHTML = '<tr><td colspan="8" class="empty">No hosts</td></tr>'; return; }
  tbody.innerHTML = allHosts.map(h => `
    <tr>
      <td class="mono">${h.name}</td>
      <td class="mono">${h.hostname}</td>
      <td>${h.port}</td>
      <td>${h.group_name || '—'}</td>
      <td>${h.os || '—'}</td>
      <td><span class="badge badge-${h.status==='active'?'allowed':'cancelled'}">${h.status}</span></td>
      <td class="mono" style="font-size:.72rem;color:var(--muted);max-width:200px;overflow:hidden;text-overflow:ellipsis">${h.api_key||'—'}</td>
      <td><button class="btn btn-danger btn-sm" onclick="deleteHost(${h.id},'${h.name}')">Delete</button></td>
    </tr>`).join('');
  if (document.getElementById('admin-key')) document.getElementById('admin-key').value = adminKey;
  if (document.getElementById('admin-key-logs')) document.getElementById('admin-key-logs').value = adminKey;
}

async function addHost() {
  const name = document.getElementById('h-name').value.trim();
  const hostname = document.getElementById('h-hostname').value.trim();
  if (!name || !hostname) { toast('Name and hostname required', 'error'); return; }
  const r = await api('/api/hosts', {
    method:'POST',
    body: JSON.stringify({
      name, hostname,
      port: parseInt(document.getElementById('h-port').value)||22,
      group_name: document.getElementById('h-group').value.trim()||null,
      os: document.getElementById('h-os').value.trim()||'Linux',
      description: document.getElementById('h-desc').value.trim(),
    }),
  });
  const data = await r.json();
  if (r.ok) {
    toast(`Host '${name}' added — API key: ${data.api_key}`);
    ['h-name','h-hostname','h-group','h-os','h-desc'].forEach(id=>document.getElementById(id).value='');
    document.getElementById('h-port').value='22';
    loadDashboard();
    renderHostsAdmin();
  } else toast(data.error||'Failed to add host','error');
}

async function deleteHost(id, name) {
  if (!confirm(`Delete host '${name}'? This will cancel all its reservations.`)) return;
  const r = await api(`/api/hosts/${id}`, {method:'DELETE'});
  const data = await r.json();
  if (r.ok && data.ok) { toast(`Host '${name}' deleted`); loadDashboard(); renderHostsAdmin(); }
  else toast(data.error||'Failed','error');
}

// ── Logs ──────────────────────────────────────────────────────────────────────
async function loadLogs() {
  const tbody = document.getElementById('logs-tbody');
  try {
    const r = await api('/api/logs');
    if (r.status === 403) { tbody.innerHTML = '<tr><td colspan="6" class="empty">Enter admin key to view logs</td></tr>'; return; }
    const logs = await r.json();
    if (!logs.length) { tbody.innerHTML = '<tr><td colspan="6" class="empty">No log entries</td></tr>'; return; }
    tbody.innerHTML = logs.map(l => `<tr>
      <td class="mono" style="font-size:.75rem;color:var(--muted)">${fmt(l.created_at)}</td>
      <td class="mono">${l.username||'—'}</td>
      <td class="mono">${l.host_name||'—'}</td>
      <td><span class="badge badge-${l.action==='allowed'?'allowed':'denied'}">${l.action}</span></td>
      <td style="font-size:.78rem">${l.reason||'—'}</td>
      <td class="mono" style="font-size:.75rem;color:var(--muted)">${l.client_ip||'—'}</td>
    </tr>`).join('');
  } catch(e) { tbody.innerHTML = '<tr><td colspan="6" class="empty">Failed to load logs</td></tr>'; }
}

// ── Reserve modal ─────────────────────────────────────────────────────────────
function openReserveModal() {
  const today = new Date().toISOString().slice(0,10);
  document.getElementById('r-date').value = today;
  document.getElementById('r-user').value = myUsername;
  document.getElementById('r-error').style.display = 'none';
  document.getElementById('reserve-modal').classList.add('open');
}
function closeModal() {
  document.getElementById('reserve-modal').classList.remove('open');
}
document.getElementById('reserve-modal').addEventListener('click', e => {
  if (e.target === e.currentTarget) closeModal();
});

async function submitReservation() {
  const username = document.getElementById('r-user').value.trim();
  const hostOrGroup = document.getElementById('r-host').value.trim();
  const date = document.getElementById('r-date').value;
  const startH = document.getElementById('r-start').value;
  const endH = document.getElementById('r-end').value;
  const errEl = document.getElementById('r-error');

  if (!username || !hostOrGroup || !date || !startH || !endH) {
    errEl.textContent = 'All required fields must be filled'; errEl.style.display='block'; return;
  }

  const start = new Date(date + 'T' + startH + ':00Z');
  const end   = new Date(date + 'T' + endH   + ':00Z');
  if (end <= start) { errEl.textContent = 'End time must be after start time'; errEl.style.display='block'; return; }

  // Determine if it's a host or group
  const knownHosts = allHosts.map(h=>h.name);
  const knownGroups = [...new Set(allHosts.filter(h=>h.group_name).map(h=>h.group_name))];
  const isGroup = knownGroups.includes(hostOrGroup) || (!knownHosts.includes(hostOrGroup));
  const body = {
    username,
    start_time: start.toISOString(),
    end_time: end.toISOString(),
    notes: document.getElementById('r-notes').value,
  };
  if (isGroup && !knownHosts.includes(hostOrGroup)) body.group = hostOrGroup;
  else body.host = hostOrGroup;

  errEl.style.display = 'none';
  const r = await fetch('/api/reservations', {
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify(body),
  });
  const data = await r.json();
  if (r.ok) {
    closeModal();
    toast(`Reserved ${data.host} for ${username}`);
    loadDashboard(); loadReservations();
    if (myUsername !== username) { myUsername = username; localStorage.setItem('cam_username', username); }
  } else {
    errEl.textContent = data.message || data.error || 'Failed';
    errEl.style.display = 'block';
  }
}

// ── Init ──────────────────────────────────────────────────────────────────────
if (document.getElementById('me-username')) document.getElementById('me-username').value = myUsername;
if (document.getElementById('admin-key')) document.getElementById('admin-key').value = adminKey;
if (document.getElementById('admin-key-logs')) document.getElementById('admin-key-logs').value = adminKey;

async function loadAll() {
  await loadDashboard();
  await loadReservations();
}
loadAll();
setInterval(loadAll, 10000);
</script>
</body>
</html>"""


if __name__ == "__main__":
    main()
