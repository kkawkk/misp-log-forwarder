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
