"""A small MCP server with an in-memory list of support tickets."""

from dataclasses import asdict, dataclass, field
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

server = MCPServer("tickets")


@dataclass
class Ticket:
    id: str
    title: str
    status: str = "open"
    comments: list[str] = field(default_factory=list)


_tickets = {
    ticket.id: ticket
    for ticket in (
        Ticket("T-1", "Login page shows a blank screen"),
        Ticket("T-2", "Export button does nothing"),
        Ticket("T-3", "Typo on the pricing page"),
    )
}


def _find(ticket_id: str) -> Ticket:
    if ticket_id not in _tickets:
        raise ToolError(f"no ticket {ticket_id}")
    return _tickets[ticket_id]


@server.tool()
def list_tickets() -> list[str]:
    """List all tickets, one line each."""
    return [f"{ticket.id} [{ticket.status}] {ticket.title}" for ticket in _tickets.values()]


@server.tool()
def get_ticket(ticket_id: str) -> dict[str, Any]:
    """Get one ticket with its comments."""
    return asdict(_find(ticket_id))


@server.tool()
def add_comment(ticket_id: str, text: str) -> str:
    """Add a comment to a ticket."""
    _find(ticket_id).comments.append(text)
    return f"comment added to {ticket_id}"


@server.tool()
def close_ticket(ticket_id: str) -> str:
    """Close a ticket."""
    _find(ticket_id).status = "closed"
    return f"{ticket_id} is closed"


@server.tool()
def delete_ticket(ticket_id: str) -> str:
    """Delete a ticket for good."""
    del _tickets[_find(ticket_id).id]
    return f"{ticket_id} is deleted"


if __name__ == "__main__":
    server.run()
