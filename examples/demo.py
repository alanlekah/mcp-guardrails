"""Drives the proxy as a real MCP client. No LLM and no network: the script plays the agents and the human."""

import os
import sys
import tempfile
from pathlib import Path

import anyio
from mcp import Client, StdioServerParameters
from mcp.types import CallToolResult, TextContent

from mcp_guardrails.approvals import ApprovalRequest, ApprovalStore

ROOT = Path(__file__).resolve().parent.parent


def connect_as(agent: str, folder: Path) -> Client:
    """Start `mcp-guardrails serve` for one agent, the way an MCP client would."""
    command = ["-m", "mcp_guardrails.cli", "serve", "--policy", "examples/policy.yaml", "--agent", agent]
    files = ["--state", str(folder / "state.db"), "--audit", str(folder / "audit.jsonl")]
    # The policy starts the ticket server with `python`, which has to be the one that runs this script.
    path = os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")])
    return Client(
        StdioServerParameters(command=sys.executable, args=[*command, *files], env={"PATH": path}, cwd=ROOT)
    )


def show(call: str, result: CallToolResult) -> None:
    text = " ".join(block.text for block in result.content if isinstance(block, TextContent))
    print(f"  {call}\n    {'error' if result.is_error else 'ok'}: {text}")


async def next_request(store: ApprovalStore) -> ApprovalRequest:
    while not (waiting := store.pending()):
        await anyio.sleep(0.05)
    return waiting[0]


async def main() -> None:
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)

        print("What each agent sees")
        for agent in ("manager", "triage", "fixer"):
            async with connect_as(agent, folder) as client:
                tools = (await client.list_tools()).tools
            print(f"  {agent}")
            for tool in tools:
                approval = " (needs approval)" if "Needs approval" in (tool.description or "") else ""
                print(f"    {tool.name}{approval}")

        print("\ntriage guesses the names of a forbidden tool and of one that does not exist")
        async with connect_as("triage", folder) as client:
            for tool_name in ("tickets__delete_ticket", "tickets__no_such_tool"):
                show(tool_name, await client.call_tool(tool_name, {"ticket_id": "T-1"}))

        print("\nfixer closes T-2, and the human approves")
        store = ApprovalStore(folder / "state.db")
        async with connect_as("fixer", folder) as client, anyio.create_task_group() as tasks:

            async def close_ticket() -> None:
                for tool_name in ("tickets__close_ticket", "tickets__get_ticket"):
                    show(tool_name, await client.call_tool(tool_name, {"ticket_id": "T-2"}))

            tasks.start_soon(close_ticket)
            request = await next_request(store)
            print(f"  waiting: {request.agent} calls {request.tool} with {request.arguments}")
            store.approve(request.id)
            print("  human: approved")

        print("\nAudit log")
        print((folder / "audit.jsonl").read_text(), end="")


if __name__ == "__main__":
    anyio.run(main)
