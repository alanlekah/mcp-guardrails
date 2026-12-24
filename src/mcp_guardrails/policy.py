"""The policy file: which upstream servers exist and what each agent may do with their tools."""

import re
from collections.abc import Collection
from enum import StrEnum
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Annotated, Any, Self

import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator


class PolicyError(Exception):
    """The policy file cannot be used."""


class Rule(StrEnum):
    ALLOW = "allow"
    APPROVE = "approve"
    DENY = "deny"


def _check_server_name(name: str) -> str:
    # "." separates server and tool in the policy and "__" does so in exposed names. A trailing "_" is
    # refused too: "a_" + "__" + "b" and "a" + "__" + "_b" would be the same exposed name.
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name) or "__" in name or name.endswith("_"):
        raise ValueError("use only letters, digits, '-' and '_', without '__' or a final '_'")
    return name


ServerName = Annotated[str, AfterValidator(_check_server_name)]


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ServerConfig(_Section):
    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    env_from: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _one_source_per_variable(self) -> Self:
        if both := self.env.keys() & set(self.env_from):
            raise ValueError(f"set in both env and env_from: {', '.join(sorted(both))}")
        return self


class AgentRules(_Section):
    allow: tuple[str, ...] = ()
    approve: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()

    def decide(self, tool: str) -> Rule:
        """Return the rule for a `server.tool` name: deny, then approve, then allow, else deny."""
        precedence = ((Rule.DENY, self.deny), (Rule.APPROVE, self.approve), (Rule.ALLOW, self.allow))
        for rule, patterns in precedence:
            if any(fnmatchcase(tool, pattern) for pattern in patterns):
                return rule
        return Rule.DENY

    def unmatched(self, tools: Collection[str]) -> list[tuple[Rule, str]]:
        """Return the patterns that match none of the given tools."""
        rules = ((Rule.ALLOW, self.allow), (Rule.APPROVE, self.approve), (Rule.DENY, self.deny))
        return [
            (rule, pattern)
            for rule, patterns in rules
            for pattern in patterns
            if not any(fnmatchcase(tool, pattern) for tool in tools)
        ]


class Limits(_Section):
    approval_timeout_s: float = Field(default=300, gt=0, allow_inf_nan=False)
    max_result_chars: int = Field(default=20_000, gt=0)


class Policy(_Section):
    servers: dict[ServerName, ServerConfig]
    agents: dict[str, AgentRules]
    limits: Limits = Limits()

    def rules_for(self, agent: str) -> AgentRules:
        if agent not in self.agents:
            raise PolicyError(f"unknown agent {agent!r}, the policy has: {', '.join(sorted(self.agents))}")
        return self.agents[agent]


class _StrictLoader(yaml.SafeLoader):
    """A SafeLoader that refuses duplicate keys.

    PyYAML keeps the last duplicate and drops the others, so a second `deny:` would silently undo the first.
    """

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[str] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if not isinstance(key, str) or key in seen:
                problem = f"{'duplicate key' if isinstance(key, str) else 'key is not a string'}: {key!r}"
                raise yaml.constructor.ConstructorError(None, None, problem, key_node.start_mark)
            seen.add(key)
        return super().construct_mapping(node, deep)


def load_policy(path: Path) -> Policy:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_StrictLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise PolicyError(f"cannot read policy {path}: {exc}") from exc
    try:
        return Policy.model_validate(data)
    except ValidationError as exc:
        # The input is left out of the message because `env` values may be secrets.
        problems = [
            f"  {'.'.join(map(str, error['loc'])) or 'policy'}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False)
        ]
        raise PolicyError("\n".join([f"invalid policy {path}:", *problems])) from exc
