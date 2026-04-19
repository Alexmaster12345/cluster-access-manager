"""SQLite backend for Cluster Access Manager (dev / no-PostgreSQL mode)."""
from __future__ import annotations
import logging
import sqlite3
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class DB:
    def __init__(self, path: str = ":memory:"):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    @classmethod
    def connect(cls, url: str) -> "DB":
        # url: "sqlite:///path/to/file.db" or "sqlite://" for in-memory
        path = ":memory:"
        if url.startswith("sqlite:///"):
            path = url[len("sqlite:///"):]
        return cls(path)

    def close(self):
        self._conn.close()

    def _migrate(self):
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS hosts (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                name        TEXT UNIQUE NOT NULL,
                hostname    TEXT NOT NULL,
                port        INTEGER DEFAULT 22,
                group_name  TEXT,
                description TEXT DEFAULT '',
                os          TEXT DEFAULT 'Linux',
                status      TEXT DEFAULT 'active',
                api_key     TEXT UNIQUE,
                created_at  TEXT DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS reservations (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                username    TEXT NOT NULL,
                host_id     INTEGER REFERENCES hosts(id) ON DELETE CASCADE,
                start_time  TEXT NOT NULL,
                end_time    TEXT NOT NULL,
                status      TEXT DEFAULT 'active',
                notes       TEXT DEFAULT '',
                created_at  TEXT DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_res_host_time
                ON reservations(host_id, start_time, end_time);
            CREATE INDEX IF NOT EXISTS idx_res_user
                ON reservations(username, status);

            CREATE TABLE IF NOT EXISTS access_log (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                username    TEXT,
                host_id     INTEGER REFERENCES hosts(id) ON DELETE SET NULL,
                action      TEXT NOT NULL,
                reason      TEXT DEFAULT '',
                client_ip   TEXT DEFAULT '',
                created_at  TEXT DEFAULT (datetime('now'))
            );
        """)
        self._conn.commit()
        logger.info("SQLite DB ready")

    def _row(self, row) -> Optional[Dict]:
        return dict(row) if row else None

    def _rows(self, rows) -> List[Dict]:
        return [dict(r) for r in rows]

    def _now(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    # ── hosts ──────────────────────────────────────────────────────────────────

    def add_host(self, name, hostname, port=22, group_name=None,
                 description="", os="Linux", api_key=None) -> int:
        cur = self._conn.execute(
            "INSERT INTO hosts (name,hostname,port,group_name,description,os,api_key) "
            "VALUES (?,?,?,?,?,?,?)",
            (name, hostname, port, group_name, description, os, api_key),
        )
        self._conn.commit()
        return cur.lastrowid

    def get_host(self, host_id: int) -> Optional[Dict]:
        return self._row(self._conn.execute("SELECT * FROM hosts WHERE id=?", (host_id,)).fetchone())

    def get_host_by_name(self, name: str) -> Optional[Dict]:
        return self._row(self._conn.execute("SELECT * FROM hosts WHERE name=?", (name,)).fetchone())

    def get_host_by_api_key(self, api_key: str) -> Optional[Dict]:
        return self._row(self._conn.execute("SELECT * FROM hosts WHERE api_key=?", (api_key,)).fetchone())

    def list_hosts(self) -> List[Dict]:
        return self._rows(self._conn.execute(
            "SELECT * FROM hosts ORDER BY group_name IS NULL, group_name, name"
        ).fetchall())

    def list_groups(self) -> List[str]:
        rows = self._conn.execute(
            "SELECT DISTINCT group_name FROM hosts WHERE group_name IS NOT NULL ORDER BY group_name"
        ).fetchall()
        return [r[0] for r in rows]

    def update_host(self, host_id: int, **kwargs) -> bool:
        allowed = {"name","hostname","port","group_name","description","os","status","api_key"}
        fields = {k: v for k, v in kwargs.items() if k in allowed}
        if not fields:
            return False
        sets = ", ".join(f"{k}=?" for k in fields)
        self._conn.execute(f"UPDATE hosts SET {sets} WHERE id=?", [*fields.values(), host_id])
        self._conn.commit()
        return True

    def delete_host(self, host_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM hosts WHERE id=?", (host_id,))
        self._conn.commit()
        return cur.rowcount > 0

    # ── reservations ───────────────────────────────────────────────────────────

    def get_conflicts(self, host_id, start, end, exclude_id=None) -> List[Dict]:
        s = _iso(start); e = _iso(end)
        sql = ("SELECT r.*, h.name AS host_name FROM reservations r "
               "JOIN hosts h ON r.host_id=h.id "
               "WHERE r.host_id=? AND r.status='active' AND r.start_time<? AND r.end_time>?")
        params = [host_id, e, s]
        if exclude_id:
            sql += " AND r.id!=?"
            params.append(exclude_id)
        return self._rows(self._conn.execute(sql, params).fetchall())

    def create_reservation(self, username, host_id, start, end, notes="") -> int:
        cur = self._conn.execute(
            "INSERT INTO reservations (username,host_id,start_time,end_time,notes) VALUES (?,?,?,?,?)",
            (username, host_id, _iso(start), _iso(end), notes),
        )
        self._conn.commit()
        return cur.lastrowid

    def get_reservation(self, res_id: int) -> Optional[Dict]:
        return self._row(self._conn.execute(
            "SELECT r.*, h.name AS host_name, h.hostname FROM reservations r "
            "JOIN hosts h ON r.host_id=h.id WHERE r.id=?", (res_id,)
        ).fetchone())

    def list_reservations(self, host_id=None, username=None, status=None,
                          from_time=None, to_time=None) -> List[Dict]:
        conds, params = [], []
        if host_id:   conds.append("r.host_id=?");   params.append(host_id)
        if username:  conds.append("r.username=?");  params.append(username)
        if status:    conds.append("r.status=?");    params.append(status)
        if from_time: conds.append("r.end_time>?");  params.append(_iso(from_time))
        if to_time:   conds.append("r.start_time<?"); params.append(_iso(to_time))
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        return self._rows(self._conn.execute(
            f"SELECT r.*, h.name AS host_name, h.hostname, h.group_name "
            f"FROM reservations r JOIN hosts h ON r.host_id=h.id {where} ORDER BY r.start_time",
            params,
        ).fetchall())

    def cancel_reservation(self, res_id: int) -> bool:
        cur = self._conn.execute(
            "UPDATE reservations SET status='cancelled' WHERE id=? AND status='active'", (res_id,)
        )
        self._conn.commit()
        return cur.rowcount > 0

    def get_active_reservation(self, host_id: int, at=None) -> Optional[Dict]:
        at = _iso(at or datetime.now(timezone.utc))
        return self._row(self._conn.execute(
            "SELECT r.*, h.name AS host_name FROM reservations r JOIN hosts h ON r.host_id=h.id "
            "WHERE r.host_id=? AND r.status='active' AND r.start_time<=? AND r.end_time>? LIMIT 1",
            (host_id, at, at),
        ).fetchone())

    def expire_old(self) -> int:
        now = _iso(datetime.now(timezone.utc))
        cur = self._conn.execute(
            "UPDATE reservations SET status='expired' WHERE status='active' AND end_time<=?", (now,)
        )
        self._conn.commit()
        return cur.rowcount

    def find_available_in_group(self, group, start, end) -> Optional[Dict]:
        s = _iso(start); e = _iso(end)
        return self._row(self._conn.execute(
            "SELECT h.* FROM hosts h WHERE h.group_name=? AND h.status='active' "
            "AND h.id NOT IN ("
            "  SELECT r.host_id FROM reservations r "
            "  WHERE r.status='active' AND r.start_time<? AND r.end_time>?"
            ") ORDER BY h.name LIMIT 1",
            (group, e, s),
        ).fetchone())

    # ── access log ─────────────────────────────────────────────────────────────

    def log_access(self, username, host_id, action, reason="", client_ip="") -> None:
        self._conn.execute(
            "INSERT INTO access_log (username,host_id,action,reason,client_ip) VALUES (?,?,?,?,?)",
            (username, host_id, action, reason, client_ip),
        )
        self._conn.commit()

    def list_logs(self, limit=200) -> List[Dict]:
        return self._rows(self._conn.execute(
            "SELECT l.*, h.name AS host_name FROM access_log l "
            "LEFT JOIN hosts h ON l.host_id=h.id ORDER BY l.created_at DESC LIMIT ?",
            (limit,),
        ).fetchall())

    # ── stats ──────────────────────────────────────────────────────────────────

    def get_stats(self) -> Dict:
        now = _iso(datetime.now(timezone.utc))
        hour_ago = _iso(datetime.now(timezone.utc) - timedelta(hours=24))

        total = self._conn.execute("SELECT COUNT(*) FROM hosts WHERE status='active'").fetchone()[0]
        reserved_now = self._conn.execute(
            "SELECT COUNT(DISTINCT host_id) FROM reservations "
            "WHERE status='active' AND start_time<=? AND end_time>?", (now, now)
        ).fetchone()[0]
        upcoming = self._conn.execute(
            "SELECT COUNT(*) FROM reservations WHERE status='active' AND start_time>?", (now,)
        ).fetchone()[0]
        logins_24h = self._conn.execute(
            "SELECT COUNT(*) FROM access_log WHERE created_at>?", (hour_ago,)
        ).fetchone()[0]

        return {
            "total_hosts": total,
            "reserved_now": reserved_now,
            "available_now": max(0, total - reserved_now),
            "upcoming_reservations": upcoming,
            "logins_24h": logins_24h,
        }


def _iso(dt) -> str:
    if dt is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(dt, str):
        return dt
    if hasattr(dt, "isoformat"):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    return str(dt)
