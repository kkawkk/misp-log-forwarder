import json
import threading

import forwarder.__main__ as entry
from forwarder.__main__ import EXIT_CONFIG, EXIT_FAILED, EXIT_OK, main

from .conftest import PASSWORD, FakeDb, log_row


def run_main(env, db, capsys):
    rc = main(env, connect=lambda cfg: db)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    return rc, lines


def test_ok(env, capsys):
    db = FakeDb({"logs": [log_row(1)], "audit_logs": []})
    rc, lines = run_main(env, db, capsys)
    assert rc == EXIT_OK
    summary = lines[-1]
    assert summary["event"] == "summary"
    assert summary["forwarded"] == 1
    assert summary["tables"]["logs"]["last_id"] == 1
    assert db.closed


def test_config_error_exit_2(env, capsys):
    del env["MYSQL_HOST"]
    rc, lines = run_main(env, FakeDb(), capsys)
    assert rc == EXIT_CONFIG
    assert lines[0]["event"] == "config_error"


def test_connection_error_exit_2(env, capsys):
    def boom(cfg):
        raise OSError(f"cannot connect with {PASSWORD}")

    rc = main(env, connect=boom)
    out = capsys.readouterr().out
    assert rc == EXIT_CONFIG
    assert PASSWORD not in out
    assert "[REDACTED]" in out


def test_already_running(env, capsys):
    db = FakeDb()
    db.locked = True
    rc, lines = run_main(env, db, capsys)
    assert rc == EXIT_OK
    assert lines[-1]["event"] == "already_running"


def test_state_error_exit_2(env, capsys):
    db = FakeDb()
    db.fail_on = "ensure_state_table"
    rc, lines = run_main(env, db, capsys)
    assert rc == EXIT_CONFIG
    assert lines[-1]["event"] == "state_error"


def test_table_failure_exit_1(env, capsys):
    db = FakeDb({"logs": [log_row(1)], "audit_logs": []})
    db.fail_on = "save_state"
    rc, lines = run_main(env, db, capsys)
    assert rc == EXIT_FAILED
    assert lines[-1]["level"] == "ERROR"


def test_password_never_printed(env, capsys):
    db = FakeDb({"logs": [log_row(1, change=f"leaked {PASSWORD}")], "audit_logs": []})
    rc = main(env, connect=lambda cfg: db)
    out = capsys.readouterr().out
    assert rc == EXIT_OK
    # the masking also covers forwarded rows
    assert PASSWORD not in out
    assert "leaked [REDACTED]" in out


# ---------------------------------------------------------------- continuous mode


class Cycles(threading.Event):
    """Stops the loop after `n` waits; `on_wait(i)` runs before wait i returns (to change the database)."""

    def __init__(self, n, on_wait=None):
        super().__init__()
        self.n, self.calls, self.on_wait = n, 0, on_wait

    def wait(self, timeout=None):
        self.calls += 1
        if self.on_wait:
            self.on_wait(self.calls)
        if self.calls >= self.n:
            self.set()
        return self.is_set()


def continuous(env, **extra):
    return {**env, "POLL_INTERVAL_SECONDS": "5", **extra}


def lines_of(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_continuous_forwards_new_rows_until_stopped(env, capsys):
    db = FakeDb({"logs": [log_row(1)], "audit_logs": []})

    def more(i):
        db.add("logs", log_row(i + 1))

    rc = main(continuous(env), connect=lambda cfg: db, stop=Cycles(3, more))
    lines = lines_of(capsys)
    assert rc == EXIT_OK
    # wait 3 adds row 4 and stops the loop before another cycle
    assert [x["id"] for x in lines if "log_table" in x] == [1, 2, 3]
    assert lines[0]["mode"] == "continuous"
    assert lines[-1]["event"] == "stopped"
    assert lines[-1]["forwarded"] == 3
    assert db.closed
    assert not [x for x in lines if x.get("event") == "summary"]  # quiet when all is well


def test_continuous_deletes_at_most_every_interval(env, capsys, monkeypatch):
    monkeypatch.setattr(entry, "DELETE_EVERY_SECONDS", 3600)
    db = FakeDb({"logs": [log_row(1, 300)], "audit_logs": []})
    calls = []
    real = db.delete_chunk
    db.delete_chunk = lambda *a: calls.append(a) or real(*a)
    # time.monotonic() counts from boot: a recently booted machine must still delete in the first cycle
    monkeypatch.setattr(entry.time, "monotonic", lambda: 5.0)
    main(continuous(env), connect=lambda cfg: db, stop=Cycles(3))
    assert [c[0] for c in calls] == ["logs", "audit_logs"]  # first cycle only, one chunk per table


def test_continuous_retries_connection(env, capsys):
    db = FakeDb({"logs": [log_row(1)], "audit_logs": []})
    attempts = []

    def connect(cfg):
        attempts.append(1)
        if len(attempts) < 3:
            raise OSError(f"refused for {PASSWORD}")
        return db

    rc = main(continuous(env), connect=connect, stop=Cycles(3))
    out = capsys.readouterr().out
    assert rc == EXIT_OK
    assert len(attempts) == 3
    assert out.count('"connection_error"') == 2
    assert '"retry_in_seconds": 10' in out  # backoff doubles
    assert PASSWORD not in out
    assert out.count('"log_table": "logs"') == 1  # connected on the 3rd attempt, one cycle


def test_continuous_waits_for_lock(env, capsys):
    db = FakeDb({"logs": [log_row(1)], "audit_logs": []})
    db.locked = True

    def release(i):
        if i == 2:
            db.locked = False

    main(continuous(env), connect=lambda cfg: db, stop=Cycles(4, release))
    lines = lines_of(capsys)
    assert len([x for x in lines if x.get("event") == "already_running"]) == 1
    assert [x["id"] for x in lines if "log_table" in x] == [1]


def test_continuous_reconnects_after_failure(env, capsys):
    db = FakeDb({"logs": [log_row(1)], "audit_logs": []})
    db.fail_on = "save_state"
    opened = []

    def connect(cfg):
        opened.append(1)
        db.locked = False
        return db

    def fix(i):
        db.fail_on = None

    main(continuous(env), connect=connect, stop=Cycles(2, fix))
    lines = lines_of(capsys)
    assert len(opened) == 2
    assert [x["event"] for x in lines if x.get("level") == "ERROR"] == ["table_failed", "table_failed", "summary"]
    # row 1 printed in the failed cycle (state not saved), so it is printed again: at least once
    assert [x["id"] for x in lines if "log_table" in x] == [1, 1]


def test_continuous_heartbeat(env, capsys, monkeypatch):
    monkeypatch.setattr(entry, "HEARTBEAT_EVERY_SECONDS", 0)
    db = FakeDb({"logs": [log_row(1)], "audit_logs": []})
    main(continuous(env), connect=lambda cfg: db, stop=Cycles(2))
    beats = [x for x in lines_of(capsys) if x.get("event") == "heartbeat"]
    assert beats[0]["forwarded"] == 1
    assert beats[0]["last_ids"] == {"logs": 1, "audit_logs": 0}


def test_start_logs_build_version(env, capsys):
    _rc, lines = run_main({**env, "FORWARDER_VERSION": "1.2.3", "FORWARDER_REVISION": "abc123"}, FakeDb(), capsys)
    start = lines[0]
    assert (start["event"], start["version"], start["revision"]) == ("start", "1.2.3", "abc123")


def test_start_without_build_version(env, capsys):
    _rc, lines = run_main(env, FakeDb(), capsys)
    assert (lines[0]["version"], lines[0]["revision"]) == ("dev", "unknown")
