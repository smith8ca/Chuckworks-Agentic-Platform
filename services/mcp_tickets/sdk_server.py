"""Ticketing tool server on the official MCP Python SDK (Streamable HTTP). Used in Docker.
Business logic and CAP policy metadata come from server.py; this file only hosts them."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import uvicorn  # noqa: E402
from mcp.server.mcpserver import Context  # noqa: E402

from caplib import mcp_sdk, otel  # noqa: E402
from services.mcp_tickets import server as core_mod  # noqa: E402

core = core_mod.mcp
mcp = mcp_sdk.new_server("cap-mcp-tickets")


@mcp.tool(name="tickets.get", description="Get a ticket and its comments", annotations=mcp_sdk.read_only())
def get(ticket_id: str, ctx: Context) -> dict:
    return mcp_sdk.call(core, "tickets.get", {"ticket_id": ticket_id}, ctx)


@mcp.tool(name="tickets.search", description="Search open tickets by text", annotations=mcp_sdk.read_only())
def search(ctx: Context, text: str = "") -> list:
    return mcp_sdk.call(core, "tickets.search", {"text": text}, ctx)


@mcp.tool(name="tickets.add_draft_reply", description="Add a draft reply for a person to review and send",
          annotations=mcp_sdk.drafting())
def add_draft_reply(ticket_id: str, body: str, ctx: Context) -> dict:
    return mcp_sdk.call(core, "tickets.add_draft_reply", {"ticket_id": ticket_id, "body": body}, ctx)


@mcp.tool(name="tickets.close", description="Close a ticket with a resolution note", annotations=mcp_sdk.destructive())
def close(ticket_id: str, resolution: str, ctx: Context) -> dict:
    return mcp_sdk.call(core, "tickets.close", {"ticket_id": ticket_id, "resolution": resolution}, ctx)


if __name__ == "__main__":
    otel.set_service("cap-mcp-tickets")
    uvicorn.run(mcp_sdk.app(mcp, core), host=os.environ.get("CAP_BIND", "0.0.0.0"), port=int(os.environ.get("PORT", 8105)))
