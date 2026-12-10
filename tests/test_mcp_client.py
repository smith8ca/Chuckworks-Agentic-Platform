"""The tool gateway's Streamable HTTP client against a strict fake MCP server that
behaves like an SDK server: session ids, protocol-version header, SSE responses,
202 for notifications, and an expired session (404) mid-way.

    python -m unittest tests.test_mcp_client -v
"""
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from caplib.mcp import MCPClient  # noqa: E402

STATE = {"sessions": set(), "expire_next": False, "seen_headers": [], "n": 0}


class StrictMCP(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _reply(self, code, body=b"", ctype=None, headers=None):
        self.send_response(code)
        if ctype:
            self.send_header("Content-Type", ctype)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        accept = self.headers.get("Accept", "")
        if "application/json" not in accept or "text/event-stream" not in accept:
            return self._reply(406, b"bad accept")
        STATE["seen_headers"].append({k: self.headers.get(k) for k in ("X-CAP-Sandbox", "X-CAP-Requested-By", "MCP-Protocol-Version")})
        if msg.get("method") == "initialize":
            STATE["n"] += 1
            sid = f"s{STATE['n']}"
            STATE["sessions"].add(sid)
            body = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "fake"}}})
            return self._reply(200, body.encode(), "application/json", {"Mcp-Session-Id": sid})
        sid = self.headers.get("Mcp-Session-Id")
        if sid not in STATE["sessions"]:
            return self._reply(400, b"missing session")
        if STATE["expire_next"] and "id" in msg:
            STATE["expire_next"] = False
            STATE["sessions"].discard(sid)
            return self._reply(404, b"session expired")
        if self.headers.get("MCP-Protocol-Version") != "2025-06-18":
            return self._reply(400, b"bad protocol version")
        if "id" not in msg:  # notification
            return self._reply(202)
        if msg["method"] == "tools/list":
            result = {"tools": [{"name": "crm.get_order", "annotations": {"readOnlyHint": True}}]}
        else:
            result = {"content": [{"type": "text", "text": "{}"}], "structuredContent": {"order": msg["params"]["arguments"]["order_id"]}, "isError": False}
        # answer as an SSE stream with a notification first, like a streaming server may
        sse = (f"event: message\ndata: {json.dumps({'jsonrpc': '2.0', 'method': 'notifications/progress', 'params': {}})}\n\n"
               f"event: message\ndata: {json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': result})}\n\n")
        self._reply(200, sse.encode(), "text/event-stream")


class StreamableHTTPClient(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 8199), StrictMCP)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_full_exchange(self):
        c = MCPClient("fake", "http://127.0.0.1:8199")
        self.assertEqual(c.initialize()["serverInfo"]["name"], "fake")
        self.assertEqual(c.list_tools()[0]["name"], "crm.get_order")
        out = c.call_tool("crm.get_order", {"order_id": "O-1"}, sandbox=True, requested_by="analyst.1")
        self.assertEqual(out, {"order": "O-1"})
        last = STATE["seen_headers"][-1]
        self.assertEqual(last["X-CAP-Sandbox"], "1")
        self.assertEqual(last["X-CAP-Requested-By"], "analyst.1")

    def test_reinitialises_after_expired_session(self):
        c = MCPClient("fake", "http://127.0.0.1:8199")
        c.initialize()
        first = c.session_id
        STATE["expire_next"] = True
        self.assertEqual(c.call_tool("crm.get_order", {"order_id": "O-2"}), {"order": "O-2"})
        self.assertNotEqual(c.session_id, first)


if __name__ == "__main__":
    unittest.main()
