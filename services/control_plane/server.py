"""CAP control plane HTTP API and demo console."""
import json
import os
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from caplib import auth, http  # noqa: E402
from services.control_plane.platform_core import DeployError, Platform  # noqa: E402

P = Platform(Path(os.environ.get("CAP_DATA_DIR", str(ROOT / "state"))))
JAEGER_UI = os.environ.get("CAP_JAEGER_UI", "http://localhost:16686")


def login(req):
    b = req.json or {}
    return http.call("POST", P.identity_url + "/token", {"username": b.get("username"), "password": b.get("password")},
                     span_name="identity /token")


def platform(req):
    auth.require(req)
    svcs = {"identity": P.identity_url, "model-gateway": P.model_url, "knowledge": P.knowledge_url, "scheduler": P.scheduler_url,
            **{f"mcp-{n}": c.base for n, c in P.mcp.items()}}
    health = {}
    for name, url in svcs.items():
        try:
            health[name] = {"ok": True, "url": url, **http.call("GET", url + "/health", timeout=3, span_name=f"health {name}")}
        except http.HTTPError as e:
            health[name] = {"ok": False, "url": url, "error": e.message}
    for name, url in (x.split("=", 1) for x in filter(None, os.environ.get("CAP_EXTRA_HEALTH", "").split(","))):
        try:  # infrastructure that isn't a CAP service, e.g. the LiteLLM proxy
            with urllib.request.urlopen(url, timeout=3) as r:
                health[name] = {"ok": r.status == 200, "url": url.rsplit("/health", 1)[0]}
        except Exception as e:
            health[name] = {"ok": False, "url": url, "error": str(e)[:120]}
    if not P.catalog:
        P.refresh_catalog()
    return {"services": health, "catalog": list(P.catalog.values()), "kill_switch": P.policy.kill_switch,
            "jaeger_ui": JAEGER_UI, "otlp": os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "")}


def solutions(req):
    auth.require(req)
    return {"deployments": P.store.deployments()}


def deploy(req):
    claims = auth.require(req, roles=["platform-admin"])
    b = req.json or {}
    try:
        return P.deploy(b.get("manifest", {}), b.get("files", {}), claims)
    except DeployError as e:
        P.audit.record("solution_deploy_failed", solution=b.get("manifest", {}).get("solution"), by=claims["sub"], reason=str(e))
        raise http.HTTPError(400, f"deploy refused: {e}")


def retire(req):
    claims = auth.require(req, roles=["platform-admin"])
    return P.undeploy((req.json or {}).get("solution"), claims)


def run(req):
    claims = auth.require(req)
    b = req.json or {}
    trigger = b.get("trigger", "user")
    if trigger == "schedule" and claims.get("kind") != "service":
        raise http.HTTPError(403, "only the scheduler may use the schedule trigger", "denied")
    return P.run(b.get("solution"), claims, b.get("request", ""), trigger=trigger, session_id=b.get("session"))


def workflows(req):
    auth.require(req)
    return {"runs": P.store.run_records(int(req.query.get("limit", 30)))}


def session(req):
    claims = auth.require(req)
    sid = req.query.get("id", "")
    return {"id": sid, "turns": P.store.session(sid)}


def approvals(req):
    auth.require(req)
    return {"approvals": P.store.approvals()}


def decide(req):
    claims = auth.require(req)
    b = req.json or {}
    return P.decide(b.get("id"), claims, bool(b.get("approve", True)), b.get("note", ""))


def audit(req):
    auth.require(req)
    ok, bad = P.audit.verify()
    rows = P.audit.read()
    return {"ok": ok, "bad_index": bad, "count": len(rows), "records": rows[-80:][::-1]}


def systems(req):
    auth.require(req)
    out = {}
    for n in P.mcp:
        try:
            out[n] = P.mcp_call(n, "snapshot")
        except http.HTTPError as e:
            out[n] = {"error": e.message}
    return out


def killswitch(req):
    claims = auth.require(req, roles=["platform-admin"])
    P.policy.kill_switch = bool((req.json or {}).get("on"))
    P.audit.record("kill_switch", on=P.policy.kill_switch, by=claims["sub"])
    return {"kill_switch": P.policy.kill_switch}


def reset(req):
    auth.require(req, roles=["platform-admin"])
    P.reset(full=bool((req.json or {}).get("full")))
    return {"reset": True}


def tamper(req):
    """Demo only: edit one audit record on disk to show the hash chain catching it."""
    auth.require(req, roles=["platform-admin"])
    rows = P.audit.path.read_text().splitlines()
    i = next((i for i, l in enumerate(rows) if json.loads(l).get("event") == "tool_executed"), len(rows) - 1)
    rec = json.loads(rows[i])
    rec["user"] = "someone.else"
    rows[i] = json.dumps(rec)
    P.audit.path.write_text("\n".join(rows) + "\n")
    return {"tampered_record": i + 1}


def reindex(req):
    auth.require(req, roles=["platform-admin"])
    return http.call("POST", P.knowledge_url + "/v1/reindex", {}, token=req.bearer(), span_name="knowledge /v1/reindex", timeout=300)


def fire(req):
    auth.require(req)
    return http.call("POST", P.scheduler_url + "/v1/fire", req.json or {}, token=req.bearer(), span_name="scheduler /v1/fire")


def jobs(req):
    auth.require(req)
    return http.call("GET", P.scheduler_url + "/v1/jobs", span_name="scheduler /v1/jobs")


if __name__ == "__main__":
    try:
        P.refresh_catalog()
    except Exception:
        pass
    web = Path(__file__).resolve().parent / "web" / "index.html"
    http.serve("cap-control-plane", int(os.environ.get("PORT", 8100)), {
        ("GET", "/health"): lambda r: {"status": "ok", "service": "control-plane", "tools": len(P.catalog)},
        ("POST", "/v1/auth/login"): login,
        ("GET", "/v1/me"): lambda r: auth.require(r),
        ("GET", "/v1/platform"): platform,
        ("GET", "/v1/solutions"): solutions,
        ("POST", "/v1/solutions"): deploy,
        ("POST", "/v1/solutions/retire"): retire,
        ("POST", "/v1/runs"): run,
        ("GET", "/v1/runs"): lambda r: (auth.require(r), {"runs": P.runs})[1],
        ("GET", "/v1/approvals"): approvals,
        ("GET", "/v1/workflows"): workflows,
        ("GET", "/v1/session"): session,
        ("POST", "/v1/approvals/decide"): decide,
        ("GET", "/v1/audit"): audit,
        ("GET", "/v1/systems"): systems,
        ("POST", "/v1/killswitch"): killswitch,
        ("POST", "/v1/reset"): reset,
        ("POST", "/v1/demo/tamper"): tamper,
        ("POST", "/v1/schedule/fire"): fire,
        ("POST", "/v1/knowledge/reindex"): reindex,
        ("GET", "/v1/schedule"): jobs,
    }, static={"/": (str(web), "text/html; charset=utf-8")})
