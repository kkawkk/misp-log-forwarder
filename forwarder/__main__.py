"""Entry point: python -m forwarder.

Run once (POLL_INTERVAL_SECONDS=0, for a scheduled job): exit codes 0 success, 1 a table failed,
2 configuration/connection error. Continuous (POLL_INTERVAL_SECONDS>0): runs until stopped (SIGTERM), exit 0.
"""

from __future__ import annotations

import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from . import build_info, config
from .health import Health, serve
from .log import Logger
from .runner import Result, run

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2

# Continuous mode
DELETE_EVERY_SECONDS = 60
HEARTBEAT_EVERY_SECONDS = 900
MAX_BACKOFF_SECONDS = 60


def _err(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"[:1000]


def _summary(result: Result) -> dict[str, Any]:
    return {
        "tables": {t.table: {k: v for k, v in asdict(t).items() if k != "table"} for t in result.tables},
        "forwarded": sum(t.forwarded for t in result.tables),
        "deleted": sum(t.deleted for t in result.tables),
        "dry_run": result.dry_run,
        "duration_seconds": result.duration_seconds,
    }


class StateError(Exception):
    """The state table could not be created (missing privileges or schema)."""


def _open(cfg: config.Config, connect: Callable[[config.Config], Any], log: Logger) -> Any:
    """Connect, take the lock and create the state table. Returns the database, or None if the lock is taken."""
    db = connect(cfg)
    try:
        if not db.lock():
            db.close()
            return None
        db.ensure_state_table()
    except Exception as exc:
        db.close()
        raise StateError(_err(exc)) from exc
    log.info("connected", mysql_version=db.server_version())
    return db


def run_once(cfg: config.Config, connect: Callable[[config.Config], Any], log: Logger) -> int:
    started = time.monotonic()
    try:
        db = _open(cfg, connect, log)
    except StateError as exc:
        log.error("state_error", error=str(exc))
        return EXIT_CONFIG
    except Exception as exc:
        log.error("connection_error", error=_err(exc))
        return EXIT_CONFIG
    if db is None:
        log.warning("already_running", message="another run holds the lock; nothing done")
        return EXIT_OK
    try:
        result = run(db, cfg, log)
    finally:
        db.close()
    result.duration_seconds = round(time.monotonic() - started, 3)
    if result.failed:
        log.error("summary", **_summary(result))
        return EXIT_FAILED
    log.info("summary", **_summary(result))
    return EXIT_OK


def run_forever(
    cfg: config.Config,
    connect: Callable[[config.Config], Any],
    log: Logger,
    stop: threading.Event,
    health: Health | None = None,
) -> int:
    db = None
    backoff = cfg.poll_interval_seconds
    waiting_logged = False
    last_delete: float | None = None  # monotonic time of the last retention delete; None: not yet
    last_heartbeat = time.monotonic()
    totals = {"cycles": 0, "forwarded": 0, "deleted": 0, "failed_cycles": 0}

    while not stop.is_set():
        if db is None:
            try:
                db = _open(cfg, connect, log)
            except Exception as exc:
                event = "state_error" if isinstance(exc, StateError) else "connection_error"
                log.error(event, error=str(exc) if isinstance(exc, StateError) else _err(exc), retry_in_seconds=backoff)
                stop.wait(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)
                continue
            if db is None:
                if health:
                    health.progress("waiting_for_lock")  # a healthy standby
                if not waiting_logged:
                    log.warning("already_running", message="another instance holds the lock; waiting for it")
                    waiting_logged = True
                stop.wait(cfg.poll_interval_seconds)
                continue
            waiting_logged = False
            backoff = cfg.poll_interval_seconds

        started = time.monotonic()
        delete = last_delete is None or started - last_delete >= DELETE_EVERY_SECONDS
        result = run(db, cfg, log, delete=delete)
        result.duration_seconds = round(time.monotonic() - started, 3)
        if delete:
            last_delete = started
        totals["cycles"] += 1
        totals["forwarded"] += sum(t.forwarded for t in result.tables)
        totals["deleted"] += sum(t.deleted for t in result.tables)
        if result.failed:
            totals["failed_cycles"] += 1
            log.error("summary", **_summary(result))
            # the connection may be broken: reconnect (and re-take the lock) before the next cycle
            db.close()
            db = None
        elif health:
            health.progress("forwarding")

        if time.monotonic() - last_heartbeat >= HEARTBEAT_EVERY_SECONDS:
            log.info("heartbeat", **totals, last_ids={t.table: t.last_id for t in result.tables if not t.error})
            totals = dict.fromkeys(totals, 0)
            last_heartbeat = time.monotonic()
        stop.wait(cfg.poll_interval_seconds)

    if db is not None:
        db.close()
    log.info("stopped", **totals)
    return EXIT_OK


def main(env: dict[str, str] | None = None, connect=None, stop: threading.Event | None = None) -> int:
    import os

    env = dict(os.environ) if env is None else env
    try:
        log_format = config.parse_log_format(env)
    except config.ConfigError:
        log_format = "json"
    log = Logger(log_format)
    # Mask the password in every line even before it has been validated.
    log.add_secret(env.get("MYSQL_PASSWORD", ""))

    try:
        cfg = config.load(env)
    except config.ConfigError as exc:
        log.error("config_error", error=str(exc))
        return EXIT_CONFIG

    version, revision = build_info(env)
    log.info(
        "start",
        version=version,
        revision=revision,
        mode="continuous" if cfg.poll_interval_seconds else "once",
        host=cfg.host,
        database=cfg.database,
        state_database=cfg.state_database,
        tables=list(cfg.tables),
        retention_minutes=cfg.retention_minutes,
        misp_timezone=cfg.misp_timezone,
        gap_timeout_minutes=cfg.gap_timeout_minutes,
        poll_interval_seconds=cfg.poll_interval_seconds,
        health_port=cfg.health_port,
        tls=cfg.tls,
        dry_run=cfg.dry_run,
    )
    if cfg.tls != "verify":
        log.warning("tls_verification_disabled", message=f"MYSQL_TLS={cfg.tls}: use for testing only")

    if connect is None:
        from .db import Database

        connect = Database

    if not cfg.poll_interval_seconds:
        return run_once(cfg, connect, log)

    health = server = None
    if cfg.health_port:
        health = Health(cfg.health_max_age_seconds)
        try:
            server = serve(health, cfg.health_port)
        except OSError as exc:
            log.error("config_error", error=f"HEALTH_PORT {cfg.health_port}: {exc}")
            return EXIT_CONFIG
        log.info("health_endpoint", port=server.server_address[1], path="/healthz")

    if stop is None:
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
    try:
        return run_forever(cfg, connect, log, stop, health)
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    sys.exit(main())
