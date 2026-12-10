"""CRM tool server on the official MCP Python SDK (Streamable HTTP). Used in Docker.
Business logic and CAP policy metadata come from server.py; this file only hosts them."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import uvicorn  # noqa: E402
from mcp.server.mcpserver import Context  # noqa: E402

from caplib import mcp_sdk, otel  # noqa: E402
from services.mcp_crm import server as core_mod  # noqa: E402

core = core_mod.mcp
mcp = mcp_sdk.new_server("cap-mcp-crm")


@mcp.tool(name="crm.get_customer", description="Look up a customer by id", annotations=mcp_sdk.read_only())
def get_customer(customer_id: str, ctx: Context) -> dict:
    return mcp_sdk.call(core, "crm.get_customer", {"customer_id": customer_id}, ctx)


@mcp.tool(name="crm.get_order", description="Get an order with its payments and refunds", annotations=mcp_sdk.read_only())
def get_order(order_id: str, ctx: Context) -> dict:
    return mcp_sdk.call(core, "crm.get_order", {"order_id": order_id}, ctx)


@mcp.tool(name="crm.issue_refund", description="Refund a payment to its original method", annotations=mcp_sdk.destructive())
def issue_refund(payment_id: str, amount: float, reason: str, ctx: Context) -> dict:
    return mcp_sdk.call(core, "crm.issue_refund", {"payment_id": payment_id, "amount": amount, "reason": reason}, ctx)


if __name__ == "__main__":
    otel.set_service("cap-mcp-crm")
    uvicorn.run(mcp_sdk.app(mcp, core), host=os.environ.get("CAP_BIND", "0.0.0.0"), port=int(os.environ.get("PORT", 8104)))
