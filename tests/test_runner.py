from forwarder.config import load
from forwarder.runner import run
from forwarder.state import MAX_GAPS, State

from .conftest import NOW, FakeDb, log_row


def cfg(env, **over):
    env = dict(env)
    env.update({k.upper(): str(v) for k, v in over.items()})
    return load(env)


def ids(records):
    return [r["id"] for r in records]


def test_first_run_forwards_everything_in_order(env, out, clock):
    db = FakeDb({"logs": [log_row(3), log_row(1), log_row(2)], "audit_logs": []})
    result = run(db, cfg(env), out.log, clock)
    assert ids(out.records("logs")) == [1, 2, 3]
    assert db.state["logs"].last_id == 3
    assert not result.failed
    assert result.tables[0].forwarded == 3


def test_output_keeps_misp_fields(env, out, clock):
    db = FakeDb({"logs": [log_row(1, title="Event (1): ünïcode")]})
    run(db, cfg(env, log_tables="logs"), out.log, clock)
    rec = out.records()[0]
    assert rec["title"] == "Event (1): ünïcode"
    assert rec["created"] == "2026-12-08 12:00:00"
    assert rec["log_table"] == "logs"
    assert set(rec) >= {"id", "title", "created", "model", "model_id", "action", "user_id", "change", "email", "org"}
    assert "ünïcode" in out.stream.getvalue()  # not \\u escaped


def test_second_run_forwards_only_new_rows(env, out, clock):
    db = FakeDb({"logs": [log_row(1), log_row(2)]})
    c = cfg(env, log_tables="logs")
    run(db, c, out.log, clock)
    db.add("logs", log_row(3))
    run(db, c, out.log, clock)
    assert ids(out.records()) == [1, 2, 3]


def test_nothing_new(env, out, clock):
    db = FakeDb({"logs": [log_row(1)]})
    c = cfg(env, log_tables="logs")
    run(db, c, out.log, clock)
    result = run(db, c, out.log, clock)
    assert result.tables[0].forwarded == 0
    assert ids(out.records()) == [1]


def test_gap_is_filled_when_row_appears_later(env, out, clock):
    db = FakeDb({"logs": [log_row(1), log_row(3)]})
    c = cfg(env, log_tables="logs")
    run(db, c, out.log, clock)
    assert db.state["logs"].gaps.keys() == {2}
    db.add("logs", log_row(2))  # a transaction committed late
    result = run(db, c, out.log, clock)
    assert ids(out.records()) == [1, 3, 2]
    assert result.tables[0].gaps_filled == 1
    assert db.state["logs"].gaps == {}


def test_gap_expires(env, out):
    db = FakeDb({"logs": [log_row(1), log_row(3)]})
    c = cfg(env, log_tables="logs", gap_timeout_minutes=60)
    run(db, c, out.log, lambda: NOW.timestamp())
    result = run(db, c, out.log, lambda: NOW.timestamp() + 3601)
    assert result.tables[0].gaps_expired == 1
    assert db.state["logs"].gaps == {}
    assert out.events("gaps_expired")[0]["ids"] == [2]


def test_too_many_gaps_are_capped(env, out, clock):
    db = FakeDb({"logs": [log_row(1), log_row(MAX_GAPS + 500)]})
    run(db, cfg(env, log_tables="logs"), out.log, clock)
    assert len(db.state["logs"].gaps) == MAX_GAPS
    assert out.events("gap_too_large")


def test_no_gaps_recorded_below_first_row(env, out, clock):
    db = FakeDb({"logs": [log_row(500)]})  # older rows deleted earlier
    run(db, cfg(env, log_tables="logs"), out.log, clock)
    assert db.state["logs"].gaps == {}


def test_retention_deletes_only_old_forwarded_rows(env, out, clock):
    db = FakeDb({"logs": [log_row(1, 300), log_row(2, 200), log_row(3, 10)]})
    result = run(db, cfg(env, log_tables="logs", retention_minutes=120), out.log, clock)
    assert sorted(db.tables["logs"]) == [3]
    assert result.tables[0].deleted == 2
    assert ids(out.records()) == [1, 2, 3]  # printed before deletion


def test_retention_never_deletes_unforwarded_rows(env, out, clock):
    db = FakeDb({"logs": [log_row(i, 300) for i in range(1, 11)]})
    c = cfg(env, log_tables="logs", retention_minutes=0, batch_size=2, max_rows_per_run=4)
    result = run(db, c, out.log, clock)
    assert result.tables[0].backlog
    assert sorted(db.tables["logs"]) == [5, 6, 7, 8, 9, 10]
    run(db, c, out.log, clock)
    run(db, c, out.log, clock)
    assert db.tables["logs"] == {}
    assert ids(out.records()) == list(range(1, 11))


def test_retention_keeps_open_gap_ids(env, out, clock):
    db = FakeDb({"logs": [log_row(1, 300), log_row(3, 300)]})
    c = cfg(env, log_tables="logs", retention_minutes=0)
    run(db, c, out.log, clock)
    db.add("logs", log_row(2, 300))  # appears after the forward step of the same run would have deleted it
    db.state["logs"] = State(last_id=3, gaps={2: NOW.timestamp()})
    # delete step alone: id 2 is an open gap, so it must survive until forwarded
    assert db.count_deletable("logs", 3, [2], NOW.replace(tzinfo=None)) == 0
    run(db, c, out.log, clock)
    assert 2 in ids(out.records())


def test_table_reset_is_detected(env, out, clock):
    db = FakeDb({"logs": [log_row(1), log_row(2), log_row(3)]})
    c = cfg(env, log_tables="logs")
    run(db, c, out.log, clock)
    db.tables["logs"] = {}
    db.add("logs", log_row(1))  # TRUNCATE restarted the ids
    result = run(db, c, out.log, clock)
    assert result.tables[0].reset
    assert out.events("table_reset")
    assert ids(out.records()) == [1, 2, 3, 1]


def test_dry_run_prints_and_changes_nothing(env, out, clock):
    db = FakeDb({"logs": [log_row(1, 300), log_row(2)]})
    result = run(db, cfg(env, log_tables="logs", dry_run="true"), out.log, clock)
    assert out.records() == []
    assert db.saves == 0
    assert sorted(db.tables["logs"]) == [1, 2]
    assert result.tables[0].forwarded == 2
    assert result.tables[0].deleted == 1  # would delete


def test_state_saved_before_delete(env, out, clock):
    db = FakeDb({"logs": [log_row(1, 300)]})
    db.fail_on = "delete_chunk"
    result = run(db, cfg(env, log_tables="logs"), out.log, clock)
    assert result.failed
    assert db.state["logs"].last_id == 1  # the next run does not print row 1 again
    assert out.events("table_failed")


def test_failure_in_one_table_does_not_stop_the_other(env, out, clock):
    db = FakeDb({"logs": [log_row(1)], "audit_logs": [{"id": 1, "created": NOW.replace(tzinfo=None)}]})
    real = db.fetch_after

    def flaky(table, last_id, limit):
        if table == "logs":
            raise RuntimeError("boom")
        return real(table, last_id, limit)

    db.fetch_after = flaky
    result = run(db, cfg(env), out.log, clock)
    assert result.failed
    assert [t.error is not None for t in result.tables] == [True, False]
    assert ids(out.records("audit_logs")) == [1]


def test_large_table_in_batches(env, out, clock):
    db = FakeDb({"logs": [log_row(i) for i in range(1, 2501)]})
    run(db, cfg(env, log_tables="logs", batch_size=1000), out.log, clock)
    assert ids(out.records()) == list(range(1, 2501))


def test_retention_uses_misp_timezone(env, out, clock):
    # MISP with TZ=America/New_York (UTC-5 in December) writes `created` five hours behind UTC.
    def ny_row(i, minutes_ago):
        return log_row(i, minutes_ago + 300)

    db = FakeDb({"logs": [ny_row(1, 150), ny_row(2, 125), ny_row(3, 100)]})
    result = run(db, cfg(env, log_tables="logs", misp_timezone="America/New_York"), out.log, clock)
    assert sorted(db.tables["logs"]) == [3]
    assert result.tables[0].deleted == 2


def test_timestamp_converted_from_misp_timezone(env, out, clock):
    db = FakeDb({"logs": [log_row(1)]})  # created 12:00 wall clock
    run(db, cfg(env, log_tables="logs", misp_timezone="America/New_York"), out.log, clock)
    rec = out.records()[0]
    assert rec["timestamp"] == "2026-12-08T17:00:00Z"
    assert rec["created"] == "2026-12-08 12:00:00"  # MISP's value, unchanged


def test_repeated_hour_resolved_with_run_time(env, out):
    from datetime import UTC, datetime

    c = cfg(env, log_tables="logs", misp_timezone="America/New_York", retention_minutes=10000)
    db = FakeDb({"logs": [log_row(1, created=datetime(2026, 11, 1, 1, 30))]})
    run(db, c, out.log, lambda: datetime(2026, 11, 1, 5, 30, 2, tzinfo=UTC).timestamp())
    db.add("logs", log_row(2, created=datetime(2026, 11, 1, 1, 30)))
    run(db, c, out.log, lambda: datetime(2026, 11, 1, 6, 30, 2, tzinfo=UTC).timestamp())
    assert [r["timestamp"] for r in out.records()] == ["2026-11-01T05:30:00Z", "2026-11-01T06:30:00Z"]
    assert [r["created"] for r in out.records()] == ["2026-11-01 01:30:00"] * 2
