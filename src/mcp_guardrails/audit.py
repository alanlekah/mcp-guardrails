"""The audit log: one JSON object per line, written before and after every tool run."""

import json
import math
import os
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

Decision = Literal["allowed", "denied", "approved", "rejected", "expired"]
Outcome = Literal["ok", "error", "not_run"]

_SECRET_WORDS = ("password", "token", "secret", "apikey", "authorization", "cookie")


class AuditError(Exception):
    """A record could not be written."""


@dataclass(frozen=True)
class AuditRecord:
    """One line of the log.

    A tool run writes a "start" record, which has no outcome yet, and then an "end" record with the same
    call ID. A refused call writes only an "end" record. A "start" without an "end" means that the proxy
    stopped while the tool was running.
    """

    call_id: str
    event: Literal["start", "end"]
    agent: str
    tool: str
    decision: Decision
    outcome: Outcome | None
    duration_ms: int | None
    detail: str | None
    arguments: dict[str, Any]


def open_private(path: Path, flags: int) -> int:
    """Open a file that only its owner may use, and create it and its folder if they are missing."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, flags | os.O_CREAT, 0o600)
    try:
        # The mode above only applies to a new file.
        os.fchmod(fd, 0o600)
    except OSError:
        os.close(fd)
        raise
    return fd


def redact(value: object) -> object:
    """Return a copy with the values of secret-looking keys replaced, at any depth."""
    if isinstance(value, dict):
        return {key: "[redacted]" if _looks_secret(key) else redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        # JSON has no NaN or Infinity. Without this, one such argument would make the line invalid.
        return str(value)
    return value


def _looks_secret(key: str) -> bool:
    letters = re.sub(r"[^a-z0-9]", "", key.lower())
    return any(word in letters for word in _SECRET_WORDS)


class AuditLog:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._append(b"")  # An unusable path should stop the proxy at startup, not at the first call.

    def write(self, record: AuditRecord) -> None:
        fields = asdict(record) | {"arguments": redact(record.arguments)}
        now = datetime.now(UTC).isoformat(timespec="milliseconds")
        self._append(json.dumps({"time": now, **fields}, allow_nan=False).encode() + b"\n")

    def _append(self, line: bytes) -> None:
        # The file is opened for every record so that a log that was moved or deleted is noticed. One write
        # in append mode keeps lines whole when several proxies share the file.
        try:
            fd = open_private(self._path, os.O_WRONLY | os.O_APPEND)
            try:
                written = os.write(fd, line)
            finally:
                os.close(fd)
        except OSError as exc:
            raise AuditError(f"cannot write audit log {self._path}: {exc}") from exc
        if written != len(line):
            raise AuditError(f"cannot write audit log {self._path}: only part of the record was written")
