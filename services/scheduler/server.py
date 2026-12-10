"""Layer 1, Users & Triggers: scheduler (thin slice).

Fires configured jobs on an interval, as a service identity, through the
control plane's API. The control plane decides whether a solution may be
started by a schedule at all (its manifest must declare the 'schedule'
trigger), which is how CAP governs self-starting agents.
Also exposes POST /v1/fire so a demo can fire a job on demand.
Deepen later: EventBridge Scheduler or a cron service, plus event triggers.
"""
import json
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from caplib import auth, http, otel  # noqa: E402

CP = http.env_url("CAP_CONTROL_PLANE_URL", "http://127.0.0.1:8100")
JOBS = json.loads(Path(os.environ.get("CAP_SCHEDULE", str(Path(__file__).resolve().parents[2] / "data" / "schedule.json"))).read_text())
HISTORY = []


def fire(job):
    with otel.span(f"scheduled job {job['name']}", kind="internal", **{"cap.layer": "users", "cap.job": job["name"]}):
        try:
            tok = auth.service_token("scheduler")
            r = http.call("POST", CP + "/v1/runs", {"solution": job["solution"], "request": job["request"], "trigger": "schedule"},
                          token=tok, span_name="start run via control plane")
            out = {"status": r.get("status"), "output": r.get("output")}
        except http.HTTPError as e:
            out = {"status": "refused", "output": e.message}
    rec = {"job": job["name"], "at": time.time(), **out}
    HISTORY.insert(0, rec)
    del HISTORY[50:]
    print(f"[cap-scheduler] {job['name']}: {out['status']}", flush=True)
    return rec


def loop():
    nxt = {j["name"]: time.time() + j.get("every_seconds", 0) for j in JOBS if j.get("every_seconds")}
    while True:
        time.sleep(1)
        for j in JOBS:
            if j.get("every_seconds") and time.time() >= nxt[j["name"]]:
                nxt[j["name"]] = time.time() + j["every_seconds"]
                fire(j)


def fire_route(req):
    auth.require(req, roles=["platform-admin", "analyst", "approver"])
    name = (req.json or {}).get("job")
    job = next((j for j in JOBS if j["name"] == name), None)
    if not job:
        raise http.HTTPError(404, f"no job {name}")
    return fire(job)


if __name__ == "__main__":
    threading.Thread(target=loop, daemon=True).start()
    http.serve("cap-scheduler", int(os.environ.get("PORT", 8106)), {
        ("POST", "/v1/fire"): fire_route,
        ("GET", "/v1/jobs"): lambda r: {"jobs": JOBS, "history": HISTORY},
        ("GET", "/health"): lambda r: {"status": "ok", "service": "scheduler", "jobs": len(JOBS)},
    })
