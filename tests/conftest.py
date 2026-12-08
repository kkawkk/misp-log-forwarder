"""A fake database that behaves like MySQL for the queries the job makes. No network."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from forwarder.log import Logger
from forwarder.state import State

PASSWORD = "s3cret-Passw0rd-for-tests"
NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)


def log_row(i: int, minutes_ago: float = 0, **extra: Any) -> dict[str, Any]:
    created = (NOW - timedelta(minutes=minutes_ago)).replace(tzinfo=None)
    return {
        "id": i,
        "title": f"Event ({i}): test",
        "created": created,
        "model": "Event",
        "model_id": i,
        "action": "add",
        "user_id": 1,
        "change": "info () => (x)",
        "email": "admin@admin.test",
        "org": "ORG",
        "description": None,
        "ip": "192.0.2.1",
        **extra,
    }


class FakeDb:
    def __init__(self, tables: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.tables: dict[str, dict[int, dict[str, Any]]] = {
            name: {r["id"]: r for r in rows} for name, rows in (tables or {"logs": [], "audit_logs": []}).items()
        }
        self.state: dict[str, State] = {}
        self.saves = 0
        self.fail_on: str | None = None
        self.locked = False
        self.closed = False

    # -- helpers for tests
    def add(self, table: str, row: dict[str, Any]) -> None:
        self.tables[table][row["id"]] = row

    def _check(self, op: str) -> None:
        if self.fail_on == op:
            raise RuntimeError(f"{op} failed")

    # -- Database interface
    def lock(self) -> bool:
        if self.locked:
            return False
        self.locked = True
        return True

    def ensure_state_table(self) -> None:
        self._check("ensure_state_table")

    def server_version(self) -> str:
        return "8.4.9"

    def close(self) -> None:
        self.closed = True

    def load_state(self, table: str) -> State | None:
        s = self.state.get(table)
        return None if s is None else State(last_id=s.last_id, gaps=dict(s.gaps))

    def save_state(self, table: str, state: State) -> None:
        self._check("save_state")
        self.saves += 1
        self.state[table] = State(last_id=state.last_id, gaps=dict(state.gaps))

    def max_id(self, table: str) -> int | None:
        return max(self.tables[table], default=None)

    def fetch_after(self, table: str, last_id: int, limit: int) -> list[dict[str, Any]]:
        self._check("fetch_after")
        return [self.tables[table][i] for i in sorted(self.tables[table]) if i > last_id][:limit]

    def fetch_ids(self, table: str, ids: list[int]) -> list[dict[str, Any]]:
        return [self.tables[table][i] for i in sorted(ids) if i in self.tables[table]]

    def _deletable(self, table: str, last_id: int, exclude: list[int], minutes: int) -> list[int]:
        cutoff = (NOW - timedelta(minutes=minutes)).replace(tzinfo=None)
        return [
            i
            for i in sorted(self.tables[table])
            if i <= last_id and i not in exclude and self.tables[table][i]["created"] < cutoff
        ]

    def count_deletable(self, table: str, last_id: int, exclude: list[int], minutes: int) -> int:
        return len(self._deletable(table, last_id, exclude, minutes))

    def delete_chunk(self, table: str, last_id: int, exclude: list[int], minutes: int, limit: int) -> int:
        self._check("delete_chunk")
        ids = self._deletable(table, last_id, exclude, minutes)[:limit]
        for i in ids:
            del self.tables[table][i]
        return len(ids)


class Captured:
    def __init__(self) -> None:
        self.stream = io.StringIO()
        self.log = Logger("json", self.stream)

    def lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.stream.getvalue().splitlines()]

    def records(self, table: str | None = None) -> list[dict[str, Any]]:
        return [x for x in self.lines() if "log_table" in x and (table is None or x["log_table"] == table)]

    def events(self, name: str) -> list[dict[str, Any]]:
        return [x for x in self.lines() if x.get("event") == name]


@pytest.fixture
def env() -> dict[str, str]:
    return {"MYSQL_HOST": "db.example.test", "MYSQL_USER": "forwarder", "MYSQL_PASSWORD": PASSWORD}


@pytest.fixture
def out() -> Captured:
    return Captured()


@pytest.fixture
def clock():
    return lambda: NOW.timestamp()
