from pathlib import Path

import pytest

from mcp_guardrails.policy import AgentRules, PolicyError, Rule, load_policy

VALID = """
servers:
  tickets: {command: python, args: [server.py]}
agents:
  triage: {allow: ["tickets.list_*"]}
"""


def load(tmp_path: Path, text: str) -> None:
    path = tmp_path / "policy.yaml"
    path.write_text(text)
    load_policy(path)


def test_default_is_deny() -> None:
    assert AgentRules().decide("tickets.get_ticket") is Rule.DENY
    assert AgentRules(allow=("tickets.list_*",)).decide("tickets.get_ticket") is Rule.DENY


def test_deny_beats_approve_beats_allow() -> None:
    rules = AgentRules(allow=("t.*",), approve=("t.close*", "t.delete*"), deny=("t.delete*",))
    assert rules.decide("t.get") is Rule.ALLOW
    assert rules.decide("t.close") is Rule.APPROVE
    assert rules.decide("t.delete") is Rule.DENY


@pytest.mark.parametrize(
    ("pattern", "tool", "matches"),
    [
        ("tickets.list_*", "tickets.list_all", True),
        ("tickets.list_*", "tickets.get_list_all", False),
        ("tickets.get_?", "tickets.get_a", True),
        ("tickets.get_?", "tickets.get_ab", False),
        ("tickets.[ab]*", "tickets.beta", True),
        ("tickets.get", "tickets.GET", False),
        ("tickets.get", "other.get", False),
        ("tickets.get", "tickets.get_more", False),
        ("get", "tickets.get", False),
        ("*", "tickets.get", True),
    ],
)
def test_patterns(pattern: str, tool: str, matches: bool) -> None:
    assert (AgentRules(allow=(pattern,)).decide(tool) is Rule.ALLOW) is matches


def test_unmatched_patterns() -> None:
    rules = AgentRules(allow=("t.get", "t.gett"), deny=("x.*",))
    assert rules.unmatched(["t.get", "t.close"]) == [(Rule.ALLOW, "t.gett"), (Rule.DENY, "x.*")]


def test_defaults(tmp_path: Path) -> None:
    path = tmp_path / "policy.yaml"
    path.write_text(VALID)
    policy = load_policy(path)
    assert policy.limits.approval_timeout_s == 300
    assert policy.limits.max_result_chars == 20_000


def test_unknown_agent_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "policy.yaml"
    path.write_text(VALID)
    with pytest.raises(PolicyError, match="unknown agent 'Triage'"):
        load_policy(path).rules_for("Triage")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (VALID + "extra: 1\n", "extra: Extra inputs"),
        (VALID.replace("command: python", "command: python, comand: x"), "servers.tickets.comand"),
        (VALID.replace("allow:", "alow:"), "agents.triage.alow"),
        (VALID + "limits: {timeout: 1}\n", "limits.timeout"),
        (VALID + "limits: {approval_timeout_s: 0}\n", "limits.approval_timeout_s"),
        (VALID + "limits: {approval_timeout_s: .inf}\n", "limits.approval_timeout_s"),
        (VALID.replace("tickets:", "tic__kets:"), "servers.tic__kets"),
        (VALID.replace("tickets:", "tic.kets:"), "servers.tic.kets"),
        (VALID.replace("tickets:", "tickets_:"), "servers.tickets_"),
        (VALID.replace("args:", "env: {A: x}, env_from: [A], args:"), "set in both env and env_from: A"),
        ("", "policy: Input should be"),
        ("servers: [", "cannot read policy"),
    ],
)
def test_bad_policies_are_errors(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(PolicyError) as error:
        load(tmp_path, text)
    assert message in str(error.value)


def test_duplicate_keys_are_errors(tmp_path: Path) -> None:
    # PyYAML alone would keep only the second list and so drop the first deny rule.
    with pytest.raises(PolicyError, match="duplicate key: 'deny'"):
        load(tmp_path, VALID.replace("{allow:", '{deny: ["tickets.delete"], deny: ["x"], allow:'))


def test_errors_do_not_show_env_values(tmp_path: Path) -> None:
    with pytest.raises(PolicyError) as error:
        load(tmp_path, VALID.replace("args:", "env: {KEY: [hunter2]}, args:"))
    assert "servers.tickets.env.KEY" in str(error.value)
    assert "hunter2" not in str(error.value)
