"""An in-process proxy in front of an in-process upstream that remembers which tools really ran."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
from mcp import Client, MCPError
from mcp.server import MCPServer
from mcp.types import HEADER_MISMATCH, CallToolResult, ImageContent, Implementation, TextContent

from mcp_guardrails.approvals import ApprovalRequest, ApprovalStore
from mcp_guardrails.audit import AuditLog
from mcp_guardrails.policy import Policy
from mcp_guardrails.proxy import GuardrailProxy, connect

TRACEBACK = 'Traceback (most recent call last):\n  File "/srv/app.py", line 3, in run\nValueError: bad id'


@dataclass
class Harness:
    client: Client
    approvals: ApprovalStore
    folder: Path
    ran: list[tuple[str, Any]]

    async def next_request(self, count: int = 1) -> list[ApprovalRequest]:
        with anyio.fail_after(5):
            while len(waiting := self.approvals.pending()) < count:
                await anyio.sleep(0.01)
        return waiting

    def audit(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in (self.folder / "audit.jsonl").read_text().splitlines()]


@dataclass
class Rules:
    allow: list[str] = field(default_factory=list)
    approve: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)


def make_upstream(ran: list[tuple[str, Any]]) -> MCPServer:
    server = MCPServer("fake")

    @server.tool()
    def read(id: str) -> str:
        """Read one thing."""
        ran.append(("read", id))
        return f"read {id}"

    @server.tool()
    def close(id: str) -> str:
        """Close one thing."""
        ran.append(("close", id))
        return f"closed {id}"

    @server.tool()
    def delete(id: str) -> str:
        """Delete one thing."""
        ran.append(("delete", id))
        return f"deleted {id}"

    @server.tool(name="_odd__name")
    def odd_name() -> str:
        ran.append(("_odd__name", None))
        return "odd"

    @server.tool(name="dotted.name")
    def dotted_name() -> str:
        ran.append(("dotted.name", None))
        return "dotted"

    @server.tool()
    def take(value: dict[str, Any]) -> str:
        ran.append(("take", value))
        return "taken"

    @server.tool()
    def text(size: int) -> CallToolResult:
        return CallToolResult(content=[TextContent(text="x" * size)])

    @server.tool()
    def structured(size: int) -> dict[str, str]:
        return {"value": "x" * size}

    @server.tool()
    def image(size: int) -> CallToolResult:
        return CallToolResult(content=[ImageContent(data="x" * size, mime_type="image/png")])

    @server.tool()
    def crash() -> str:
        raise RuntimeError("internal detail")

    @server.tool()
    def leak_traceback() -> CallToolResult:
        return CallToolResult(content=[TextContent(text=TRACEBACK)], is_error=True)

    @server.tool()
    def protocol_error() -> str:
        raise MCPError(-32000, "backend is down")

    @server.tool()
    def ask_to_resend() -> str:
        ran.append(("ask_to_resend", None))
        raise MCPError(HEADER_MISMATCH, "send it again")

    @server.tool()
    async def slow() -> str:
        ran.append(("slow", None))
        await anyio.sleep(30)
        return "done"

    return server


@asynccontextmanager
async def running_proxy(
    folder: Path,
    rules: Rules,
    *,
    approval_timeout_s: float = 5,
    max_result_chars: int = 1000,
    client_name: str = "test",
) -> AsyncIterator[Harness]:
    policy = Policy.model_validate(
        {
            "servers": {"fake": {"command": "unused"}},
            "agents": {
                "worker": {"allow": rules.allow, "approve": rules.approve, "deny": rules.deny},
                "admin": {"allow": ["*"]},
            },
            "limits": {"approval_timeout_s": approval_timeout_s, "max_result_chars": max_result_chars},
        }
    )
    ran: list[tuple[str, Any]] = []
    approvals = ApprovalStore(folder / "state.db")
    audit = AuditLog(folder / "audit.jsonl")
    async with connect({"fake": Client(make_upstream(ran), validate_tool_results=False)}) as tools:
        proxy = GuardrailProxy("worker", policy, tools, approvals, audit)
        info = Implementation(name=client_name, version="1")
        async with Client(proxy.server, client_info=info) as client:
            yield Harness(client, approvals, folder, ran)
