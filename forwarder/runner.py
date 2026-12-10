"""Forward new rows of each log table to stdout, then delete forwarded rows older than the retention period."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from .config import Config
from .log import Logger
from .rows import format_row
from .state import MAX_GAPS, State

DELETE_CHUNK = 5000


class Db(Protocol):
    def load_state(self, table: str) -> State | None: ...
    def save_state(self, table: str, state: State) -> None: ...
    def max_id(self, table: str) -> int | None: ...
    def fetch_after(self, table: str, last_id: int, limit: int) -> list[dict[str, Any]]: ...
    def fetch_ids(self, table: str, ids: list[int]) -> list[dict[str, Any]]: ...
    def count_deletable(self, table: str, last_id: int, exclude: list[int], cutoff: datetime) -> int: ...
    def delete_chunk(self, table: str, last_id: int, exclude: list[int], cutoff: datetime, limit: int) -> int: ...


@dataclass
class TableResult:
    table: str
    forwarded: int = 0
    gaps_filled: int = 0
    gaps_open: int = 0
    gaps_expired: int = 0
    deleted: int = 0
    last_id: int = 0
    backlog: bool = False
    reset: bool = False
    error: str | None = None


@dataclass
class Result:
    tables: list[TableResult] = field(default_factory=list)
    dry_run: bool = False
    duration_seconds: float = 0.0

    @property
    def failed(self) -> bool:
        return any(t.error for t in self.tables)


def _add_gap(state: State, start: int, end: int, now: float, table: str, log: Logger) -> None:
    """Remember ids start..end (inclusive) as missing."""
    room = MAX_GAPS - len(state.gaps)
    count = end - start + 1
    if count > room:
        log.warning(
            "gap_too_large",
            table=table,
            first_id=start,
            last_id=end,
            tracked=max(room, 0),
            message="too many missing ids to track; rows appearing later with the untracked ids are not forwarded",
        )
        end = start + max(room, 0) - 1
    for i in range(start, end + 1):
        state.gaps.setdefault(i, now)


def forward_table(
    db: Db, cfg: Config, log: Logger, table: str, now: Callable[[], float] = time.time, delete: bool = True
) -> TableResult:
    res = TableResult(table=table)
    state = db.load_state(table) or State()
    top = db.max_id(table)

    # TRUNCATE TABLE restarts the ids: the position would be ahead of every new row and skip them all.
    if state.last_id and top is not None and top < state.last_id:
        log.warning(
            "table_reset",
            table=table,
            position=state.last_id,
            max_id=top,
            message="highest id is below the saved position (table truncated?): forwarding from the start",
        )
        state = State()
        res.reset = True

    tz = cfg.tz
    emit: Callable[[dict[str, Any]], None] = (lambda row: None) if cfg.dry_run else log.record
    t = now()

    # 1. rows that were missing earlier and have appeared since
    if state.gaps:
        for row in db.fetch_ids(table, sorted(state.gaps)):
            emit(format_row(table, row, tz, t))
            state.gaps.pop(int(row["id"]), None)
            res.forwarded += 1
            res.gaps_filled += 1

    # 2. new rows, in id order
    while res.forwarded < cfg.max_rows_per_run:
        limit = min(cfg.batch_size, cfg.max_rows_per_run - res.forwarded)
        rows = db.fetch_after(table, state.last_id, limit)
        for row in rows:
            rid = int(row["id"])
            if rid > state.last_id + 1 and state.last_id > 0:
                _add_gap(state, state.last_id + 1, rid - 1, t, table, log)
            emit(format_row(table, row, tz, t))
            state.last_id = rid
            res.forwarded += 1
        if len(rows) < limit:
            break
    else:
        res.backlog = True
        log.warning(
            "backlog",
            table=table,
            message=f"MAX_ROWS_PER_RUN ({cfg.max_rows_per_run}) reached: the rest follows in the next run",
        )

    # 3. give up on gaps older than the timeout (rolled back, or ids skipped by InnoDB)
    cutoff = t - cfg.gap_timeout_minutes * 60
    expired = sorted(i for i, seen in state.gaps.items() if seen < cutoff)
    for i in expired:
        del state.gaps[i]
    res.gaps_expired = len(expired)
    if expired:
        log.info("gaps_expired", table=table, count=len(expired), ids=expired[:20])
    res.gaps_open = len(state.gaps)
    res.last_id = state.last_id

    # `created` is a wall-clock time in MISP's time zone: compare it with the cutoff in that zone.
    cutoff = datetime.fromtimestamp(t - cfg.retention_minutes * 60, tz).replace(tzinfo=None)

    if cfg.dry_run:
        res.deleted = db.count_deletable(table, state.last_id, sorted(state.gaps), cutoff)
        return res

    # Saved before deleting and after printing: a crash in between prints rows again (never loses them).
    db.save_state(table, state)

    # 4. retention: only rows already forwarded (id <= position, not an open gap)
    exclude = sorted(state.gaps)
    while delete:
        n = db.delete_chunk(table, state.last_id, exclude, cutoff, DELETE_CHUNK)
        res.deleted += n
        if n < DELETE_CHUNK:
            break
    return res


def run(db: Db, cfg: Config, log: Logger, now: Callable[[], float] = time.time, delete: bool = True) -> Result:
    result = Result(dry_run=cfg.dry_run)
    for table in cfg.tables:
        try:
            result.tables.append(forward_table(db, cfg, log, table, now, delete))
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"[:1000]
            log.error("table_failed", table=table, error=msg)
            result.tables.append(TableResult(table=table, error=msg))
    return result
