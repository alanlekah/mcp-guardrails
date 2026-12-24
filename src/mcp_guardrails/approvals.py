"""Approval requests, kept in a SQLite file so that a person can decide them from another process."""

import json
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .audit import open_private

Status = Literal["pending", "approved", "denied"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY,
    agent TEXT NOT NULL,
    tool TEXT NOT NULL,
    arguments TEXT NOT NULL,
    expires_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
) STRICT
"""


class ApprovalError(Exception):
    """A request does not exist or can no longer be decided."""


@dataclass(frozen=True)
class ApprovalRequest:
    id: str
    agent: str
    tool: str
    arguments: str
    expires_at: float


def canonical(arguments: dict[str, Any]) -> str:
    """Return the one text form of some arguments, which is what gets stored, shown and compared.

    It is plain ASCII, so control characters cannot change what the approver sees in a terminal.
    Raises `ValueError` for NaN and Infinity, which have no JSON form.
    """
    return json.dumps(arguments, sort_keys=True, ensure_ascii=True, allow_nan=False)


class ApprovalStore:
    """Holds open requests only: a request is deleted when its call uses it or stops waiting."""

    def __init__(self, path: Path) -> None:
        # SQLite would create the file with the default permissions, so it only ever opens an existing one.
        os.close(open_private(path, os.O_RDWR))
        self._uri = f"{path.resolve().as_uri()}?mode=rw"
        with self._connect() as db:
            db.execute(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # Autocommit: every statement below is its own transaction, and each change is a single statement.
        with closing(sqlite3.connect(self._uri, uri=True, isolation_level=None, timeout=5)) as db:
            yield db

    def request(
        self, request_id: str, agent: str, tool: str, arguments: dict[str, Any], ttl_s: float
    ) -> None:
        now = time.time()
        with self._connect() as db:
            # Left behind by proxies that were killed while they waited.
            db.execute("DELETE FROM requests WHERE expires_at <= ?", (now,))
            db.execute(
                "INSERT INTO requests (id, agent, tool, arguments, expires_at) VALUES (?, ?, ?, ?, ?)",
                (request_id, agent, tool, canonical(arguments), now + ttl_s),
            )

    def pending(self) -> list[ApprovalRequest]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT id, agent, tool, arguments, expires_at FROM requests "
                "WHERE status = 'pending' AND expires_at > ? ORDER BY expires_at",
                (time.time(),),
            ).fetchall()
        return [ApprovalRequest(*row) for row in rows]

    def approve(self, request_id: str) -> ApprovalRequest:
        return self._decide(request_id, "approved")

    def deny(self, request_id: str) -> ApprovalRequest:
        return self._decide(request_id, "denied")

    def _decide(self, request_id: str, status: Status) -> ApprovalRequest:
        with self._connect() as db:
            rows = db.execute(
                "UPDATE requests SET status = ? WHERE id = ? AND status = 'pending' AND expires_at > ? "
                "RETURNING id, agent, tool, arguments, expires_at",
                (status, request_id, time.time()),
            ).fetchall()
        if not rows:
            raise ApprovalError(f"no pending request {request_id!r}: unknown, expired or already decided")
        return ApprovalRequest(*rows[0])

    def status(self, request_id: str) -> Status:
        with self._connect() as db:
            row = db.execute("SELECT status FROM requests WHERE id = ?", (request_id,)).fetchone()
        if row is None:
            raise ApprovalError(f"request {request_id!r} is gone")
        return row[0]

    def claim(self, request_id: str, agent: str, tool: str, arguments: dict[str, Any]) -> bool:
        """Use up an approval. Returns True once, and only for the call that was approved.

        The check and the delete are one statement, so two processes cannot both get True.
        """
        with self._connect() as db:
            cursor = db.execute(
                "DELETE FROM requests WHERE id = ? AND status = 'approved' "
                "AND agent = ? AND tool = ? AND arguments = ? AND expires_at > ?",
                (request_id, agent, tool, canonical(arguments), time.time()),
            )
            return cursor.rowcount == 1

    def withdraw(self, request_id: str) -> None:
        """Remove a request whose call no longer waits, so that it cannot be approved any more."""
        with self._connect() as db:
            db.execute("DELETE FROM requests WHERE id = ?", (request_id,))
