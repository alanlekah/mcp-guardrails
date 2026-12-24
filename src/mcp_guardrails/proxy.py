"""The proxy: an MCP server for one agent that forwards permitted tool calls to upstream MCP servers."""

import json
import logging
import math
import os
import re
import secrets
import shutil
import signal
import sqlite3
import time
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import Any, Literal

import anyio
from anyio.to_thread import run_sync
from mcp import Client, MCPError, StdioServerParameters, stdio_server
from mcp.client.stdio import get_default_environment
from mcp.server import Server, ServerRequestContext
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
)

from .approvals import ApprovalError, ApprovalStore
from .audit import AuditError, AuditLog, AuditRecord, Decision, Outcome
from .policy import Policy, Rule, ServerConfig

logger = logging.getLogger(__name__)

# Per request while connecting. An upstream that starts but never answers must not hang the proxy.
STARTUP_TIMEOUT_S = 15.0
POLL_INTERVAL_S = 0.1

NOT_AVAILABLE = "This tool is not available."
REJECTED = "Not run: a person denied this call."
EXPIRED = "Not run: nobody approved this call in time."
APPROVALS_BROKEN = "Not run: the approval could not be checked."
AUDIT_BROKEN = "Not run: the audit log could not be written."


class UpstreamError(Exception):
    """An upstream server could not be started."""


@dataclass(frozen=True)
class UpstreamTool:
    """A tool of one upstream server. `name` is the policy name, `server.tool`."""

    name: str
    definition: Tool
    client: Client

    @property
    def exposed_name(self) -> str:
        return self.name.replace(".", "__", 1)

    async def call(self, arguments: dict[str, Any]) -> CallToolResult:
        # `Client.call_tool` can send a call twice (after a header mismatch, or when the tool asks for
        # input), but one approval is for one run. The session method sends exactly one request.
        # No time limit here: the proxy cannot know how long a tool may take, and the agent can cancel.
        return await self.client.session.call_tool(
            self.definition.name, arguments, read_timeout_seconds=math.inf
        )


def stdio_client_for(name: str, config: ServerConfig) -> Client:
    """Prepare a client that starts one upstream server with only the environment the policy gives it."""
    if missing := [variable for variable in config.env_from if variable not in os.environ]:
        raise UpstreamError(f"server {name!r}: env_from names unset variables: {', '.join(missing)}")
    passed_on = ("PATH", "HOME", *config.env_from)
    env = {variable: os.environ[variable] for variable in passed_on if variable in os.environ} | config.env

    command = shutil.which(config.command, path=env.get("PATH"))
    if command is None:
        raise UpstreamError(f"server {name!r}: command not found: {config.command}")
    if "=" in command:
        raise UpstreamError(f"server {name!r}: the command path may not contain '=': {command}")
    # The SDK always adds a few variables of its own choice (LOGNAME, SHELL, TERM and USER) and has no way
    # to turn that off, so `env -u` removes the ones that the policy does not list.
    unwanted = sorted(get_default_environment().keys() - env.keys())
    args = [*(arg for variable in unwanted for arg in ("-u", variable)), command, *config.args]
    return Client(
        StdioServerParameters(command="/usr/bin/env", args=args, env=env),
        read_timeout_seconds=STARTUP_TIMEOUT_S,
        validate_tool_results=False,
    )


async def _list_tools(server: str, client: Client) -> list[UpstreamTool]:
    tools: list[UpstreamTool] = []
    cursor: str | None = None
    while True:
        page = await client.list_tools(cursor=cursor)
        for definition in page.tools:
            tool = UpstreamTool(f"{server}.{definition.name}", definition, client)
            # MCP allows dots in tool names, but the model APIs behind most clients do not.
            if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", tool.exposed_name):
                tools.append(tool)
            else:
                logger.warning("skipping tool %r: clients cannot use this name", tool.name)
        cursor = page.next_cursor
        if cursor is None:
            return tools


@asynccontextmanager
async def connect(clients: Mapping[str, Client]) -> AsyncIterator[list[UpstreamTool]]:
    """Start every upstream server and yield their tools. One that fails stops the whole start."""
    failure: UpstreamError | None = None
    async with AsyncExitStack() as stack:
        tools: list[UpstreamTool] = []
        for server, client in clients.items():
            try:
                await stack.enter_async_context(client)
                tools += await _list_tools(server, client)
            except Exception as exc:
                failure = UpstreamError(f"server {server!r} failed to start: {_root_cause(exc)}")
                break
        else:
            yield tools
    # Raised only here because the open clients would wrap it in exception groups on its way out.
    if failure is not None:
        raise failure


def _root_cause(exc: BaseException) -> BaseException:
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return exc


@dataclass(frozen=True)
class _Call:
    tool: str
    arguments: dict[str, Any]
    id: str = field(default_factory=lambda: secrets.token_hex(8))
    started: float = field(default_factory=time.monotonic)


class GuardrailProxy:
    """Serves one agent. The agent is fixed here and nothing a client sends can change it."""

    def __init__(
        self,
        agent: str,
        policy: Policy,
        tools: Iterable[UpstreamTool],
        approvals: ApprovalStore,
        audit: AuditLog,
    ) -> None:
        self._agent = agent
        self._limits = policy.limits
        self._approvals = approvals
        self._audit = audit
        # Forbidden tools are left out here, so later code cannot tell them from tools that do not exist.
        rules = policy.rules_for(agent)
        self._tools = {
            tool.exposed_name: (tool, rule)
            for tool in tools
            if (rule := rules.decide(tool.name)) is not Rule.DENY
        }
        self.server: Server[Any] = Server(
            "mcp-guardrails",
            version=version("mcp-guardrails"),
            on_list_tools=self._list_tools,
            on_call_tool=self._call_tool,
        )

    async def _list_tools(
        self, ctx: ServerRequestContext[Any], params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        return ListToolsResult(tools=[self._describe(tool, rule) for tool, rule in self._tools.values()])

    def _describe(self, tool: UpstreamTool, rule: Rule) -> Tool:
        description = tool.definition.description or ""
        if rule is Rule.APPROVE:
            wait = f"{self._limits.approval_timeout_s:g} seconds"
            note = f"Needs approval: a person must approve each call. The call waits up to {wait} for that."
            description = f"{description}\n\n{note}".strip()
        # The output schema is left out because a refused or shortened result would not match it.
        return Tool(
            name=tool.exposed_name,
            title=tool.definition.title,
            description=description,
            input_schema=tool.definition.input_schema,
            annotations=tool.definition.annotations,
        )

    async def _call_tool(
        self, ctx: ServerRequestContext[Any], params: CallToolRequestParams
    ) -> CallToolResult:
        # The first "__" always separates server and tool, because server names cannot contain it.
        call = _Call(params.name.replace("__", ".", 1), params.arguments or {})
        if params.name not in self._tools:
            return self._refuse(call, "denied", NOT_AVAILABLE)
        tool, rule = self._tools[params.name]
        if rule is Rule.ALLOW:
            return await self._run(call, tool, "allowed")
        decision, message = await self._wait_for_approval(call)
        if decision != "approved":
            return self._refuse(call, decision, message)
        return await self._run(call, tool, decision)

    async def _wait_for_approval(self, call: _Call) -> tuple[Decision, str]:
        """Ask for approval and wait. Only a successful claim returns "approved"."""
        timeout = self._limits.approval_timeout_s
        store = self._approvals
        try:
            await run_sync(store.request, call.id, self._agent, call.tool, call.arguments, timeout)
            logger.warning("%s wants to call %s, approval ID %s", self._agent, call.tool, call.id)
            with anyio.move_on_after(timeout):
                # Polling, because the decision is made by another process.
                while (status := await run_sync(store.status, call.id)) == "pending":
                    await anyio.sleep(POLL_INTERVAL_S)
                if status == "denied":
                    return "rejected", REJECTED
                if await run_sync(store.claim, call.id, self._agent, call.tool, call.arguments):
                    return "approved", ""
            return "expired", EXPIRED
        except anyio.get_cancelled_exc_class():
            self._refuse(call, "expired", "Not run: the call was cancelled while it waited for approval.")
            raise
        except (sqlite3.Error, OSError, ApprovalError, ValueError) as exc:
            logger.error("approval state failed for call %s: %s", call.id, exc)
            return "denied", APPROVALS_BROKEN
        finally:
            await self._withdraw(call)

    async def _withdraw(self, call: _Call) -> None:
        # Shielded so that a cancelled call still removes its request.
        with anyio.CancelScope(shield=True):
            try:
                await run_sync(self._approvals.withdraw, call.id)
            except (sqlite3.Error, OSError) as exc:
                # Harmless for safety: only this call could claim the request, and it no longer will.
                logger.error("could not remove request %s: %s", call.id, exc)

    async def _run(self, call: _Call, tool: UpstreamTool, decision: Decision) -> CallToolResult:
        try:
            self._record(call, "start", decision)
        except AuditError as exc:
            logger.error("call %s was not run: %s", call.id, exc)
            return _error(AUDIT_BROKEN)
        outcome: Outcome = "error"
        detail: str | None = "cancelled while running, the tool may still have taken effect"
        try:
            result = await tool.call(call.arguments)
            outcome, detail = ("error", "the tool reported an error") if result.is_error else ("ok", None)
        except MCPError as exc:
            detail = "the upstream server returned a protocol error"
            result = _error(f"Upstream error: {exc.message}")
        except Exception as exc:
            logger.error("call %s failed: %s: %s", call.id, type(exc).__name__, exc)
            detail = "the upstream server returned an unusable response"
            result = _error("Upstream error: the server returned an unusable response.")
        finally:
            try:
                self._record(call, "end", decision, outcome, detail)
            except AuditError as exc:
                # The tool has run, so its result is still returned: hiding it could make the agent try
                # again. The "start" record exists, and later calls fail at their own "start" record.
                logger.error("call %s ran, but its end was not recorded: %s", call.id, exc)
        return shorten(result, self._limits.max_result_chars)

    def _refuse(self, call: _Call, decision: Decision, message: str) -> CallToolResult:
        try:
            self._record(call, "end", decision, "not_run", message)
        except AuditError as exc:
            logger.error("refused call %s was not recorded: %s", call.id, exc)
        return _error(message)

    def _record(
        self,
        call: _Call,
        event: Literal["start", "end"],
        decision: Decision,
        outcome: Outcome | None = None,
        detail: str | None = None,
    ) -> None:
        self._audit.write(
            AuditRecord(
                call_id=call.id,
                event=event,
                agent=self._agent,
                tool=call.tool,
                decision=decision,
                outcome=outcome,
                duration_ms=None if event == "start" else round((time.monotonic() - call.started) * 1000),
                detail=detail,
                arguments=call.arguments,
            )
        )


def _error(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(text=message)], is_error=True)


def _without_traceback(text: str) -> str:
    """Cut a Python traceback down to its last line, the error itself."""
    before, marker, trace = text.partition("Traceback (most recent call last):")
    return before + trace.strip().splitlines()[-1] if marker and trace.strip() else text


def shorten(result: CallToolResult, limit: int) -> CallToolResult:
    """Copy a result, keep at most `limit` characters of it, and add a note if anything was cut."""
    content = []
    left = limit
    cut = False
    for block in result.content:
        if isinstance(block, TextContent):
            if result.is_error:
                block = TextContent(text=_without_traceback(block.text))
            size = len(block.text)
        else:
            size = len(block.model_dump_json())
        if size > left:
            cut = True
            # Part of a text is still useful. Part of an image or another block is not.
            if isinstance(block, TextContent):
                content.append(TextContent(text=block.text[:left]))
            break
        content.append(block)
        left -= size
    # Structured content usually repeats the text, so it gets the same limit instead of sharing it.
    structured = result.structured_content
    if structured is not None and (cut or len(json.dumps(structured)) > limit):
        structured, cut = None, True
    if cut:
        content.append(TextContent(text=f"[mcp-guardrails: result cut, the limit is {limit} characters]"))
    if structured is None:
        return CallToolResult(content=content, is_error=result.is_error)
    return CallToolResult(content=content, structured_content=structured, is_error=result.is_error)


async def serve(policy: Policy, agent: str, state: Path, audit: Path) -> None:
    """Run the proxy for one agent on stdin and stdout until the client disconnects."""
    policy.rules_for(agent)  # An unknown agent should fail before any upstream server is started.
    approvals = ApprovalStore(state)
    audit_log = AuditLog(audit)
    clients = {name: stdio_client_for(name, config) for name, config in policy.servers.items()}
    async with connect(clients) as tools:
        proxy = GuardrailProxy(agent, policy, tools, approvals, audit_log)
        # A blocked read from stdin cannot be interrupted, so the usual KeyboardInterrupt would hang here.
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        try:
            async with stdio_server() as (read, write):
                await proxy.server.run(read, write, proxy.server.create_initialization_options())
        except* BrokenPipeError:
            logger.warning("the client went away before it got all answers")
