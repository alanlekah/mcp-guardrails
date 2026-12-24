"""The `mcp-guardrails` command."""

import argparse
import logging
import sqlite3
import sys
import time
from pathlib import Path

import anyio

from .approvals import ApprovalError, ApprovalRequest, ApprovalStore
from .audit import AuditError
from .policy import Policy, PolicyError, Rule, load_policy
from .proxy import UpstreamError, connect, serve, stdio_client_for

DEFAULT_STATE = Path(".mcp-guardrails/state.db")
DEFAULT_AUDIT = Path(".mcp-guardrails/audit.jsonl")

_LABELS = {Rule.ALLOW: "allow", Rule.APPROVE: "needs approval", Rule.DENY: "deny"}


def _parser() -> argparse.ArgumentParser:
    policy = argparse.ArgumentParser(add_help=False)
    policy.add_argument("--policy", type=Path, required=True, help="policy file (YAML)")
    state = argparse.ArgumentParser(add_help=False)
    state.add_argument(
        "--state", type=Path, default=DEFAULT_STATE, help="approval state (default: %(default)s)"
    )

    parser = argparse.ArgumentParser(
        prog="mcp-guardrails", description="Decide, per agent, which MCP tools may be seen and called."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    serve_parser = commands.add_parser("serve", parents=[policy, state], help="run the proxy for one agent")
    serve_parser.add_argument("--agent", required=True, help="agent name from the policy")
    serve_parser.add_argument(
        "--audit", type=Path, default=DEFAULT_AUDIT, help="audit log (default: %(default)s)"
    )
    commands.add_parser("check", parents=[policy], help="print what each agent may do")
    approvals = commands.add_parser("approvals", help="decide waiting calls")
    actions = approvals.add_subparsers(dest="action", required=True)
    actions.add_parser("list", parents=[state], help="show waiting calls")
    for action in ("approve", "deny"):
        actions.add_parser(action, parents=[state], help=f"{action} one waiting call").add_argument("id")
    return parser


async def _check(policy: Policy) -> None:
    clients = {name: stdio_client_for(name, config) for name, config in policy.servers.items()}
    async with connect(clients) as tools:
        names = [tool.name for tool in tools]
    for agent, rules in policy.agents.items():
        print(agent)
        for name in names:
            print(f"  {_LABELS[rules.decide(name)]:<15} {name}")
        for rule, pattern in rules.unmatched(names):
            print(f"  warning: {rule} pattern {pattern!r} matches no tool")


def _describe(request: ApprovalRequest) -> str:
    return f"{request.agent} calls {request.tool} with {request.arguments}"


def _approvals(action: str, state: Path, request_id: str | None) -> None:
    if not state.exists():
        # An empty list here would look like "nothing is waiting" when the path is simply wrong.
        raise ApprovalError(f"no state file at {state}")
    store = ApprovalStore(state)
    if request_id is None:
        requests = store.pending()
        for request in requests:
            print(f"{request.id}  expires in {request.expires_at - time.time():.0f}s  {_describe(request)}")
        if not requests:
            print("nothing is waiting for approval")
    elif action == "approve":
        print(f"approved once: {_describe(store.approve(request_id))}")
    else:
        print(f"denied: {_describe(store.deny(request_id))}")


def main() -> int:
    args = _parser().parse_args()
    # stdout belongs to the MCP protocol while serving.
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(name)s: %(message)s")
    try:
        if args.command == "serve":
            anyio.run(serve, load_policy(args.policy), args.agent, args.state, args.audit)
        elif args.command == "check":
            anyio.run(_check, load_policy(args.policy))
        else:
            _approvals(args.action, args.state, getattr(args, "id", None))
    except (PolicyError, UpstreamError, ApprovalError, AuditError, sqlite3.Error, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
