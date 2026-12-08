"""Optional HTTP health endpoint for continuous mode (HEALTH_PORT), meant for a liveness probe.

GET /healthz answers 200 while the loop makes progress: a pass completed, or the lock is held by another
instance and this one is waiting (a healthy standby). It answers 503 once nothing has made progress for
HEALTH_MAX_AGE_SECONDS: the database has been unreachable that long, every pass fails, or the process hangs.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Health:
    def __init__(self, max_age_seconds: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.max_age = max_age_seconds
        self.clock = clock
        self._last = clock()  # starting counts as progress: connecting gets max_age to succeed
        self._state = "starting"
        self._lock = threading.Lock()

    def progress(self, state: str) -> None:
        with self._lock:
            self._last = self.clock()
            self._state = state

    def status(self) -> tuple[bool, dict[str, object]]:
        with self._lock:
            age = self.clock() - self._last
            state = self._state
        ok = age < self.max_age
        return ok, {"status": "ok" if ok else "unhealthy", "state": state, "seconds_since_progress": round(age, 1)}


def serve(health: Health, port: int, host: str = "0.0.0.0") -> ThreadingHTTPServer:  # noqa: S104 - probes come from outside the container
    """Start the endpoint in a daemon thread and return the server (server_address has the bound port)."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.split("?")[0] != "/healthz":
                self.send_error(404)
                return
            ok, body = health.status()
            data = json.dumps(body).encode()
            self.send_response(200 if ok else 503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:  # silence: probes would flood stdout
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="health", daemon=True).start()
    return server
