"""An upstream server for tests that need a real process."""

import os

from mcp.server import MCPServer

server = MCPServer("probe")


@server.tool()
def environment() -> dict[str, str]:
    return dict(os.environ)


@server.tool()
def touch(path: str) -> str:
    with open(path, "a") as file:
        file.write("ran\n")
    return "touched"


@server.tool()
def die() -> None:
    os._exit(1)


if __name__ == "__main__":
    server.run()
