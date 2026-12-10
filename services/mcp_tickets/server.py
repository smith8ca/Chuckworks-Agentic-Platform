"""Layer 7 + 8: ticketing tool server (MCP-style) over a mock ticketing system."""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from caplib import auth, http  # noqa: E402
from caplib.mcp import MCPServer  # noqa: E402
from caplib.sysdb import SystemDB  # noqa: E402

SCHEMA = """
create table tickets(id text primary key, customer_id text, subject text, body text, status text);
create table comments(id integer primary key autoincrement, ticket_id text, body text, author text, kind text, created_at real);
"""


def load(db, seed):
    for t in seed["tickets"]:
        db.execute("insert into tickets values(?,?,?,?,?)", (t["id"], t["customer_id"], t["subject"], t["body"], t["status"]))


DB = SystemDB(SCHEMA, load)
mcp = MCPServer("cap-mcp-tickets")
S = {"type": "string"}


@mcp.tool("tickets.get", "Get a ticket and its comments", "read", "T0", "tickets", {"ticket_id": S}, ["ticket_id"])
def get(ticket_id, _sandbox=False):
    t = DB.q("select * from tickets where id=?", ticket_id, sandbox=_sandbox)
    if not t:
        return {}
    return {**t[0], "comments": DB.q("select * from comments where ticket_id=? order by id", ticket_id, sandbox=_sandbox)}


@mcp.tool("tickets.search", "Search open tickets by text", "read", "T0", "tickets", {"text": S}, [])
def search(text="", _sandbox=False):
    return DB.q("select id, customer_id, subject, status from tickets where status='open' and (lower(subject) like ? or lower(body) like ?)",
                f"%{text.lower()}%", f"%{text.lower()}%", sandbox=_sandbox)


@mcp.tool("tickets.add_draft_reply", "Add a draft reply for a person to review and send", "draft", "T1", "tickets",
          {"ticket_id": S, "body": S}, ["ticket_id", "body"])
def add_draft_reply(ticket_id, body, _sandbox=False, **meta):
    DB.x("insert into comments(ticket_id, body, author, kind, created_at) values(?,?,?,?,?)",
         ticket_id, body, meta.get("requested_by", "agent"), "draft", time.time(), sandbox=_sandbox)
    return {"ticket_id": ticket_id, "status": "draft saved"}


@mcp.tool("tickets.close", "Close a ticket with a resolution note", "write", "T2", "tickets",
          {"ticket_id": S, "resolution": S}, ["ticket_id", "resolution"])
def close(ticket_id, resolution, _sandbox=False, **meta):
    DB.x("update tickets set status='closed' where id=?", ticket_id, sandbox=_sandbox)
    DB.x("insert into comments(ticket_id, body, author, kind, created_at) values(?,?,?,?,?)",
         ticket_id, resolution, meta.get("requested_by", "agent"), "resolution", time.time(), sandbox=_sandbox)
    return {"ticket_id": ticket_id, "status": "closed"}


@mcp.admin_route("snapshot")
def snapshot():
    return {"tickets": DB.q("select * from tickets order by id"), "comments": DB.q("select * from comments order by id desc")}


@mcp.admin_route("reset")
def reset(sandbox_only=False):
    DB.reset(sandbox_only)
    return {"reset": True, "sandbox_only": sandbox_only}


def guard(req):
    auth.require(req, roles=["service"])


if __name__ == "__main__":
    routes = mcp.routes(guard)
    http.serve("cap-mcp-tickets", int(os.environ.get("PORT", 8105)), routes)
