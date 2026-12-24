"""The real command, real processes and real stdio on both sides of the proxy."""

import json
import subprocess
import sys
from pathlib import Path

import anyio
import pytest
from mcp import Client, StdioServerParameters

UPSTREAM = Path(__file__).with_name("stdio_upstream.py")
CLI = [sys.executable, "-m", "mcp_guardrails.cli"]


@pytest.fixture
def policy(tmp_path: Path) -> Path:
    path = tmp_path / "policy.yaml"
    path.write_text(f"""
servers:
  probe: {{command: {json.dumps(sys.executable)}, args: [{json.dumps(str(UPSTREAM))}]}}
agents:
  worker: {{allow: ["probe.die", "probe.environment"], approve: ["probe.touch"]}}
limits: {{approval_timeout_s: 10}}
""")
    return path


def serve_command(policy: Path) -> list[str]:
    folder = policy.parent / "run"
    files = ["--state", str(folder / "state.db"), "--audit", str(folder / "audit.jsonl")]
    return [*CLI, "serve", "--policy", str(policy), "--agent", "worker", *files]


def approvals(policy: Path, *args: str) -> str:
    command = [*CLI, "approvals", *args, "--state", str(policy.parent / "run" / "state.db")]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


@pytest.mark.anyio
async def test_the_whole_path_over_stdio(policy: Path, tmp_path: Path) -> None:
    command, *args = serve_command(policy)
    proof = tmp_path / "proof"

    async def approve() -> None:
        with anyio.fail_after(8):
            while "probe.touch" not in (listing := approvals(policy, "list")):
                await anyio.sleep(0.05)
        assert json.dumps({"path": str(proof)}) in listing
        assert not proof.exists()
        assert "approved once" in approvals(policy, "approve", listing.split()[0])

    async with Client(StdioServerParameters(command=command, args=args)) as client:
        names = [tool.name for tool in (await client.list_tools()).tools]
        assert names == ["probe__environment", "probe__touch", "probe__die"]
        assert (await client.call_tool("probe__missing", {})).is_error

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(approve)
            assert not (await client.call_tool("probe__touch", {"path": str(proof)})).is_error
        assert proof.read_text() == "ran\n"
        assert "nothing is waiting" in approvals(policy, "list")

        # An upstream server that dies turns into tool errors. The proxy stays up.
        for _ in range(2):
            assert (await client.call_tool("probe__die", {})).is_error
        assert len((await client.list_tools()).tools) == 3

    records = [json.loads(line) for line in (tmp_path / "run" / "audit.jsonl").read_text().splitlines()]
    assert [(r["tool"], r["decision"], r["outcome"]) for r in records] == [
        ("probe.missing", "denied", "not_run"),
        ("probe.touch", "approved", None),
        ("probe.touch", "approved", "ok"),
        ("probe.die", "allowed", None),
        ("probe.die", "allowed", "error"),
        ("probe.die", "allowed", None),
        ("probe.die", "allowed", "error"),
    ]


def test_a_client_that_leaves_or_sends_nan_gets_nothing_run(policy: Path, tmp_path: Path) -> None:
    """Raw JSON-RPC, because the SDK's client would not send NaN."""
    proof = tmp_path / "proof"

    def call(request_id: int, arguments: str) -> str:
        params = f'{{"name": "probe__touch", "arguments": {arguments}}}'
        return f'{{"jsonrpc": "2.0", "id": {request_id}, "method": "tools/call", "params": {params}}}\n'

    about = {"name": "raw", "version": "1"}
    params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": about}
    hello = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params}
    pipe = subprocess.PIPE
    with subprocess.Popen(serve_command(policy), stdin=pipe, stdout=pipe, text=True) as process:
        assert process.stdin and process.stdout
        process.stdin.write(json.dumps(hello) + "\n")
        process.stdin.write('{"jsonrpc": "2.0", "method": "notifications/initialized"}\n')
        process.stdin.write(call(2, f'{{"path": {json.dumps(str(proof))}, "n": NaN}}'))
        process.stdin.flush()
        process.stdout.readline()
        answer = json.loads(process.stdout.readline())
        assert answer["id"] == 2
        assert answer["result"]["content"][0]["text"] == "Not run: the approval could not be checked."

        process.stdin.write(call(3, json.dumps({"path": str(proof)})))
        process.stdin.flush()
        while "probe.touch" not in approvals(policy, "list"):
            pass
        process.stdin.close()
        assert process.wait(timeout=10) == 0

    assert "nothing is waiting" in approvals(policy, "list")
    assert not proof.exists()
