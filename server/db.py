from __future__ import annotations
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import psycopg2
import psycopg2.extras

logger = logging.getLogger(__name__)


class DB:
    def __init__(self, conn):
        self._conn = conn
        self._migrate()

    @classmethod
    def connect(cls, url: str) -> "DB":
        conn = psycopg2.connect(url)
        conn.autocommit = True
        return cls(conn)

    def close(self):
        self._conn.close()

    def _migrate(self):
        with self._conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS hosts (
                    id          SERIAL PRIMARY KEY,
                    name        VARCHAR(64)  UNIQUE NOT NULL,
                    hostname    VARCHAR(255) NOT NULL,
                    port        INT          DEFAULT 22,
                    group_name  VARCHAR(64),
                    description TEXT         DEFAULT '',
                    os          VARCHAR(64)  DEFAULT 'Linux',
                    status      VARCHAR(16)  DEFAULT 'active',
                    api_key     VARCHAR(128) UNIQUE,
                    created_at  TIMESTAMPTZ  DEFAULT NOW()
                );

                CREATE TABLE IF NOT EXISTS reservations (
                    id          SERIAL PRIMARY KEY,
                    username    VARCHAR(64)  NOT NULL,
                    host_id     INT          REFERENCES hosts(id) ON DELETE CASCADE,
                    start_time  TIMESTAMPTZ  NOT NULL,
                    end_time    TIMESTAMPTZ  NOT NULL,
                    status      VARCHAR(16)  DEFAULT 'active',
                    notes       TEXT         DEFAULT '',
                    created_at  TIMESTAMPTZ  DEFAULT NOW()
                );

                CREATE INDEX IF NOT EXISTS idx_res_host_time
                    ON reservations(host_id, start_time, end_time);
                CREATE INDEX IF NOT EXISTS idx_res_user
                    ON reservations(username, status);
                CREATE INDEX IF NOT EXISTS idx_res_status
                    ON reservations(status);

                CREATE TABLE IF NOT EXISTS access_log (
                    id          SERIAL PRIMARY KEY,
                    username    VARCHAR(64),
                    host_id     INT          REFERENCES hosts(id) ON DELETE SET NULL,
                    action      VARCHAR(16)  NOT NULL,
                    reason      TEXT         DEFAULT '',
                    client_ip   VARCHAR(64)  DEFAULT '',
                    created_at  TIMESTAMPTZ  DEFAULT NOW()
                );

                CREATE INDEX IF NOT EXISTS idx_log_created
                    ON access_log(created_at DESC);
            """)
        logger.info("DB schema ready")

    # ── helpers ──────────────────────────────────────────────────────────────

    @staticmethod
    def _row(cur, row) -> Optional[Dict]:
        if row is None:
            return None
        return dict(zip([d[0] for d in cur.description], row))

    @staticmethod
    def _rows(cur, rows) -> List[Dict]:
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in rows]

    # ── hosts ─────────────────────────────────────────────────────────────────

    def add_host(self, name: str, hostname: str, port: int = 22,
                 group_name: str = None, description: str = "",
                 os: str = "Linux", api_key: str = None) -> int:
        with self._conn.cursor() as cur:
            cur.execute(
                """INSERT INTO hosts (name, hostname, port, group_name, description, os, api_key)
                   VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (name, hostname, port, group_name, description, os, api_key),
            )
            return cur.fetchone()[0]

    def get_host(self, host_id: int) -> Optional[Dict]:
        with self._conn.cursor() as cur:
            cur.execute("SELECT * FROM hosts WHERE id = %s", (host_id,))
            return self._row(cur, cur.fetchone())

    def get_host_by_name(self, name: str) -> Optional[Dict]:
        with self._conn.cursor() as cur:
            cur.execute("SELECT * FROM hosts WHERE name = %s", (name,))
            return self._row(cur, cur.fetchone())

    def get_host_by_api_key(self, api_key: str) -> Optional[Dict]:
        with self._conn.cursor() as cur:
            cur.execute("SELECT * FROM hosts WHERE api_key = %s", (api_key,))
            return self._row(cur, cur.fetchone())

    def list_hosts(self) -> List[Dict]:
        with self._conn.cursor() as cur:
            cur.execute("SELECT * FROM hosts ORDER BY group_name NULLS LAST, name")
            return self._rows(cur, cur.fetchall())

    def list_groups(self) -> List[str]:
        with self._conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT group_name FROM hosts "
                "WHERE group_name IS NOT NULL ORDER BY group_name"
            )
            return [r[0] for r in cur.fetchall()]

    def update_host(self, host_id: int, **kwargs) -> bool:
        allowed = {"name", "hostname", "port", "group_name", "description", "os", "status", "api_key"}
        fields = {k: v for k, v in kwargs.items() if k in allowed}
        if not fields:
            return False
        sets = ", ".join(f"{k} = %s" for k in fields)
        with self._conn.cursor() as cur:
            cur.execute(f"UPDATE hosts SET {sets} WHERE id = %s", [*fields.values(), host_id])
            return cur.rowcount > 0

    def delete_host(self, host_id: int) -> bool:
        with self._conn.cursor() as cur:
            cur.execute("DELETE FROM hosts WHERE id = %s", (host_id,))
            return cur.rowcount > 0

    # ── reservations ─────────────────────────────────────────────────────────

    def get_conflicts(self, host_id: int, start: datetime, end: datetime,
                      exclude_id: int = None) -> List[Dict]:
        sql = """
            SELECT r.*, h.name AS host_name FROM reservations r
            JOIN hosts h ON r.host_id = h.id
            WHERE r.host_id = %s AND r.status = 'active'
              AND r.start_time < %s AND r.end_time > %s
        """
        params: list = [host_id, end, start]
        if exclude_id:
            sql += " AND r.id != %s"
            params.append(exclude_id)
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            return self._rows(cur, cur.fetchall())

    def create_reservation(self, username: str, host_id: int,
                           start: datetime, end: datetime, notes: str = "") -> int:
        with self._conn.cursor() as cur:
            cur.execute(
                """INSERT INTO reservations (username, host_id, start_time, end_time, notes)
                   VALUES (%s, %s, %s, %s, %s) RETURNING id""",
                (username, host_id, start, end, notes),
            )
            return cur.fetchone()[0]

    def get_reservation(self, res_id: int) -> Optional[Dict]:
        with self._conn.cursor() as cur:
            cur.execute(
                """SELECT r.*, h.name AS host_name, h.hostname
                   FROM reservations r JOIN hosts h ON r.host_id = h.id
                   WHERE r.id = %s""",
                (res_id,),
            )
            return self._row(cur, cur.fetchone())

    def list_reservations(self, host_id: int = None, username: str = None,
                          status: str = None, from_time: datetime = None,
                          to_time: datetime = None) -> List[Dict]:
        conds, params = [], []
        if host_id:
            conds.append("r.host_id = %s"); params.append(host_id)
        if username:
            conds.append("r.username = %s"); params.append(username)
        if status:
            conds.append("r.status = %s"); params.append(status)
        if from_time:
            conds.append("r.end_time > %s"); params.append(from_time)
        if to_time:
            conds.append("r.start_time < %s"); params.append(to_time)
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        with self._conn.cursor() as cur:
            cur.execute(
                f"""SELECT r.*, h.name AS host_name, h.hostname, h.group_name
                    FROM reservations r JOIN hosts h ON r.host_id = h.id
                    {where} ORDER BY r.start_time""",
                params,
            )
            return self._rows(cur, cur.fetchall())

    def cancel_reservation(self, res_id: int) -> bool:
        with self._conn.cursor() as cur:
            cur.execute(
                "UPDATE reservations SET status = 'cancelled' "
                "WHERE id = %s AND status = 'active'",
                (res_id,),
            )
            return cur.rowcount > 0

    def get_active_reservation(self, host_id: int,
                               at: datetime = None) -> Optional[Dict]:
        if at is None:
            at = datetime.now(timezone.utc)
        with self._conn.cursor() as cur:
            cur.execute(
                """SELECT r.*, h.name AS host_name
                   FROM reservations r JOIN hosts h ON r.host_id = h.id
                   WHERE r.host_id = %s AND r.status = 'active'
                     AND r.start_time <= %s AND r.end_time > %s
                   LIMIT 1""",
                (host_id, at, at),
            )
            return self._row(cur, cur.fetchone())

    def expire_old(self) -> int:
        now = datetime.now(timezone.utc)
        with self._conn.cursor() as cur:
            cur.execute(
                "UPDATE reservations SET status = 'expired' "
                "WHERE status = 'active' AND end_time <= %s",
                (now,),
            )
            return cur.rowcount

    def find_available_in_group(self, group: str,
                                 start: datetime, end: datetime) -> Optional[Dict]:
        with self._conn.cursor() as cur:
            cur.execute(
                """SELECT h.* FROM hosts h
                   WHERE h.group_name = %s AND h.status = 'active'
                     AND h.id NOT IN (
                         SELECT r.host_id FROM reservations r
                         WHERE r.status = 'active'
                           AND r.start_time < %s AND r.end_time > %s
                     )
                   ORDER BY h.name LIMIT 1""",
                (group, end, start),
            )
            return self._row(cur, cur.fetchone())

    # ── access log ────────────────────────────────────────────────────────────

    def log_access(self, username: str, host_id: Optional[int],
                   action: str, reason: str = "", client_ip: str = "") -> None:
        with self._conn.cursor() as cur:
            cur.execute(
                """INSERT INTO access_log (username, host_id, action, reason, client_ip)
                   VALUES (%s, %s, %s, %s, %s)""",
                (username, host_id, action, reason, client_ip),
            )

    def list_logs(self, limit: int = 200) -> List[Dict]:
        with self._conn.cursor() as cur:
            cur.execute(
                """SELECT l.*, h.name AS host_name
                   FROM access_log l LEFT JOIN hosts h ON l.host_id = h.id
                   ORDER BY l.created_at DESC LIMIT %s""",
                (limit,),
            )
            return self._rows(cur, cur.fetchall())

    # ── stats ─────────────────────────────────────────────────────────────────

    def get_stats(self) -> Dict:
        now = datetime.now(timezone.utc)
        with self._conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM hosts WHERE status = 'active'")
            total = cur.fetchone()[0]

            cur.execute(
                """SELECT COUNT(DISTINCT host_id) FROM reservations
                   WHERE status = 'active' AND start_time <= %s AND end_time > %s""",
                (now, now),
            )
            reserved_now = cur.fetchone()[0]

            cur.execute(
                "SELECT COUNT(*) FROM reservations WHERE status = 'active' AND start_time > %s",
                (now,),
            )
            upcoming = cur.fetchone()[0]

            cur.execute(
                """SELECT COUNT(*) FROM access_log
                   WHERE created_at > NOW() - INTERVAL '24 hours'""",
            )
            logins_24h = cur.fetchone()[0]

            return {
                "total_hosts": total,
                "reserved_now": reserved_now,
                "available_now": max(0, total - reserved_now),
                "upcoming_reservations": upcoming,
                "logins_24h": logins_24h,
            }
