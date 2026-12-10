"""MCP for CAP: a dependency-free tool server (used for local runs and tests) and a
Streamable HTTP client used by the platform's tool gateway.

The client follows the MCP Streamable HTTP transport (spec 2025-06-18):
- every JSON-RPC message is a POST to the MCP endpoint, with
  Accept: application/json, text/event-stream
- the server may answer with one JSON object or an SSE stream; both are handled
- an Mcp-Session-Id returned on initialize is sent on every later request, and a
  404 on a session triggers a fresh initialize
- MCP-Protocol-Version carries the negotiated version after initialize
So it works with the official MCP Python SDK servers (Docker) and with the
dependency-free server below (local runs).

CAP context travels in HTTP headers set by the gateway, never by the agent:
X-CAP-Sandbox, X-CAP-Requested-By, X-CAP-Approved-By, plus W3C traceparent.
CAP policy metadata for each tool (effect, minimum tier, data scope) is served
by each tool server at GET /cap/tools, next to the MCP endpoint.
"""
import inspect
import itertools
import json
import threading
import urllib.error
import urllib.request

from . import http, otel

PROTOCOL_VERSION = "2025-06-18"


# ====================================================================== dependency-free server
class Tool:
    def __init__(self, name, description, fn, effect, min_tier, scope, input_schema):
        self.name, self.description, self.fn = name, description, fn
        self.effect, self.min_tier, self.scope, self.input_schema = effect, min_tier, scope, input_schema

    def describe(self):
        return {"name": self.name, "description": self.description, "inputSchema": self.input_schema,
                "annotations": {"readOnlyHint": self.effect == "read", "destructiveHint": self.effect == "write"}}

    def cap_meta(self):
        return {"effect": self.effect, "min_tier": self.min_tier, "scope": self.scope}


def cap_headers(get):
    """Read CAP context from request headers. `get` is a header lookup function."""
    def g(name):
        return get(name) or get(name.lower())
    return {"sandbox": (g("X-CAP-Sandbox") or "").lower() in ("1", "true"),
            "requested_by": g("X-CAP-Requested-By"), "approved_by": g("X-CAP-Approved-By")}


class MCPServer:
    def __init__(self, name, version="0.2.0"):
        self.name, self.version = name, version
        self.tools: dict[str, Tool] = {}
        self.admin = {}

    def tool(self, name, description, effect, min_tier, scope, props=None, required=None):
        def deco(fn):
            schema = {"type": "object", "properties": props or {}, "required": required or []}
            self.tools[name] = Tool(name, description, fn, effect, min_tier, scope, schema)
            return fn
        return deco

    def admin_route(self, name):
        def deco(fn):
            self.admin[name] = fn
            return fn
        return deco

    def invoke(self, name, arguments, ctx):
        """Run a tool's business function with CAP context. Shared by both server flavours."""
        t = self.tools[name]
        kwargs = {**arguments, "_sandbox": ctx["sandbox"]}
        if any(p.kind == p.VAR_KEYWORD for p in inspect.signature(t.fn).parameters.values()):
            kwargs.update(requested_by=ctx["requested_by"], approved_by=ctx["approved_by"])
        return t.fn(**kwargs)

    def handle(self, req):
        msg = req.json or {}
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}

        def ok(result):
            return {"jsonrpc": "2.0", "id": mid, "result": result}

        if method == "initialize":
            return ok({"protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION), "capabilities": {"tools": {"listChanged": False}},
                       "serverInfo": {"name": self.name, "version": self.version}})
        if method and method.startswith("notifications/"):
            return (202, b"")
        if method == "tools/list":
            return ok({"tools": [t.describe() for t in self.tools.values()]})
        if method == "tools/call":
            name = params.get("name")
            if name not in self.tools:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {name}"}}
            ctx = cap_headers(req.headers.get)
            try:
                result = self.invoke(name, params.get("arguments") or {}, ctx)
                return ok({"content": [{"type": "text", "text": json.dumps(result, default=str)}],
                           "structuredContent": result if isinstance(result, dict) else {"result": result}, "isError": False})
            except Exception as e:
                return ok({"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True})
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}

    def routes(self, guard):
        """HTTP routes: /mcp (JSON-RPC) plus CAP admin routes, all behind `guard(req)`."""
        def wrap(fn):
            def inner(req):
                guard(req)
                return fn(req)
            return inner
        r = {("POST", "/mcp"): wrap(self.handle),
             ("GET", "/cap/tools"): wrap(lambda req: {t.name: t.cap_meta() for t in self.tools.values()}),
             ("GET", "/health"): lambda req: {"status": "ok", "server": self.name, "flavour": "stdlib", "tools": list(self.tools)}}
        for name, fn in self.admin.items():
            r[("POST", f"/cap/{name}")] = wrap(lambda req, fn=fn: fn(**(req.json or {})))
        return r


# ====================================================================== Streamable HTTP client
class MCPClient:
    _ids = itertools.count(1)

    def __init__(self, name, base_url, token_fn=None, endpoint="/mcp"):
        self.name, self.base, self.token_fn = name, base_url.rstrip("/"), token_fn
        self.url = self.base + endpoint
        self.session_id, self.protocol = None, None
        self.lock = threading.Lock()

    # ---- transport
    def _post(self, payload, extra_headers=None, expect_response=True):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self.token_fn:
            headers["Authorization"] = f"Bearer {self.token_fn()}"
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol:
            headers["MCP-Protocol-Version"] = self.protocol
        tp = otel.traceparent()
        if tp:
            headers["traceparent"] = tp
        headers.update(extra_headers or {})
        req = urllib.request.Request(self.url, data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                sid = r.headers.get("Mcp-Session-Id")
                if sid:
                    self.session_id = sid
                body = r.read().decode()
                ctype = r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            raise http.HTTPError(e.code, f"{self.name}: HTTP {e.code} {e.read().decode()[:200]}") from None
        except urllib.error.URLError as e:
            raise http.HTTPError(503, f"cannot reach tool server {self.name}: {e.reason}") from None
        if not expect_response:
            return None
        if "text/event-stream" in ctype:
            return self._from_sse(body, payload.get("id"))
        return json.loads(body) if body else None

    @staticmethod
    def _from_sse(body, want_id):
        """Pick the JSON-RPC response for our request id out of an SSE stream."""
        for event in body.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(l[5:].lstrip() for l in event.split("\n") if l.startswith("data:"))
            if not data:
                continue
            msg = json.loads(data)
            if msg.get("id") == want_id and ("result" in msg or "error" in msg):
                return msg
        raise http.HTTPError(502, "SSE stream ended without a response")

    def rpc(self, method, params=None, extra_headers=None):
        with otel.span(f"mcp {self.name} {method}", kind="client", **{"rpc.system": "jsonrpc", "rpc.method": method}):
            if self.protocol is None and method != "initialize":
                self.initialize()
            msg = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params or {}}
            try:
                out = self._post(msg, extra_headers)
            except http.HTTPError as e:
                if e.code == 404 and self.session_id:  # session expired: start a new one, retry once
                    self.session_id, self.protocol = None, None
                    self.initialize()
                    out = self._post({**msg, "id": next(self._ids)}, extra_headers)
                else:
                    raise
            if out is None:
                raise http.HTTPError(502, f"{self.name}: empty response to {method}")
            if "error" in out:
                raise http.HTTPError(502, f"{self.name}: {out['error'].get('message')}")
            return out["result"]

    # ---- MCP methods
    def initialize(self):
        with self.lock:
            self.session_id, self.protocol = None, None
            msg = {"jsonrpc": "2.0", "id": next(self._ids), "method": "initialize",
                   "params": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                              "clientInfo": {"name": "cap-tool-gateway", "version": "0.2.0"}}}
            out = self._post(msg)
            if "error" in out:
                raise http.HTTPError(502, f"{self.name}: initialize failed: {out['error'].get('message')}")
            self.protocol = out["result"].get("protocolVersion", PROTOCOL_VERSION)
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_response=False)
            return out["result"]

    def list_tools(self):
        tools, cursor = [], None
        while True:
            r = self.rpc("tools/list", {"cursor": cursor} if cursor else {})
            tools += r.get("tools", [])
            cursor = r.get("nextCursor")
            if not cursor:
                return tools

    def call_tool(self, name, arguments, sandbox=False, requested_by=None, approved_by=None):
        headers = {"X-CAP-Sandbox": "1" if sandbox else "0"}
        if requested_by:
            headers["X-CAP-Requested-By"] = requested_by
        if approved_by:
            headers["X-CAP-Approved-By"] = approved_by
        r = self.rpc("tools/call", {"name": name, "arguments": arguments}, extra_headers=headers)
        if r.get("isError"):
            raise http.HTTPError(502, f"tool {name} failed: " + " ".join(c.get("text", "") for c in r.get("content", [])))
        sc = r.get("structuredContent")
        if isinstance(sc, dict):
            return sc["result"] if set(sc) == {"result"} else sc
        texts = [c.get("text", "") for c in r.get("content", []) if c.get("type") == "text"]
        try:
            return json.loads(texts[0]) if texts else None
        except ValueError:
            return texts[0]

    # ---- CAP admin side-channel (plain HTTP next to the MCP endpoint)
    def cap(self, method, path, body=None):
        return http.call(method, self.base + path, body, token=self.token_fn() if self.token_fn else None,
                         span_name=f"{self.name} {path}")
