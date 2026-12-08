import json
import threading
import urllib.error
import urllib.request

import pytest

from forwarder.__main__ import EXIT_CONFIG, EXIT_OK, main
from forwarder.config import ConfigError, load
from forwarder.health import Health, serve

from .conftest import FakeDb, log_row


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def get(port, path="/healthz"):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null") if e.code == 503 else None


def test_healthy_until_max_age():
    clock = Clock()
    h = Health(60, clock)
    assert h.status()[0]  # starting counts as progress
    clock.t += 59
    assert h.status()[0]
    clock.t += 2
    ok, body = h.status()
    assert not ok
    assert body["status"] == "unhealthy"
    h.progress("forwarding")
    assert h.status() == (True, {"status": "ok", "state": "forwarding", "seconds_since_progress": 0.0})


def test_endpoint_200_503_404():
    clock = Clock()
    h = Health(60, clock)
    server = serve(h, 0, "127.0.0.1")
    port = server.server_address[1]
    try:
        assert get(port)[0] == 200
        clock.t += 120
        status, body = get(port)
        assert status == 503
        assert body["status"] == "unhealthy"
        assert get(port, "/other")[0] == 404
    finally:
        server.shutdown()
        server.server_close()


def test_config(env):
    with pytest.raises(ConfigError, match="HEALTH_PORT needs continuous mode"):
        load({**env, "HEALTH_PORT": "8081"})
    with pytest.raises(ConfigError, match="HEALTH_MAX_AGE_SECONDS"):
        load({**env, "HEALTH_PORT": "8081", "POLL_INTERVAL_SECONDS": "60", "HEALTH_MAX_AGE_SECONDS": "100"})
    cfg = load({**env, "HEALTH_PORT": "8081", "POLL_INTERVAL_SECONDS": "5"})
    assert (cfg.health_port, cfg.health_max_age_seconds) == (8081, 300)


class StopAfter(threading.Event):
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


def test_main_serves_health_and_marks_progress(env, capsys, monkeypatch):
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    db = FakeDb({"logs": [log_row(1)], "audit_logs": []})
    seen = {}

    def probe(i):
        seen[i] = get(port)

    rc = main(
        {**env, "POLL_INTERVAL_SECONDS": "5", "HEALTH_PORT": str(port)}, connect=lambda c: db, stop=StopAfter(2, probe)
    )
    assert rc == EXIT_OK
    assert seen[1][0] == 200
    assert seen[1][1]["state"] == "forwarding"
    out = capsys.readouterr().out
    assert '"event": "health_endpoint"' in out
    # the server is shut down with the loop
    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2)


def test_waiting_for_lock_is_healthy(env, capsys):
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    db = FakeDb()
    db.locked = True
    seen = {}
    main(
        {**env, "POLL_INTERVAL_SECONDS": "5", "HEALTH_PORT": str(port)},
        connect=lambda c: db,
        stop=StopAfter(1, lambda i: seen.setdefault(i, get(port))),
    )
    assert seen[1][0] == 200
    assert seen[1][1]["state"] == "waiting_for_lock"


def test_port_in_use_is_a_config_error(env, capsys):
    import socket

    with socket.socket() as s:
        s.bind(("0.0.0.0", 0))  # noqa: S104 - occupy a port on all interfaces, like the server would
        s.listen()
        port = s.getsockname()[1]
        rc = main({**env, "POLL_INTERVAL_SECONDS": "5", "HEALTH_PORT": str(port)}, connect=lambda c: FakeDb())
    assert rc == EXIT_CONFIG
    assert "HEALTH_PORT" in capsys.readouterr().out
