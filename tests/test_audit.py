import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from mcp_guardrails.audit import AuditError, AuditLog, AuditRecord, redact


def record(**arguments: Any) -> AuditRecord:  # noqa: ANN401
    return AuditRecord("id1", "end", "triage", "t.get", "allowed", "ok", 12, None, arguments)


def test_one_json_object_per_line(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    log.write(record(text="two\nlines"))
    log.write(record())
    first, second = (json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines())
    written_at = datetime.fromisoformat(first.pop("time"))
    assert written_at.tzinfo == UTC
    assert abs((datetime.now(UTC) - written_at).total_seconds()) < 5
    assert first == {
        "call_id": "id1",
        "event": "end",
        "agent": "triage",
        "tool": "t.get",
        "decision": "allowed",
        "outcome": "ok",
        "duration_ms": 12,
        "detail": None,
        "arguments": {"text": "two\nlines"},
    }
    assert second["arguments"] == {}


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "db_password",
        "token",
        "accessToken",
        "client_secret",
        "api_key",
        "apiKey",
        "X-API-Key",
        "Authorization",
        "Set-Cookie",
    ],
)
def test_secret_keys_are_redacted(key: str) -> None:
    assert redact({key: "s3cret"}) == {key: "[redacted]"}


def test_redaction_is_nested() -> None:
    arguments = {"a": [{"token": "x", "id": 1}], "b": {"c": {"cookie": {"deep": "x"}}}, "title": "keep"}
    assert redact(arguments) == {
        "a": [{"token": "[redacted]", "id": 1}],
        "b": {"c": {"cookie": "[redacted]"}},
        "title": "keep",
    }
    assert arguments["a"] == [{"token": "x", "id": 1}], "the call itself must keep its real arguments"


def test_the_file_holds_no_secret_values(tmp_path: Path) -> None:
    AuditLog(tmp_path / "audit.jsonl").write(record(user="kim", login={"password": "hunter2"}))
    text = (tmp_path / "audit.jsonl").read_text()
    assert "hunter2" not in text
    assert json.loads(text)["arguments"] == {"user": "kim", "login": {"password": "[redacted]"}}


def test_nan_does_not_break_the_line(tmp_path: Path) -> None:
    AuditLog(tmp_path / "audit.jsonl").write(record(x=float("nan"), y=[float("inf")]))
    line = json.loads((tmp_path / "audit.jsonl").read_text())
    assert line["arguments"] == {"x": "nan", "y": ["inf"]}


def test_file_is_private(tmp_path: Path) -> None:
    path = tmp_path / "new" / "audit.jsonl"
    old_umask = os.umask(0)
    try:
        AuditLog(path)
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_an_existing_file_is_made_private(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    path.touch(mode=0o644)
    AuditLog(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_unusable_path_fails_at_startup(tmp_path: Path) -> None:
    with pytest.raises(AuditError):
        AuditLog(tmp_path)


def test_partial_write_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = AuditLog(tmp_path / "audit.jsonl")
    monkeypatch.setattr(os, "write", lambda fd, data: len(data) - 1)
    with pytest.raises(AuditError, match="only part"):
        log.write(record())
