import json
from datetime import datetime
from decimal import Decimal

import brotli

from forwarder.rows import BROTLI_HEADER, format_row


def test_logs_row():
    row = {"id": 1, "created": datetime(2026, 1, 2, 3, 4, 5), "change": b"a\xffb", "n": Decimal(3)}
    out = format_row("logs", row)
    assert out == {
        "timestamp": "2026-01-02T03:04:05Z",
        "level": "INFO",
        "id": 1,
        "created": "2026-01-02 03:04:05",
        "change": "a\ufffdb",
        "n": 3,
        "log_table": "logs",
    }
    assert next(iter(out)) == "timestamp"


def test_levels_follow_misp_syslog_severity():
    assert format_row("logs", {"action": "error"})["level"] == "ERROR"
    for action in ("warning", "login_fail", "auth_fail", "change_pw", "version_warning"):
        assert format_row("logs", {"action": action})["level"] == "WARNING"
    assert format_row("logs", {"action": "add"})["level"] == "INFO"
    assert format_row("audit_logs", {"action": "login_fail"})["level"] == "WARNING"


def test_missing_created():
    assert format_row("logs", {"id": 1})["timestamp"] is None


def test_audit_ip_v4_and_v6():
    assert format_row("audit_logs", {"ip": bytes([192, 0, 2, 1])})["ip"] == "192.0.2.1"
    assert format_row("audit_logs", {"ip": bytes(15) + b"\x01"})["ip"] == "::1"
    assert format_row("audit_logs", {"ip": None})["ip"] is None


def test_audit_change_plain_json():
    change = json.dumps({"info": ["a", "b"]}).encode()
    assert format_row("audit_logs", {"change": change})["change"] == {"info": ["a", "b"]}


def test_audit_change_brotli():
    change = BROTLI_HEADER + brotli.compress(json.dumps({"x": 1}).encode())
    assert format_row("audit_logs", {"change": change})["change"] == {"x": 1}


def test_audit_change_broken_brotli():
    out = format_row("audit_logs", {"change": BROTLI_HEADER + b"not brotli"})["change"]
    assert "_undecodable" in out


def test_audit_change_not_json():
    assert format_row("audit_logs", {"change": b"plain"})["change"] == "plain"


def test_timestamp_in_misp_timezone_summer():
    from zoneinfo import ZoneInfo

    out = format_row("logs", {"created": datetime(2026, 7, 1, 12, 0, 0)}, ZoneInfo("America/New_York"))
    assert out["timestamp"] == "2026-07-01T16:00:00Z"


# US clocks go back on 2026-11-01 at 06:00 UTC: 01:00-01:59 New York time happens twice (EDT, then EST).
def _ts(*args):
    from datetime import UTC

    return datetime(*args, tzinfo=UTC).timestamp()


def _ny(created, now):
    from zoneinfo import ZoneInfo

    return format_row("logs", {"created": created}, ZoneInfo("America/New_York"), now)["timestamp"]


def test_repeated_hour_first_pass():
    assert _ny(datetime(2026, 11, 1, 1, 30), _ts(2026, 11, 1, 5, 30, 5)) == "2026-11-01T05:30:00Z"


def test_repeated_hour_second_pass():
    assert _ny(datetime(2026, 11, 1, 1, 30), _ts(2026, 11, 1, 6, 30, 5)) == "2026-11-01T06:30:00Z"


def test_repeated_hour_first_pass_forwarded_after_clocks_went_back():
    # written 01:59 EDT, forwarded 01:10 EST: the EST reading (06:59 UTC) would be in the future
    assert _ny(datetime(2026, 11, 1, 1, 59), _ts(2026, 11, 1, 6, 10)) == "2026-11-01T05:59:00Z"


def test_repeated_hour_mysql_clock_slightly_ahead():
    assert _ny(datetime(2026, 11, 1, 1, 30), _ts(2026, 11, 1, 5, 29, 50)) == "2026-11-01T05:30:00Z"


def test_repeated_hour_forwarded_late_takes_second_pass():
    # known limit: a first-pass row forwarded over an hour late is read as the second pass
    assert _ny(datetime(2026, 11, 1, 1, 30), _ts(2026, 11, 1, 8, 0)) == "2026-11-01T06:30:00Z"


def test_repeated_hour_without_now_takes_first_pass():
    assert _ny(datetime(2026, 11, 1, 1, 30), None) == "2026-11-01T05:30:00Z"


def test_hours_around_the_changes_unaffected():
    now = _ts(2026, 11, 1, 12, 0)
    assert _ny(datetime(2026, 11, 1, 0, 59), now) == "2026-11-01T04:59:00Z"
    assert _ny(datetime(2026, 11, 1, 2, 0), now) == "2026-11-01T07:00:00Z"
    # clocks go forward on 2026-03-08 at 07:00 UTC (02:00 -> 03:00 New York): nothing repeated
    now = _ts(2026, 3, 8, 12, 0)
    assert _ny(datetime(2026, 3, 8, 1, 59), now) == "2026-03-08T06:59:00Z"
    assert _ny(datetime(2026, 3, 8, 3, 0), now) == "2026-03-08T07:00:00Z"
