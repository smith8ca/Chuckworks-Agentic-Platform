"""cap: command line for the Chuckworks Agentic Platform (layer 1 entry point).

    python cli/cap.py login admin.1            # password for demo users: demo
    python cli/cap.py status                   # health of every platform service
    python cli/cap.py deploy solutions/refund_agent
    python cli/cap.py solutions
    python cli/cap.py run refund-agent "Work ticket T-1042"
    python cli/cap.py run --session=s1 knowledge-assistant "How do we handle a duplicate charge?"
    python cli/cap.py workflows                # durable plan runs and where each one is
    python cli/cap.py approvals
    python cli/cap.py login approver.1 && python cli/cap.py approve AP-0001
    python cli/cap.py fire nightly-auto-refunds
    python cli/cap.py audit
    python cli/cap.py reindex                  # re-embed the documents (after models are pulled)
"""
import getpass
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

CP = os.environ.get("CAP_URL", "http://127.0.0.1:8100").rstrip("/")
TOKEN_FILE = Path(os.environ.get("CAP_TOKEN_FILE", Path.home() / ".cap_token"))


def api(method, path, body=None, auth=True):
    headers = {"Content-Type": "application/json"}
    if auth:
        if not TOKEN_FILE.exists():
            sys.exit("Not logged in. Run: cap login <user>")
        headers["Authorization"] = "Bearer " + TOKEN_FILE.read_text().strip()
    req = urllib.request.Request(CP + path, data=json.dumps(body).encode() if body is not None else None, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error")
        except ValueError:
            msg = str(e)
        sys.exit(f"Error {e.code}: {msg}")
    except urllib.error.URLError as e:
        sys.exit(f"Can't reach the control plane at {CP}: {e.reason}")


def show_trace(r):
    marks = {"ok": " ", "denied": "X", "paused": "~", "error": "!"}
    for s in r.get("trace", {}).get("spans", []):
        print(f"  [{marks.get(s['status'], '?')}] {s['layer']:<13} {s['name']}")


def show_plan(run):
    print(f"Plan {run['id']} ({run['status']}):")
    for i, st in enumerate(run["steps"], 1):
        print(f"  {i}. {st['name']:<18} {st['status']}")


def main(argv):
    if not argv:
        print(__doc__)
        return
    cmd, args = argv[0], argv[1:]
    if cmd == "login":
        user = args[0] if args else input("user: ")
        pw = os.environ.get("CAP_PASSWORD") or getpass.getpass(f"password for {user}: ")
        r = api("POST", "/v1/auth/login", {"username": user, "password": pw}, auth=False)
        TOKEN_FILE.write_text(r["access_token"])
        os.chmod(TOKEN_FILE, 0o600)
        print(f"Logged in as {user} ({r['claims']['role']})")
    elif cmd == "status":
        r = api("GET", "/v1/platform")
        for name, h in r["services"].items():
            print(f"  {'UP  ' if h['ok'] else 'DOWN'} {name:<15} {h['url']}")
        print(f"  tools in catalog: {len(r['catalog'])}   kill switch: {'ON' if r['kill_switch'] else 'off'}")
        print(f"  traces: {r['jaeger_ui']}" if r["otlp"] else "  traces: OTLP export not configured")
    elif cmd == "deploy":
        folder = Path(args[0])
        manifest = json.loads((folder / "manifest.json").read_text())
        files = {p.name: p.read_text() for p in folder.iterdir() if p.is_file() and p.suffix in (".py", ".json") and p.name != "manifest.json"}
        print(f"Deploying {manifest['solution']}@{manifest['version']} ({manifest['tier']}) ...")
        r = api("POST", "/v1/solutions", {"manifest": manifest, "files": files})
        for s in r["log"]:
            print(f"  {'ok ' if s['ok'] else '!! '} {s['msg']}")
        for e in r["evals"]:
            print(f"     {'PASS' if e['passed'] else 'FAIL'} {e['name']}")
        print(f"Result: {r['status'].upper()}")
    elif cmd == "solutions":
        for d in api("GET", "/v1/solutions")["deployments"]:
            m = d["manifest"]
            print(f"  {d['status']:<11} {d['solution']}@{d['version']}  {m['tier']}  evals {sum(e['passed'] for e in d['evals'])}/{len(d['evals'])}")
    elif cmd == "retire":
        print(api("POST", "/v1/solutions/retire", {"solution": args[0]}))
    elif cmd == "run":
        session = None
        if args and args[0].startswith("--session="):
            session, args = args[0].split("=", 1)[1], args[1:]
        r = api("POST", "/v1/runs", {"solution": args[0], "request": " ".join(args[1:]), "session": session})
        show_trace(r)
        print(f"Status: {r['status']}")
        out = r.get("output")
        if isinstance(out, dict) and out.get("text"):
            print(out["text"])
            for c in out.get("citations", []):
                print(f"  [{c['n']}] {c['title']} > {c['section']}")
        elif r["status"] == "pending_approval":
            print(f"Waiting for approval {r['approval']['id']}: {out['summary']}")
        else:
            print(out)
        if r.get("run"):
            show_plan(r["run"])
        print(f"Trace id: {r.get('trace_id')}")
    elif cmd == "approvals":
        for a in api("GET", "/v1/approvals")["approvals"]:
            print(f"  {a['id']} {a['status']:<9} {a['summary']}  (requested by {a['requester']}{', ' + a['approver'] if a['approver'] else ''})")
    elif cmd in ("approve", "reject"):
        r = api("POST", "/v1/approvals/decide", {"id": args[0], "approve": cmd == "approve"})
        show_trace(r)
        out = r.get("output")
        print(f"Status: {r['status']}  {out.get('text') if isinstance(out, dict) and out.get('text') else (out or '')}")
        if r.get("run"):
            show_plan(r["run"])
    elif cmd == "workflows":
        for run in api("GET", "/v1/workflows")["runs"]:
            done = sum(1 for st in run["steps"] if st["status"] == "done")
            print(f"  {run['id']}  {run['solution']:<20} {run['status']:<17} {done}/{len(run['steps'])} steps  {run['user']}")
    elif cmd == "fire":
        r = api("POST", "/v1/schedule/fire", {"job": args[0]})
        print(f"{r['job']}: {r['status']}  {r['output'] if isinstance(r['output'], str) else ''}")
    elif cmd == "audit":
        r = api("GET", "/v1/audit")
        print(f"Hash chain: {'intact' if r['ok'] else 'BROKEN at record ' + str(r['bad_index'] + 1)} ({r['count']} records)")
        for a in r["records"][:15]:
            print(f"  {a['event']:<20} {a.get('tool') or a.get('solution') or ''} {a.get('outcome') or ''}")
    elif cmd == "reindex":
        r = api("POST", "/v1/knowledge/reindex", {})
        for doc, (n, emb) in r["indexed"].items():
            print(f"  {doc:<24} {n} chunks  embeddings: {emb}")
    elif cmd == "killswitch":
        print(api("POST", "/v1/killswitch", {"on": args[0] == "on"}))
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
