"""Minimal distributed tracing, standard library only.

- W3C trace context: reads and writes the `traceparent` header so one request
  can be followed across every CAP service.
- OTLP/HTTP JSON export: if OTEL_EXPORTER_OTLP_ENDPOINT is set (for example
  http://jaeger:4318), finished spans are batched and posted to <endpoint>/v1/traces.
  Any OpenTelemetry-compatible backend (Jaeger, Grafana Tempo, an OTel collector)
  can receive them.

This stands in for the OpenTelemetry SDK so the thin slice has no dependencies.
Swap to the official SDK when the observability layer is deepened.
"""
import contextvars
import json
import os
import queue
import secrets
import threading
import time
import urllib.request
from contextlib import contextmanager

SERVICE = os.environ.get("OTEL_SERVICE_NAME", "cap")
ENDPOINT = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").rstrip("/")

_current = contextvars.ContextVar("cap_span", default=None)
_q: "queue.Queue[dict]" = queue.Queue(maxsize=5000)
_listeners = []  # callables(span_dict), used by the control plane to show spans in its UI


def set_service(name: str):
    global SERVICE
    SERVICE = name


def add_listener(fn):
    _listeners.append(fn)


def parse_traceparent(value):
    try:
        ver, tid, sid, flags = value.split("-")
        if len(tid) == 32 and len(sid) == 16:
            return tid, sid
    except (AttributeError, ValueError):
        pass
    return None, None


def traceparent():
    s = _current.get()
    return f"00-{s['traceId']}-{s['spanId']}-01" if s else None


def current_trace_id():
    s = _current.get()
    return s["traceId"] if s else None


@contextmanager
def span(name, kind="internal", parent_header=None, **attrs):
    """Start a span. kind: internal | server | client."""
    parent = _current.get()
    if parent_header:
        tid, psid = parse_traceparent(parent_header)
    elif parent:
        tid, psid = parent["traceId"], parent["spanId"]
    else:
        tid, psid = None, None
    s = {
        "traceId": tid or secrets.token_hex(16),
        "spanId": secrets.token_hex(8),
        "parentSpanId": psid or "",
        "name": name,
        "kind": kind,
        "service": SERVICE,
        "start": time.time_ns(),
        "attrs": {k: v for k, v in attrs.items() if v is not None},
        "status": "ok",
    }
    token = _current.set(s)
    try:
        yield s
    except Exception as e:
        if s["status"] == "ok":
            s["status"] = getattr(e, "span_status", "error")
        s["attrs"].setdefault("error", str(e)[:300])
        raise
    finally:
        s["end"] = time.time_ns()
        _current.reset(token)
        _finish(s)


def _finish(s):
    for fn in _listeners:
        try:
            fn(s)
        except Exception:
            pass
    if ENDPOINT:
        try:
            _q.put_nowait(s)
        except queue.Full:
            pass


_KIND = {"internal": 1, "server": 2, "client": 3}
_STATUS = {"ok": 1, "error": 2, "denied": 2, "paused": 0}


def _attr(k, v):
    if isinstance(v, bool):
        val = {"boolValue": v}
    elif isinstance(v, int):
        val = {"intValue": str(v)}
    elif isinstance(v, float):
        val = {"doubleValue": v}
    else:
        val = {"stringValue": v if isinstance(v, str) else json.dumps(v, default=str)[:2000]}
    return {"key": k, "value": val}


def _to_otlp(batch):
    by_service = {}
    for s in batch:
        by_service.setdefault(s["service"], []).append({
            "traceId": s["traceId"], "spanId": s["spanId"], "parentSpanId": s["parentSpanId"],
            "name": s["name"], "kind": _KIND.get(s["kind"], 1),
            "startTimeUnixNano": str(s["start"]), "endTimeUnixNano": str(s["end"]),
            "attributes": [_attr(k, v) for k, v in s["attrs"].items()] + [_attr("cap.status", s["status"])],
            "status": {"code": _STATUS.get(s["status"], 0)},
        })
    return {"resourceSpans": [
        {"resource": {"attributes": [_attr("service.name", svc), _attr("service.namespace", "cap")]},
         "scopeSpans": [{"scope": {"name": "caplib.otel"}, "spans": spans}]}
        for svc, spans in by_service.items()]}


def _exporter():
    while True:
        batch = [_q.get()]
        time.sleep(0.5)
        while not _q.empty() and len(batch) < 200:
            batch.append(_q.get_nowait())
        try:
            req = urllib.request.Request(ENDPOINT + "/v1/traces", data=json.dumps(_to_otlp(batch)).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=3).read()
        except Exception:
            pass  # tracing must never break the platform


if ENDPOINT:
    threading.Thread(target=_exporter, daemon=True, name="otlp-exporter").start()
