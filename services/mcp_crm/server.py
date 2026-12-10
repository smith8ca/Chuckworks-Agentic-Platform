"""Layer 7 + 8: CRM tool server (MCP-style) over a mock CRM system of record."""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from caplib import auth, http  # noqa: E402
from caplib.mcp import MCPServer  # noqa: E402
from caplib.sysdb import SystemDB  # noqa: E402

SCHEMA = """
create table customers(id text primary key, name text, tier text, email text);
create table orders(id text primary key, customer_id text, date text, amount real, status text);
create table payments(id text primary key, order_id text, amount real, date text, method text, status text);
create table refunds(id text primary key, payment_id text, amount real, reason text, created_at real, requested_by text, approved_by text);
"""


def load(db, seed):
    for c in seed["customers"]:
        db.execute("insert into customers values(?,?,?,?)", (c["id"], c["name"], c["tier"], c["email"]))
    for o in seed["orders"]:
        db.execute("insert into orders values(?,?,?,?,?)", (o["id"], o["customer_id"], o["date"], o["amount"], o["status"]))
    for p in seed["payments"]:
        db.execute("insert into payments values(?,?,?,?,?,?)", (p["id"], p["order_id"], p["amount"], p["date"], p["method"], p["status"]))


DB = SystemDB(SCHEMA, load)
mcp = MCPServer("cap-mcp-crm")
S = {"type": "string"}


@mcp.tool("crm.get_customer", "Look up a customer by id", "read", "T0", "crm", {"customer_id": S}, ["customer_id"])
def get_customer(customer_id, _sandbox=False):
    rows = DB.q("select id, name, tier from customers where id=?", customer_id, sandbox=_sandbox)
    return rows[0] if rows else {}


@mcp.tool("crm.get_order", "Get an order with its payments and refunds", "read", "T0", "crm", {"order_id": S}, ["order_id"])
def get_order(order_id, _sandbox=False):
    o = DB.q("select * from orders where id=?", order_id, sandbox=_sandbox)
    if not o:
        return {}
    pays = DB.q("select * from payments where order_id=? order by id", order_id, sandbox=_sandbox)
    refs = DB.q("select r.* from refunds r join payments p on p.id=r.payment_id where p.order_id=?", order_id, sandbox=_sandbox)
    return {**o[0], "payments": pays, "refunds": refs}


@mcp.tool("crm.issue_refund", "Refund a payment to its original method", "write", "T2", "crm",
          {"payment_id": S, "amount": {"type": "number"}, "reason": S}, ["payment_id", "amount", "reason"])
def issue_refund(payment_id, amount, reason, _sandbox=False, **meta):
    p = DB.q("select * from payments where id=?", payment_id, sandbox=_sandbox)
    if not p:
        raise ValueError(f"no payment {payment_id}")
    if amount > p[0]["amount"]:
        raise ValueError("refund exceeds payment amount")
    rid = f"R-{len(DB.q('select id from refunds', sandbox=_sandbox)) + 1:04d}"
    DB.x("insert into refunds values(?,?,?,?,?,?,?)", rid, payment_id, amount, reason, time.time(),
         meta.get("requested_by"), meta.get("approved_by"), sandbox=_sandbox)
    DB.x("update payments set status='refunded' where id=?", payment_id, sandbox=_sandbox)
    return {"refund_id": rid, "payment_id": payment_id, "amount": amount, "status": "refunded"}


@mcp.admin_route("snapshot")
def snapshot():
    return {"customers": DB.q("select id, name, tier from customers"), "payments": DB.q("select * from payments order by id"),
            "refunds": DB.q("select * from refunds order by id")}


@mcp.admin_route("reset")
def reset(sandbox_only=False):
    DB.reset(sandbox_only)
    return {"reset": True, "sandbox_only": sandbox_only}


def guard(req):
    auth.require(req, roles=["service"])  # only the platform's tool gateway may call tools


if __name__ == "__main__":
    routes = mcp.routes(guard)
    http.serve("cap-mcp-crm", int(os.environ.get("PORT", 8104)), routes)
