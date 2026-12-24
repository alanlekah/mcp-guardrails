from pathlib import Path

import anyio
import pytest
from harness import Rules, running_proxy
from mcp.types import CallToolResult, TextContent

from mcp_guardrails import proxy
from mcp_guardrails.approvals import ApprovalError

pytestmark = pytest.mark.anyio

CLOSE = Rules(allow=["fake.read"], approve=["fake.close"])


def text(result: CallToolResult) -> str:
    return "\n".join(block.text for block in result.content if isinstance(block, TextContent))


async def test_only_permitted_tools_are_listed(tmp_path: Path) -> None:
    async with running_proxy(tmp_path, CLOSE) as harness:
        tools = {tool.name: tool.description or "" for tool in (await harness.client.list_tools()).tools}
    assert tools.keys() == {"fake__read", "fake__close"}
    assert tools["fake__read"] == "Read one thing."
    assert tools["fake__close"].startswith("Close one thing.\n\nNeeds approval: a person must approve")


async def test_an_agent_without_rules_sees_nothing(tmp_path: Path) -> None:
    async with running_proxy(tmp_path, Rules()) as harness:
        assert (await harness.client.list_tools()).tools == []
        assert (await harness.client.call_tool("fake__read", {"id": "1"})).is_error
        assert harness.ran == []


async def test_names_map_back_to_the_right_tool(tmp_path: Path) -> None:
    async with running_proxy(tmp_path, Rules(allow=["fake._odd*", "fake.dotted*"])) as harness:
        # Clients could not use "fake__dotted.name", so that tool is left out.
        assert [tool.name for tool in (await harness.client.list_tools()).tools] == ["fake___odd__name"]
        assert text(await harness.client.call_tool("fake___odd__name", {})) == "odd"
        assert (await harness.client.call_tool("fake__dotted.name", {})).is_error
        assert harness.ran == [("_odd__name", None)]
        assert harness.audit()[0]["tool"] == "fake._odd__name"


async def test_allowed_call(tmp_path: Path) -> None:
    async with running_proxy(tmp_path, CLOSE) as harness:
        result = await harness.client.call_tool("fake__read", {"id": "1"})
        assert (result.is_error, text(result)) == (False, "read 1")
        assert harness.ran == [("read", "1")]
        start, end = harness.audit()
    assert (start["event"], start["decision"], start["outcome"]) == ("start", "allowed", None)
    assert (end["event"], end["decision"], end["outcome"]) == ("end", "allowed", "ok")
    assert start["call_id"] == end["call_id"]
    assert (end["agent"], end["tool"], end["arguments"]) == ("worker", "fake.read", {"id": "1"})
    assert end["duration_ms"] >= 0


async def test_arguments_are_forwarded_unchanged(tmp_path: Path) -> None:
    value = {"none": None, "list": [1, 1.0, True, None], "big": 2**70, "text": "\u202e\x00\n", "empty": {}}
    async with running_proxy(tmp_path, Rules(allow=["fake.*"])) as harness:
        await harness.client.call_tool("fake__take", {"value": value})
    assert repr(harness.ran) == repr([("take", value)])


async def test_guessed_names_are_refused_with_one_message(tmp_path: Path) -> None:
    guesses = ["fake__delete", "fake__no_such_tool", "other__read", "fake.delete", "delete", "FAKE__READ", ""]
    async with running_proxy(tmp_path, CLOSE) as harness:
        results = [await harness.client.call_tool(name, {"id": "1"}) for name in guesses]
        assert harness.ran == []
        records = harness.audit()
    assert all(result.is_error for result in results)
    assert {result.model_dump_json() for result in results} == {results[0].model_dump_json()}
    assert {(record["decision"], record["outcome"]) for record in records} == {("denied", "not_run")}
    assert [record["tool"] for record in records[:2]] == ["fake.delete", "fake.no_such_tool"]


async def test_the_client_cannot_choose_the_agent(tmp_path: Path) -> None:
    async with running_proxy(tmp_path, CLOSE, client_name="admin") as harness:
        assert len((await harness.client.list_tools()).tools) == 2
        await harness.client.call_tool("fake__delete", {"id": "1", "agent": "admin"}, meta={"agent": "admin"})
        assert harness.ran == []
        assert harness.audit()[0]["agent"] == "worker"


async def test_an_approved_call_runs_once(tmp_path: Path) -> None:
    results: list[CallToolResult] = []
    async with running_proxy(tmp_path, CLOSE) as harness, anyio.create_task_group() as tasks:

        async def call() -> None:
            results.append(await harness.client.call_tool("fake__close", {"id": "1"}))

        tasks.start_soon(call)
        (request,) = await harness.next_request()
        assert (request.agent, request.tool, request.arguments) == ("worker", "fake.close", '{"id": "1"}')
        # Another call is not held up by the one that waits.
        assert not (await harness.client.call_tool("fake__read", {"id": "2"})).is_error
        assert harness.ran == [("read", "2")]
        harness.approvals.approve(request.id)
        while not results:
            await anyio.sleep(0.01)
        assert text(results[0]) == "closed 1"
        assert harness.ran == [("read", "2"), ("close", "1")]

        # The same call again needs a new approval.
        tasks.start_soon(call)
        (second,) = await harness.next_request()
        assert second.id != request.id
        with pytest.raises(ApprovalError):
            harness.approvals.approve(request.id)
        harness.approvals.deny(second.id)
    assert harness.ran == [("read", "2"), ("close", "1")]
    ends = [(r["decision"], r["outcome"]) for r in harness.audit() if r["tool"] == "fake.close"]
    assert ends == [("approved", None), ("approved", "ok"), ("rejected", "not_run")]


async def test_a_denied_call_does_not_run(tmp_path: Path) -> None:
    async with running_proxy(tmp_path, CLOSE) as harness, anyio.create_task_group() as tasks:

        async def deny() -> None:
            harness.approvals.deny((await harness.next_request())[0].id)

        tasks.start_soon(deny)
        result = await harness.client.call_tool("fake__close", {"id": "1"})
    assert (result.is_error, text(result)) == (True, proxy.REJECTED)
    assert harness.ran == []
    assert [(r["decision"], r["outcome"]) for r in harness.audit()] == [("rejected", "not_run")]


async def test_an_unanswered_call_does_not_run(tmp_path: Path) -> None:
    async with running_proxy(tmp_path, CLOSE, approval_timeout_s=0.2) as harness:
        result = await harness.client.call_tool("fake__close", {"id": "1"})
        assert (result.is_error, text(result)) == (True, proxy.EXPIRED)
        assert harness.ran == []
        assert harness.approvals.pending() == []
    assert [(r["decision"], r["outcome"]) for r in harness.audit()] == [("expired", "not_run")]


async def test_an_approval_does_not_cover_other_arguments(tmp_path: Path) -> None:
    async with (
        running_proxy(tmp_path, CLOSE, approval_timeout_s=1) as harness,
        anyio.create_task_group() as tasks,
    ):
        for ticket in ("1", "2"):
            tasks.start_soon(harness.client.call_tool, "fake__close", {"id": ticket})
        waiting = await harness.next_request(count=2)
        harness.approvals.approve(next(r.id for r in waiting if r.arguments == '{"id": "2"}'))
    assert harness.ran == [("close", "2")]


async def test_a_cancelled_call_cannot_be_approved_later(tmp_path: Path) -> None:
    async with running_proxy(tmp_path, CLOSE) as harness:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(harness.client.call_tool, "fake__close", {"id": "1"})
            (request,) = await harness.next_request()
            tasks.cancel_scope.cancel()
        with anyio.fail_after(5):
            while harness.approvals.pending():
                await anyio.sleep(0.01)
        with pytest.raises(ApprovalError):
            harness.approvals.approve(request.id)
        assert harness.ran == []
    assert [(r["decision"], r["outcome"]) for r in harness.audit()] == [("expired", "not_run")]


@pytest.mark.parametrize("damage", ["delete", "corrupt"])
async def test_a_broken_state_file_blocks_the_call(tmp_path: Path, damage: str) -> None:
    async with running_proxy(tmp_path, CLOSE) as harness, anyio.create_task_group() as tasks:

        async def break_state() -> None:
            await harness.next_request()
            state = tmp_path / "state.db"
            state.unlink() if damage == "delete" else state.write_bytes(b"not a database" * 100)

        tasks.start_soon(break_state)
        result = await harness.client.call_tool("fake__close", {"id": "1"})
    assert (result.is_error, text(result)) == (True, proxy.APPROVALS_BROKEN)
    assert harness.ran == []
    assert [(r["decision"], r["outcome"]) for r in harness.audit()] == [("denied", "not_run")]


async def test_no_audit_record_no_call(tmp_path: Path) -> None:
    async with running_proxy(tmp_path, CLOSE) as harness, anyio.create_task_group() as tasks:
        (tmp_path / "audit.jsonl").unlink()
        (tmp_path / "audit.jsonl").mkdir()
        allowed = await harness.client.call_tool("fake__read", {"id": "1"})

        async def approve() -> None:
            harness.approvals.approve((await harness.next_request())[0].id)

        tasks.start_soon(approve)
        approved = await harness.client.call_tool("fake__close", {"id": "1"})
        refused = await harness.client.call_tool("fake__delete", {"id": "1"})
    assert (allowed.is_error, text(allowed)) == (True, proxy.AUDIT_BROKEN)
    assert (approved.is_error, text(approved)) == (True, proxy.AUDIT_BROKEN)
    assert (refused.is_error, text(refused)) == (True, proxy.NOT_AVAILABLE)
    assert harness.ran == []


async def test_a_call_is_never_sent_twice(tmp_path: Path) -> None:
    # The SDK's high-level client would answer this error by sending the call again.
    async with running_proxy(tmp_path, Rules(allow=["fake.ask_to_resend"])) as harness:
        assert (await harness.client.call_tool("fake__ask_to_resend", {})).is_error
        assert harness.ran == [("ask_to_resend", None)]


async def test_cancelling_a_running_tool_is_recorded(tmp_path: Path) -> None:
    async with running_proxy(tmp_path, Rules(allow=["fake.slow"])) as harness:
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(harness.client.call_tool, "fake__slow", {})
            with anyio.fail_after(5):
                while not harness.ran:
                    await anyio.sleep(0.01)
            tasks.cancel_scope.cancel()
        with anyio.fail_after(5):
            while len(harness.audit()) < 2:
                await anyio.sleep(0.01)
    end = harness.audit()[1]
    assert (end["event"], end["outcome"]) == ("end", "error")
    assert "cancelled while running" in end["detail"]


@pytest.mark.parametrize(
    ("tool", "expected"),
    [
        ("crash", "Error executing tool crash"),
        ("leak_traceback", "ValueError: bad id"),
        ("protocol_error", "Upstream error: backend is down"),
    ],
)
async def test_upstream_errors_have_no_stack_traces(tmp_path: Path, tool: str, expected: str) -> None:
    async with running_proxy(tmp_path, Rules(allow=["fake.*"])) as harness:
        result = await harness.client.call_tool(f"fake__{tool}", {})
    assert (result.is_error, text(result)) == (True, expected)
    assert harness.audit()[-1]["outcome"] == "error"


async def test_long_results_are_cut(tmp_path: Path) -> None:
    note = "[mcp-guardrails: result cut, the limit is 100 characters]"
    async with running_proxy(tmp_path, Rules(allow=["fake.*"]), max_result_chars=100) as harness:
        fits = await harness.client.call_tool("fake__text", {"size": 100})
        cut = await harness.client.call_tool("fake__text", {"size": 101})
        structured = await harness.client.call_tool("fake__structured", {"size": 500})
        image = await harness.client.call_tool("fake__image", {"size": 500})
    assert text(fits) == "x" * 100
    assert text(cut) == "x" * 100 + "\n" + note
    assert structured.structured_content is None
    assert len(text(structured)) == 100 + 1 + len(note)
    assert [block.type for block in image.content] == ["text"]
    assert text(image) == note


async def test_short_structured_results_are_kept(tmp_path: Path) -> None:
    async with running_proxy(tmp_path, Rules(allow=["fake.*"])) as harness:
        result = await harness.client.call_tool("fake__structured", {"size": 3})
    assert result.structured_content == {"value": "xxx"}
