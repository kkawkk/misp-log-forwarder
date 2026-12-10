"""Configuration from environment variables, validated at startup."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}

# The MISP tables this job knows how to read.
KNOWN_TABLES = ("logs", "audit_logs")
TLS_MODES = ("verify", "required", "disabled")
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_]{1,64}$")


class ConfigError(ValueError):
    """Invalid or missing configuration. Messages never contain the password."""


@dataclass(frozen=True)
class Config:
    host: str
    user: str
    password: str = field(repr=False)
    port: int = 3306
    database: str = "misp"
    tls: str = "verify"
    state_database: str = "misp_log_forwarder"
    tables: tuple[str, ...] = KNOWN_TABLES
    retention_minutes: int = 120
    gap_timeout_minutes: int = 60
    batch_size: int = 1000
    max_rows_per_run: int = 100000
    connect_timeout: int = 30
    dry_run: bool = False
    poll_interval_seconds: int = 0
    health_port: int = 0
    health_max_age_seconds: int = 300
    log_format: str = "json"
    misp_timezone: str = "UTC"

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.misp_timezone)


def _timezone(env: Mapping[str, str]) -> str:
    value = env.get("MISP_TIMEZONE", "").strip() or "UTC"
    try:
        ZoneInfo(value)
    except ZoneInfoNotFoundError, ValueError:
        raise ConfigError(
            f"MISP_TIMEZONE must be an IANA time zone such as UTC or America/New_York, got {value!r}"
        ) from None
    return value


def parse_log_format(env: Mapping[str, str]) -> str:
    value = env.get("LOG_FORMAT", "").strip().lower() or "json"
    if value not in ("json", "text"):
        raise ConfigError(f"LOG_FORMAT must be 'json' or 'text', got {value!r}")
    return value


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def _int(env: Mapping[str, str], name: str, default: int, low: int, high: int | None = None) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from None
    if value < low or (high is not None and value > high):
        limit = f"between {low} and {high}" if high is not None else f"at least {low}"
        raise ConfigError(f"{name} must be {limit}, got {raw!r}")
    return value


def _identifier(env: Mapping[str, str], name: str, default: str) -> str:
    value = env.get(name, "").strip() or default
    if not _IDENTIFIER.match(value):
        raise ConfigError(f"{name} must be a plain database name (letters, digits, underscore), got {value!r}")
    return value


def _required(env: Mapping[str, str], name: str, strip: bool = True) -> str:
    raw = env.get(name, "")
    value = raw.strip() if strip else raw
    if not value.strip():
        raise ConfigError(f"{name} is required")
    return value


def load(env: Mapping[str, str] | None = None) -> Config:
    """Read and validate the configuration. Raises ConfigError on the first problem."""
    env = os.environ if env is None else env

    log_format = parse_log_format(env)
    host = _required(env, "MYSQL_HOST")
    user = _required(env, "MYSQL_USER")
    password = _required(env, "MYSQL_PASSWORD", strip=False)

    tls = env.get("MYSQL_TLS", "").strip().lower() or "verify"
    if tls not in TLS_MODES:
        raise ConfigError(f"MYSQL_TLS must be one of {', '.join(TLS_MODES)}, got {tls!r}")

    database = _identifier(env, "MYSQL_DATABASE", "misp")
    state_database = _identifier(env, "STATE_DATABASE", "misp_log_forwarder")
    if state_database == database:
        raise ConfigError(
            "STATE_DATABASE must differ from MYSQL_DATABASE: the job keeps its state out of MISP's schema"
        )

    raw_tables = env.get("LOG_TABLES", "").strip() or ",".join(KNOWN_TABLES)
    tables: list[str] = []
    for t in raw_tables.split(","):
        t = t.strip()
        if t and t not in tables:
            tables.append(t)
    unknown = [t for t in tables if t not in KNOWN_TABLES]
    if unknown:
        raise ConfigError(f"LOG_TABLES may only contain {', '.join(KNOWN_TABLES)}, got {unknown}")
    if not tables:
        raise ConfigError("LOG_TABLES must list at least one table")

    batch_size = _int(env, "BATCH_SIZE", 1000, 1, 10000)
    poll = _int(env, "POLL_INTERVAL_SECONDS", 0, 0, 3600)
    health_port = _int(env, "HEALTH_PORT", 0, 0, 65535)
    if health_port and not poll:
        raise ConfigError("HEALTH_PORT needs continuous mode (POLL_INTERVAL_SECONDS above 0)")
    health_max_age = _int(env, "HEALTH_MAX_AGE_SECONDS", 300, 10, 86400)
    if health_port and health_max_age < 2 * poll:
        raise ConfigError("HEALTH_MAX_AGE_SECONDS must be at least twice POLL_INTERVAL_SECONDS")
    return Config(
        host=host,
        user=user,
        password=password,
        port=_int(env, "MYSQL_PORT", 3306, 1, 65535),
        database=database,
        tls=tls,
        state_database=state_database,
        tables=tuple(tables),
        retention_minutes=_int(env, "RETENTION_MINUTES", 120, 0),
        gap_timeout_minutes=_int(env, "GAP_TIMEOUT_MINUTES", 60, 1),
        batch_size=batch_size,
        max_rows_per_run=_int(env, "MAX_ROWS_PER_RUN", 100000, batch_size),
        connect_timeout=_int(env, "MYSQL_CONNECT_TIMEOUT", 30, 1, 600),
        dry_run=_bool(env, "DRY_RUN", False),
        poll_interval_seconds=poll,
        health_port=health_port,
        health_max_age_seconds=health_max_age,
        log_format=log_format,
        misp_timezone=_timezone(env),
    )
