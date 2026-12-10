"""Turn database rows into the JSON objects printed on stdout."""

from __future__ import annotations

import ipaddress
import json
from datetime import UTC, date, datetime, tzinfo
from decimal import Decimal
from typing import Any

import brotli

# The severity MISP itself gives these actions when it writes to syslog (Log::ERROR_ACTIONS, WARNING_ACTIONS).
ERROR_ACTIONS = frozenset({"error"})
WARNING_ACTIONS = frozenset({"warning", "change_pw", "login_fail", "version_warning", "auth_fail"})

# MISP's AuditLog::BROTLI_HEADER: prefix of audit_logs.change when MISP.log_new_audit_compress is on.
BROTLI_HEADER = b"\xce\xb2\xcf\x81"


def _scalar(value: Any) -> Any:
    if isinstance(value, datetime):
        # MISP's own format for `created`, unchanged (no time zone: MISP writes it in its PHP time zone)
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return value


def _audit_ip(value: Any) -> Any:
    """audit_logs.ip is VARBINARY(16): the packed IPv4 or IPv6 address."""
    if isinstance(value, (bytes, bytearray)) and len(value) in (4, 16):
        return str(ipaddress.ip_address(bytes(value)))
    return _scalar(value)


def _audit_change(value: Any) -> Any:
    """audit_logs.change is a BLOB holding JSON, Brotli-compressed when it carries BROTLI_HEADER."""
    if value is None:
        return None
    raw = bytes(value) if isinstance(value, (bytes, bytearray)) else str(value).encode()
    if raw.startswith(BROTLI_HEADER):
        try:
            raw = brotli.decompress(raw[len(BROTLI_HEADER) :])
        except brotli.error:
            return {"_undecodable": raw.hex()[:2000]}
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except ValueError:
        return text


def level_for(action: Any) -> str:
    if action in ERROR_ACTIONS:
        return "ERROR"
    if action in WARNING_ACTIONS:
        return "WARNING"
    return "INFO"


# How far MySQL's clock (which MISP's `created` follows) may run ahead of the job's before a time counts as future.
CLOCK_SKEW_SECONDS = 300


def to_utc(created: datetime, tz: tzinfo = UTC, now: float | None = None) -> datetime:
    """A naive `created` in time zone `tz` as an aware UTC datetime.

    When clocks go back, one hour of wall-clock times happens twice and `created` alone cannot tell which. Rows are
    forwarded soon after MISP writes them, so such a time is read as the latest of its two instants that is not
    after `now` (epoch seconds, the time of the run). Correct for rows forwarded within an hour of being written;
    without `now`, the first instant.
    """
    first = created.replace(tzinfo=tz, fold=0).astimezone(UTC)
    second = created.replace(tzinfo=tz, fold=1).astimezone(UTC)
    if first == second or now is None:
        return first
    # Both instants must show `created` on the clock; otherwise it is a time skipped when clocks went forward.
    if any(c.astimezone(tz).replace(tzinfo=None) != created for c in (first, second)):
        return first
    limit = now + CLOCK_SKEW_SECONDS
    past = [c for c in (first, second) if c.timestamp() <= limit]
    return max(past) if past else first


def event_time(created: Any, tz: tzinfo = UTC, now: float | None = None) -> str | None:
    """`created` as ISO 8601 UTC. MISP stores it without a time zone, in its own time zone `tz` (MISP_TIMEZONE)."""
    if isinstance(created, datetime):
        return to_utc(created, tz, now).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


def format_row(table: str, row: dict[str, Any], tz: tzinfo = UTC, now: float | None = None) -> dict[str, Any]:
    """One output object: `timestamp` (when MISP wrote the entry) and `level` first, then MISP's column names and
    values, then `log_table` naming the source table. `now`: the time of the run (see `to_utc`)."""
    out: dict[str, Any] = {
        "timestamp": event_time(row.get("created"), tz, now),
        "level": level_for(row.get("action")),
    }
    for key, value in row.items():
        if table == "audit_logs" and key == "ip":
            out[key] = _audit_ip(value)
        elif table == "audit_logs" and key == "change":
            out[key] = _audit_change(value)
        else:
            out[key] = _scalar(value)
    out["log_table"] = table
    return out
