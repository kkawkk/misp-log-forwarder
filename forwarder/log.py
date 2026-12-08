"""Structured logging to stdout (one JSON object per line, or plain text)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from typing import Any, TextIO

REDACTED = "[REDACTED]"
MIN_SECRET = 8


class Logger:
    def __init__(self, fmt: str = "json", stream: TextIO | None = None) -> None:
        self.fmt = fmt
        self.stream = stream
        self._secrets: list[str] = []

    def add_secret(self, secret: str) -> None:
        """Mask this value anywhere it would appear in output (defence in depth).

        Very short values are skipped: masking them would garble unrelated text.
        Used for the database password."""
        if len(secret) >= MIN_SECRET:
            self._secrets.append(secret)

    def _redact(self, text: str) -> str:
        for s in self._secrets:
            text = text.replace(s, REDACTED)
        return text

    def log(self, level: str, event: str, **fields: Any) -> None:
        ts = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        if self.fmt == "json":
            line = json.dumps({"timestamp": ts, "level": level, "event": event, **fields}, default=str)
        else:
            extra = " ".join(f"{k}={json.dumps(v, default=str)}" for k, v in fields.items())
            line = f"{ts} {level:<7} {event}" + (f" {extra}" if extra else "")
        stream = self.stream or sys.stdout
        stream.write(self._redact(line) + "\n")
        stream.flush()

    def record(self, row: dict[str, Any]) -> None:
        """Write one forwarded MISP log row: always a bare JSON object, whatever LOG_FORMAT says."""
        stream = self.stream or sys.stdout
        stream.write(self._redact(json.dumps(row, default=str, ensure_ascii=False)) + "\n")
        stream.flush()

    def info(self, event: str, **fields: Any) -> None:
        self.log("INFO", event, **fields)

    def warning(self, event: str, **fields: Any) -> None:
        self.log("WARNING", event, **fields)

    def error(self, event: str, **fields: Any) -> None:
        self.log("ERROR", event, **fields)
