import json
import sys
from pathlib import Path

import pytest

from mcp_guardrails.approvals import ApprovalStore
from mcp_guardrails.cli import main

SERVER = Path(__file__).parent.parent / "examples" / "ticket_server.py"


def run(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["mcp-guardrails", *args])
    return main()


def write_policy(folder: Path, agents: dict[str, dict[str, list[str]]], command: str = sys.executable) -> str:
    # JSON is also YAML.
    servers = {"tickets": {"command": command, "args": [str(SERVER)]}}
    path = folder / "policy.yaml"
    path.write_text(json.dumps({"servers": servers, "agents": agents}))
    return str(path)


def test_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    agents = {
        "fixer": {"allow": ["tickets.*_ticket"], "approve": ["tickets.close_*"], "deny": ["ticket.delete_*"]},
        "idle": {},
    }
    assert run(monkeypatch, "check", "--policy", write_policy(tmp_path, agents)) == 0
    assert capsys.readouterr().out == (
        "fixer\n"
        "  deny            tickets.list_tickets\n"
        "  allow           tickets.get_ticket\n"
        "  deny            tickets.add_comment\n"
        "  needs approval  tickets.close_ticket\n"
        "  allow           tickets.delete_ticket\n"
        "  warning: deny pattern 'ticket.delete_*' matches no tool\n"
        "idle\n"
        "  deny            tickets.list_tickets\n"
        "  deny            tickets.get_ticket\n"
        "  deny            tickets.add_comment\n"
        "  deny            tickets.close_ticket\n"
        "  deny            tickets.delete_ticket\n"
    )


def test_an_unknown_agent_stops_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    policy = write_policy(tmp_path, {"fixer": {}}, command="never-started")
    assert run(monkeypatch, "serve", "--policy", policy, "--agent", "admin") == 1
    assert "error: unknown agent 'admin', the policy has: fixer" in capsys.readouterr().err


def test_an_upstream_that_cannot_start_stops_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    policy = write_policy(tmp_path, {"fixer": {}}, command="no-such-command")
    assert run(monkeypatch, "serve", "--policy", policy, "--agent", "fixer") == 1
    assert "error: server 'tickets': command not found: no-such-command" in capsys.readouterr().err


def test_approve_and_deny(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state.db"
    store = ApprovalStore(state)
    store.request("r1", "fixer", "tickets.close_ticket", {"ticket_id": "T-1"}, 60)
    store.request("r2", "fixer", "tickets.close_ticket", {"ticket_id": "T-2"}, 60)

    assert run(monkeypatch, "approvals", "list", "--state", str(state)) == 0
    assert 'fixer calls tickets.close_ticket with {"ticket_id": "T-1"}' in capsys.readouterr().out
    assert run(monkeypatch, "approvals", "approve", "r1", "--state", str(state)) == 0
    assert run(monkeypatch, "approvals", "deny", "r2", "--state", str(state)) == 0
    assert (store.status("r1"), store.status("r2")) == ("approved", "denied")
    capsys.readouterr()

    assert run(monkeypatch, "approvals", "approve", "r2", "--state", str(state)) == 1
    assert "error: no pending request 'r2'" in capsys.readouterr().err


def test_a_wrong_state_path_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "typo.db"
    assert run(monkeypatch, "approvals", "list", "--state", str(state)) == 1
    assert "no state file at" in capsys.readouterr().err
    assert not state.exists()
