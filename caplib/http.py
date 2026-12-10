"""Tiny HTTP service and client helpers shared by every CAP service.
Standard library only, so each service runs on a bare python image."""
import json
import os
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import otel


class HTTPError(Exception):
    def __init__(self, code, message, span_status="error"):
        super().__init__(message)
        self.code, self.message, self.span_status = code, message, span_status


class Request:
    def __init__(self, handler, body):
        self.method = handler.command
        u = urlparse(handler.path)
        self.path = u.path
        self.query = {k: v[0] for k, v in parse_qs(u.query).items()}
        self.headers = handler.headers
        self.body = body
        self.json = None
        if body:
            try:
                self.json = json.loads(body)
            except ValueError:
                self.json = None
        self.params = {}

    def bearer(self):
        h = self.headers.get("Authorization", "")
        return h[7:] if h.startswith("Bearer ") else None


def serve(name, port, routes, static=None):
    """routes: {("GET", "/path"): fn(req) -> (status, obj) or obj}. Paths may end in '/*' for a prefix match.
    static: {"/": (file_path, content_type)}"""
    otel.set_service(name)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj, ctype="application/json"):
            data = obj if isinstance(obj, bytes) else json.dumps(obj, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            tp = otel.traceparent()
            if tp:
                self.send_header("traceparent", tp)
            self.end_headers()
            self.wfile.write(data)

        def _route(self, method):
            path = urlparse(self.path).path
            if method == "GET" and static and path in static:
                fp, ct = static[path]
                with open(fp, "rb") as f:
                    return self._send(200, f.read(), ct)
            fn = routes.get((method, path))
            params = {}
            if not fn:
                for (m, p), f in routes.items():
                    if m == method and p.endswith("/*") and path.startswith(p[:-1]):
                        fn, params = f, {"rest": path[len(p) - 1:]}
                        break
            if not fn:
                return self._send(404, {"error": f"no route {method} {path}"})
            n = int(self.headers.get("Content-Length", 0) or 0)
            req = Request(self, self.rfile.read(n) if n else b"")
            req.params = params
            quiet = path in ("/health",)
            try:
                if quiet:
                    out = fn(req)
                else:
                    with otel.span(f"{method} {path}", kind="server", parent_header=self.headers.get("traceparent"),
                                   **{"http.method": method, "http.route": path}):
                        out = fn(req)
                code, obj = out if isinstance(out, tuple) else (200, out)
                if isinstance(obj, (bytes, str)) and code == 200 and isinstance(out, tuple) and len(out) == 3:
                    pass
                self._send(code, obj)
            except HTTPError as e:
                self._send(e.code, {"error": e.message})
            except Exception as e:  # keep services up; report the error
                self._send(500, {"error": f"{type(e).__name__}: {e}"})

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def do_DELETE(self):
            self._route("DELETE")

    host = os.environ.get("CAP_BIND", "127.0.0.1")
    srv = ThreadingHTTPServer((host, port), H)
    print(f"[{name}] listening on {host}:{port}", flush=True)
    srv.serve_forever()


def call(method, url, body=None, token=None, timeout=60, span_name=None, **attrs):
    """JSON HTTP call with trace propagation. Raises HTTPError on non-2xx."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with otel.span(span_name or f"{method} {url}", kind="client", **{"http.url": url, **attrs}) as s:
        tp = otel.traceparent()
        if tp:
            headers["traceparent"] = tp
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                msg = json.loads(raw).get("error", raw.decode()[:300])
            except ValueError:
                msg = raw.decode()[:300]
            s["status"] = "error"
            raise HTTPError(e.code, msg) from None
        except urllib.error.URLError as e:
            s["status"] = "error"
            raise HTTPError(503, f"cannot reach {url}: {e.reason}") from None


def env_url(name, default):
    return os.environ.get(name, default).rstrip("/")
