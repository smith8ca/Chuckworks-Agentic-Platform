"""Hosting CAP tool servers on the official MCP Python SDK (v2), Streamable HTTP.

Written to the SDK v2 docs (py.sdk.modelcontextprotocol.io): MCPServer,
@mcp.tool(annotations=ToolAnnotations(...)), Context.headers, TokenVerifier +
AuthSettings, streamable_http_app(transport_security=...), and
mcp.session_manager.run() in the host app's lifespan. It couldn't be run
where it was written; check it against the pinned SDK version on first start.

Each tool server also serves CAP's admin side-channel (GET /cap/tools,
POST /cap/snapshot, POST /cap/reset) as plain Starlette routes, reusing the
business functions and policy metadata of the dependency-free server module.
"""
import contextlib
import os

from mcp.server import MCPServer
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import Context
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from . import otel, token
from .mcp import cap_headers

SCOPE = "cap:tools"


class CAPTokenVerifier(TokenVerifier):
    """Accepts only CAP service tokens (the platform's tool gateway)."""

    async def verify_token(self, tok: str) -> AccessToken | None:
        try:
            claims = token.verify(tok)
        except token.TokenError:
            return None
        if claims.get("role") != "service":
            return None
        return AccessToken(token=tok, client_id=claims["sub"], scopes=[SCOPE], expires_at=claims.get("exp"))


def new_server(name):
    identity = os.environ.get("CAP_IDENTITY_URL", "http://127.0.0.1:8101")
    self_url = os.environ.get("CAP_SELF_URL", f"http://127.0.0.1:{os.environ.get('PORT', '8000')}")
    return MCPServer(name, token_verifier=CAPTokenVerifier(),
                     auth=AuthSettings(issuer_url=AnyHttpUrl(identity), resource_server_url=AnyHttpUrl(self_url + "/mcp"),
                                       required_scopes=[SCOPE]))


def read_only():
    return ToolAnnotations(read_only_hint=True, destructive_hint=False)


def drafting():
    return ToolAnnotations(read_only_hint=False, destructive_hint=False)


def destructive():
    return ToolAnnotations(read_only_hint=False, destructive_hint=True)


def call(core, name, args, ctx: Context):
    """Run a business function with the CAP context from the gateway's headers, traced."""
    h = ctx.headers or {}
    get = h.get if hasattr(h, "get") else (lambda k: None)
    cap = cap_headers(get)
    with otel.span(f"tool {name}", kind="server", parent_header=get("traceparent"),
                   **{"cap.sandbox": cap["sandbox"], "cap.requested_by": cap["requested_by"]}):
        return core.invoke(name, args, cap)


def app(mcp_sdk, core):
    """Starlette app: CAP admin routes first, then the MCP endpoint at /mcp."""

    def guard(request: Request):
        auth = request.headers.get("authorization", "")
        try:
            claims = token.verify(auth[7:] if auth.startswith("Bearer ") else "")
        except token.TokenError as e:
            return JSONResponse({"error": str(e)}, status_code=401)
        if claims.get("role") != "service":
            return JSONResponse({"error": "service token required"}, status_code=403)
        return None

    async def tools(request: Request):
        return guard(request) or JSONResponse({t.name: t.cap_meta() for t in core.tools.values()})

    def admin(fn):
        async def handler(request: Request):
            denied = guard(request)
            if denied:
                return denied
            body = await request.json() if (await request.body()) else {}
            return JSONResponse(fn(**body))
        return handler

    async def health(request: Request):
        return JSONResponse({"status": "ok", "server": core.name, "flavour": "mcp-sdk", "tools": list(core.tools)})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with mcp_sdk.session_manager.run():
            yield

    # Inside the compose network the Host header is the service name (e.g. mcp-crm:8104), which the SDK's
    # default DNS-rebinding check rejects. The port isn't published to the host, and every call needs a
    # CAP service token, so the check is switched off here. Re-enable it with allowed_hosts if exposed.
    security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    routes = [Route("/health", health), Route("/cap/tools", tools)]
    routes += [Route(f"/cap/{n}", admin(fn), methods=["POST"]) for n, fn in core.admin.items()]
    routes.append(Mount("/", app=mcp_sdk.streamable_http_app(transport_security=security)))
    return Starlette(routes=routes, lifespan=lifespan)
