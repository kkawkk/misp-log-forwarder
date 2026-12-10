"""MySQL access with PyMySQL. Table and schema names come from validated configuration; values are parameters."""

from __future__ import annotations

import contextlib
import json
import ssl
from datetime import datetime
from typing import Any

import pymysql
import pymysql.cursors

from .config import Config
from .state import State

LOCK_NAME = "misp_log_forwarder"
STATE_TABLE = "forwarder_state"


def _q(name: str) -> str:
    return f"`{name}`"


class Database:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        ssl_arg: Any = None
        if cfg.tls == "verify":
            ssl_arg = ssl.create_default_context()
        elif cfg.tls == "required":
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            ssl_arg = ctx
        self.conn = pymysql.connect(
            host=cfg.host,
            port=cfg.port,
            user=cfg.user,
            password=cfg.password,
            database=cfg.database,
            ssl=ssl_arg,
            charset="utf8mb4",
            connect_timeout=cfg.connect_timeout,
            read_timeout=600,
            write_timeout=600,
            autocommit=True,
            cursorclass=pymysql.cursors.DictCursor,
        )
        with self.conn.cursor() as cur:
            # The job's own timestamps (forwarder_state.updated) in UTC. Retention compares `created` with a cutoff
            # computed in MISP's time zone (MISP_TIMEZONE), never with MySQL's clock or time zone.
            cur.execute("SET time_zone = '+00:00'")

    def _t(self, table: str) -> str:
        return f"{_q(self.cfg.database)}.{_q(table)}"

    @property
    def _state(self) -> str:
        return f"{_q(self.cfg.state_database)}.{_q(STATE_TABLE)}"

    def server_version(self) -> str:
        return str(self.conn.get_server_info())

    def lock(self) -> bool:
        with self.conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s, 0) AS l", (LOCK_NAME,))
            return (cur.fetchone() or {}).get("l") == 1

    def ensure_state_table(self) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                f"CREATE TABLE IF NOT EXISTS {self._state} ("
                " table_name VARCHAR(64) NOT NULL PRIMARY KEY,"
                " last_id BIGINT NOT NULL,"
                " gaps JSON NOT NULL,"
                " updated DATETIME NOT NULL"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
            )

    def load_state(self, table: str) -> State | None:
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT last_id, gaps FROM {self._state} WHERE table_name = %s", (table,))
            row = cur.fetchone()
        if not row:
            return None
        gaps = row["gaps"]
        if isinstance(gaps, (bytes, str)):
            gaps = json.loads(gaps)
        return State(last_id=int(row["last_id"]), gaps={int(k): float(v) for k, v in (gaps or {}).items()})

    def save_state(self, table: str, state: State) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {self._state} (table_name, last_id, gaps, updated) VALUES (%s, %s, %s, UTC_TIMESTAMP())"
                " ON DUPLICATE KEY UPDATE last_id = VALUES(last_id), gaps = VALUES(gaps), updated = VALUES(updated)",
                (table, state.last_id, json.dumps({str(k): v for k, v in state.gaps.items()})),
            )

    def max_id(self, table: str) -> int | None:
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT MAX(id) AS m FROM {self._t(table)}")
            m = (cur.fetchone() or {}).get("m")
        return None if m is None else int(m)

    def fetch_after(self, table: str, last_id: int, limit: int) -> list[dict[str, Any]]:
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT * FROM {self._t(table)} WHERE id > %s ORDER BY id LIMIT %s", (last_id, limit))
            return list(cur.fetchall())

    def fetch_ids(self, table: str, ids: list[int]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        with self.conn.cursor() as cur:
            for i in range(0, len(ids), 1000):
                chunk = ids[i : i + 1000]
                marks = ",".join(["%s"] * len(chunk))
                cur.execute(f"SELECT * FROM {self._t(table)} WHERE id IN ({marks}) ORDER BY id", chunk)
                rows.extend(cur.fetchall())
        return rows

    def _delete_where(self, last_id: int, exclude: list[int], cutoff: datetime) -> tuple[str, list[Any]]:
        sql = "id <= %s AND created < %s"
        params: list[Any] = [last_id, cutoff]
        if exclude:
            sql += f" AND id NOT IN ({','.join(['%s'] * len(exclude))})"
            params.extend(exclude)
        return sql, params

    def count_deletable(self, table: str, last_id: int, exclude: list[int], cutoff: datetime) -> int:
        where, params = self._delete_where(last_id, exclude, cutoff)
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS c FROM {self._t(table)} WHERE {where}", params)
            return int((cur.fetchone() or {}).get("c") or 0)

    def delete_chunk(self, table: str, last_id: int, exclude: list[int], cutoff: datetime, limit: int) -> int:
        where, params = self._delete_where(last_id, exclude, cutoff)
        with self.conn.cursor() as cur:
            return int(
                cur.execute(f"DELETE FROM {self._t(table)} WHERE {where} ORDER BY id LIMIT %s", [*params, limit])
            )

    def close(self) -> None:
        with contextlib.suppress(Exception):  # closing a broken connection at exit
            self.conn.close()
