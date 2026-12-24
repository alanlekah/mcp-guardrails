import os
import sys
from pathlib import Path

import pytest

from mcp_guardrails import proxy
from mcp_guardrails.policy import ServerConfig
from mcp_guardrails.proxy import UpstreamError, connect, stdio_client_for

UPSTREAM = str(Path(__file__).with_name("stdio_upstream.py"))

pytestmark = pytest.mark.anyio


async def start(config: ServerConfig) -> None:
    async with connect({"probe": stdio_client_for("probe", config)}):
        pass


async def test_only_listed_variables_reach_the_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLOUD_API_KEY", "must not leak")
    monkeypatch.setenv("LISTED", "from the proxy")
    for name in ("USER", "LOGNAME", "SHELL", "TERM"):  # The SDK passes these on by default.
        monkeypatch.setenv(name, "must not leak")
    config = ServerConfig(
        command=sys.executable, args=(UPSTREAM,), env={"MODE": "fixed"}, env_from=("LISTED", "TERM")
    )
    async with connect({"probe": stdio_client_for("probe", config)}) as tools:
        result = await next(tool for tool in tools if tool.name == "probe.environment").call({})
    seen = result.structured_content
    # Python and macOS add these two to every process by themselves.
    names = seen.keys() - {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    assert names == {"PATH", "HOME", "MODE", "LISTED", "TERM"}
    assert (seen["MODE"], seen["LISTED"], seen["PATH"]) == ("fixed", "from the proxy", os.environ["PATH"])


async def test_a_missing_variable_is_an_error() -> None:
    with pytest.raises(UpstreamError, match="unset variables: NOT_SET_ANYWHERE"):
        await start(ServerConfig(command=sys.executable, env_from=("NOT_SET_ANYWHERE",)))


async def test_a_missing_command_is_an_error() -> None:
    with pytest.raises(UpstreamError, match="'probe': command not found: no-such-command"):
        await start(ServerConfig(command="no-such-command"))


async def test_a_command_path_with_an_equals_sign_is_an_error(tmp_path: Path) -> None:
    # `env` would take it for a variable and run the first argument instead.
    command = tmp_path / "a=b"
    command.touch(mode=0o755)
    with pytest.raises(UpstreamError, match="may not contain '='"):
        await start(ServerConfig(command=str(command)))


async def test_an_upstream_that_exits_is_an_error() -> None:
    with pytest.raises(UpstreamError, match="server 'probe' failed to start"):
        await start(ServerConfig(command=sys.executable, args=("-c", "raise SystemExit(3)")))


async def test_an_upstream_that_never_answers_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proxy, "STARTUP_TIMEOUT_S", 0.3)
    monkeypatch.setattr("mcp.client.session.DISCOVER_TIMEOUT_SECONDS", 0.3)
    with pytest.raises(UpstreamError, match="timed out"):
        await start(ServerConfig(command="sh", args=("-c", "cat > /dev/null")))
