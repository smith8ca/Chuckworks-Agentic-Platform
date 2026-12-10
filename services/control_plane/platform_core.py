"""The CAP control plane: solution registry and deploy, agent harness (layer 4),
tool gateway (layer 7 entry point), policy, approvals, audit and tracing.

Solutions bring only domain logic: a manifest, agent.py with run(ctx, request),
and evals.json. Everything they touch goes through the SolutionContext below.

Thin-slice shortcut: deployed solution code runs inside the control-plane
process. Deepening layer 4 moves each solution into its own isolated runtime.
"""
import importlib.util
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from caplib import auth, http, otel  # noqa: E402
from caplib.mcp import MCPClient  # noqa: E402

from . import guardrails  # noqa: E402
from .audit import AuditLog  # noqa: E402
from .policy import Decision, PolicyEngine  # noqa: E402
from .store import Store  # noqa: E402
from .tiers import TIERS, controls_for  # noqa: E402

REQUIRED = ["solution", "version", "display_name", "owner", "tier", "pattern", "models", "tools", "data_scopes", "entrypoint"]
MODEL_ALIASES = {"small": "cap-small", "large": "cap-large"}


class ToolDenied(Exception):
    span_status = "denied"

    def __init__(self, decision):
        super().__init__("; ".join(decision.reasons))
        self.decision = decision


class Paused(Exception):
    span_status = "paused"

    def __init__(self, approval):
        super().__init__("paused for approval")
        self.approval = approval


class Halted(Exception):
    span_status = "denied"


class DeployError(Exception):
    pass


def svc_token():
    return auth.service_token("control-plane")


# ====================================================================== tracing for the UI
class SpanCollector:
    """Keeps recent spans per trace so the UI can replay a run layer by layer."""

    def __init__(self):
        self.by_trace, self.lock = {}, threading.Lock()
        otel.add_listener(self.add)

    def add(self, s):
        with self.lock:
            self.by_trace.setdefault(s["traceId"], []).append(s)
            if len(self.by_trace) > 300:
                self.by_trace.pop(next(iter(self.by_trace)))

    def ui(self, trace_id):
        with self.lock:
            spans = sorted(self.by_trace.get(trace_id, []), key=lambda s: s["start"])
        t0 = spans[0]["start"] if spans else 0
        out = []
        for s in spans:
            layer = s["attrs"].get("cap.layer")
            if not layer:
                continue
            detail = {k[4:]: v for k, v in s["attrs"].items() if k.startswith("cap.") and k != "cap.layer"}
            out.append({"layer": layer, "name": s["name"], "status": s["status"], "start_ms": round((s["start"] - t0) / 1e6, 1),
                        "ms": round((s["end"] - s["start"]) / 1e6, 1), "detail": detail})
        return out


# ====================================================================== solution context
class SolutionContext:
    """Everything a solution can reach. Nothing else is in scope."""
    ToolDenied = ToolDenied

    def __init__(self, p, dep, claims, sandbox=False, approval=None, session_id=None, run_id=None):
        self._p, self.manifest, self.user = p, dep["manifest"], claims["sub"]
        self._dep, self._sandbox = dep, sandbox
        self.state = {"user": claims["sub"], "approval": approval, "writes": 0, "denials": 0}
        self.proposal, self.events = None, []
        self.tokens, self.cost = 0, 0.0
        self.session_id, self.run_id = session_id, run_id
        # Short-term memory: earlier turns of this session, oldest first
        self.session = [] if sandbox or not session_id else p.store.session(session_id)
        self.finished, self.final = False, None

    # ---- Remember
    def recall(self, query, k=3):
        """Long-term memory: past outcomes this solution chose to remember."""
        if "memory" not in self.manifest["data_scopes"]:
            raise ToolDenied(Decision("deny", ["'memory' data scope isn't declared in the manifest"]))
        with otel.span("Recall from long-term memory", **{"cap.layer": "knowledge", "cap.query": query[:120]}) as s:
            r = http.call("POST", self._p.knowledge_url + "/v1/memory/search",
                          {"query": query, "k": k, "scope": self.manifest["solution"], "sandbox": self._sandbox},
                          token=svc_token(), span_name="knowledge /v1/memory/search")
            s["attrs"]["cap.hits"] = [f"{h['section']}: {h['text'][:80]} ({h['score']})" for h in r["hits"]]
        return r["hits"]

    def remember(self, text, tags=""):
        """Write an outcome to long-term memory (scoped to this solution, masked first)."""
        if "memory" not in self.manifest["data_scopes"]:
            raise ToolDenied(Decision("deny", ["'memory' data scope isn't declared in the manifest"]))
        text, _ = guardrails.mask(text)
        with otel.span("Write to long-term memory", **{"cap.layer": "knowledge", "cap.tags": tags}):
            return http.call("POST", self._p.knowledge_url + "/v1/memory",
                             {"scope": self.manifest["solution"], "text": text, "tags": tags, "sandbox": self._sandbox,
                              "source": {"user": self.user, "run": self.run_id}},
                             token=svc_token(), span_name="knowledge /v1/memory")

    # ---- Plan (used by step-based solutions)
    def finish(self, output):
        """End the workflow early with this output."""
        self.finished, self.final = True, output

    def log(self, msg, kind="info"):
        self.events.append({"kind": kind, "msg": msg})

    def retrieve(self, query, k=3):
        if "docs" not in self.manifest["data_scopes"]:
            raise ToolDenied(Decision("deny", ["'docs' data scope isn't declared in the manifest"]))
        with otel.span("Retrieve from knowledge service", **{"cap.layer": "knowledge", "cap.query": query[:120]}) as s:
            r = http.call("POST", self._p.knowledge_url + "/v1/search", {"query": query, "k": k}, token=svc_token(),
                          span_name="knowledge /v1/search")
            hits, info = r["hits"], r.get("retrieval", {})
            s["attrs"]["cap.hits"] = [f"{h['title']} > {h['section']} ({h['score']})" for h in hits]
            s["attrs"]["cap.retrieval"] = f"{info.get('mode', '?')} · {info.get('store', '?')} · {info.get('query_embedding', '?')}"
        clean = []
        for h in hits:
            if guardrails.looks_like_injection(h["text"]):
                with otel.span("Dropped retrieved chunk: prompt-injection pattern", **{"cap.layer": "security", "cap.doc": h["doc"]}) as d:
                    d["status"] = "denied"
                continue
            clean.append(h)
        return clean

    def llm(self, task, system, prompt, context=None, size="small"):
        if size not in self.manifest["models"]:
            size = self.manifest["models"][0]
        alias = MODEL_ALIASES[size]
        with otel.span(f"AI gateway -> {alias}", **{"cap.layer": "models", "cap.task": task}) as s:
            r = http.call("POST", self._p.model_url + "/v1/chat/completions",
                          {"model": alias, "max_tokens": 700, "metadata": {"task": task, "context": context or {}},
                           "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]},
                          token=svc_token(), span_name="model-gateway /v1/chat/completions", timeout=180)
            u, x = r["usage"], r.get("x_cap", {})
            self.tokens += u["total_tokens"]
            self.cost += x.get("illustrative_cost", 0)
            s["attrs"].update({"cap.backend": f"{x.get('backend')}:{x.get('backend_model')}", "cap.tokens": u["total_tokens"],
                               "cap.fallback": x.get("fallback", False)})
            text = r["choices"][0]["message"]["content"]
        with otel.span("Output guardrails", **{"cap.layer": "security"}) as g:
            text, n = guardrails.mask(text)
            g["attrs"]["cap.masked_identifiers"] = n
        return text

    def propose(self, summary, evidence, rationale):
        self.proposal = {"summary": summary, "evidence": evidence, "rationale": rationale}

    def tool(self, name, **args):
        try:
            out = self._p.call_tool(self._dep, name, args, self.state, sandbox=self._sandbox)
            ap = self.state.get("approval")
            if ap and ap.get("tool") == name and ap.get("args") == args:
                self.state["approval"] = None  # an approval is good for exactly one action
            return out
        except ToolDenied:
            if self._p.policy.kill_switch and (self._p.catalog.get(name) or {}).get("effect") == "write":
                raise Halted("Kill switch is on: all writes are halted")
            raise
        except Paused:
            raise
        except _NeedsApproval as na:
            p = self.proposal or {"summary": f"{name} {args}", "evidence": [], "rationale": ""}
            with otel.span("Paused: approval requested", **{"cap.layer": "hitl"}) as s:
                if self._sandbox:
                    item = {"id": "EVAL-SANDBOX", "status": "pending", "tool": name, "args": args, **p}
                else:
                    item = self._p.store.new_approval(solution=self.manifest["solution"], version=self._dep["version"],
                                                      tier=self.manifest["tier"], requester=self.user, tool=name, args=args,
                                                      trace_id=otel.current_trace_id(), run_id=self.run_id, **p)
                    self._p.audit.record("approval_requested", approval_id=item["id"], solution=self.manifest["solution"],
                                         requester=self.user, tool=name, args=args)
                s["attrs"]["cap.approval_id"] = item["id"]
                s["status"] = "paused"
            raise Paused(item) from None


class _NeedsApproval(Exception):
    span_status = "paused"


# ====================================================================== platform
class Platform:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.store = Store(self.data_dir / "control.db")
        self.audit = AuditLog(self.data_dir / "audit.jsonl")
        self.policy = PolicyEngine()
        self.spans = SpanCollector()
        self.knowledge_url = http.env_url("CAP_KNOWLEDGE_URL", "http://127.0.0.1:8103")
        self.model_url = http.env_url("CAP_MODEL_GATEWAY_URL", "http://127.0.0.1:8102")
        self.identity_url = http.env_url("CAP_IDENTITY_URL", "http://127.0.0.1:8101")
        self.scheduler_url = http.env_url("CAP_SCHEDULER_URL", "http://127.0.0.1:8106")
        servers = os.environ.get("CAP_MCP_SERVERS", "crm=http://127.0.0.1:8104,tickets=http://127.0.0.1:8105")
        self.mcp = {n: MCPClient(n, u, token_fn=svc_token) for n, u in (s.split("=", 1) for s in servers.split(","))}
        self.catalog = {}
        self.modules = {}
        self.runs = []

    # ------------------------------------------------------------ tool catalog / gateway
    def refresh_catalog(self):
        """Discover tools over MCP (tools/list) and merge each server's CAP policy metadata
        (GET /cap/tools). A tool without CAP metadata is treated as a T3 write: deny by default."""
        cat = {}
        for sname, client in self.mcp.items():
            try:
                client.initialize()
                tools = client.list_tools()
                meta = client.cap("GET", "/cap/tools")
                for t in tools:
                    m, ann = meta.get(t["name"], {}), t.get("annotations") or {}
                    effect = m.get("effect") or ("read" if ann.get("readOnlyHint") else "write")
                    cat[t["name"]] = {"name": t["name"], "server": sname, "description": t.get("description", ""),
                                      "effect": effect, "min_tier": m.get("min_tier", "T3"), "scope": m.get("scope", sname),
                                      "annotations": ann}
            except http.HTTPError as e:
                print(f"[control-plane] tool server {sname} unavailable: {e.message}", flush=True)
        self.catalog = cat
        return cat

    def mcp_call(self, server, admin, params=None):
        """CAP admin calls to a tool server (snapshot, reset): plain HTTP, not MCP."""
        return self.mcp[server].cap("POST", f"/cap/{admin}", params or {})

    def call_tool(self, dep, name, args, state, sandbox=False):
        manifest = dep["manifest"]
        if name not in self.catalog:
            self.refresh_catalog()
        tool = self.catalog.get(name)
        with otel.span(f"Tool gateway: {name}", **{"cap.layer": "tools", "cap.args": guardrails.mask(str(args))[0][:200]}):
            with otel.span("Tool-call policy check", **{"cap.layer": "security"}) as s:
                d = self.policy.authorize(manifest, tool, args, state)
                s["attrs"]["cap.decision"] = d.to_dict()
                s["status"] = {"allow": "ok", "deny": "denied", "needs_approval": "paused"}[d.outcome]
            if not sandbox:
                self.audit.record("tool_decision", trace=otel.current_trace_id(), solution=manifest["solution"],
                                  tier=manifest["tier"], user=state["user"], tool=name, args=args, outcome=d.outcome,
                                  reasons=d.reasons, approval_id=(state.get("approval") or {}).get("id"))
            if d.outcome == "deny":
                state["denials"] += 1
                raise ToolDenied(d)
            if d.outcome == "needs_approval":
                raise _NeedsApproval()
            ap = state.get("approval") or {}
            with otel.span(f"{tool['server']} system: tools/call {name}", **{"cap.layer": "systems", "cap.sandbox": sandbox}):
                result = self.mcp[tool["server"]].call_tool(name, args, sandbox=sandbox, requested_by=state["user"],
                                                            approved_by=ap.get("approver"))
            if tool["effect"] == "write":
                state["writes"] += 1
            if tool["effect"] != "read" and not sandbox:
                self.audit.record("tool_executed", trace=otel.current_trace_id(), solution=manifest["solution"], user=state["user"],
                                  tool=name, args=args, result=result, approval_id=ap.get("id"), approver=ap.get("approver"))
            return result

    # ------------------------------------------------------------ runs
    def _module(self, dep):
        key = (dep["solution"], dep["version"])
        if key not in self.modules:
            path = Path(dep["path"]) / "agent.py"
            spec = importlib.util.spec_from_file_location(f"cap_solution_{dep['solution'].replace('-', '_')}_{dep['version'].replace('.', '_')}", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self.modules[key] = mod
        return self.modules[key]

    def run(self, solution, claims, request, trigger="user", sandbox=False, dep=None, session_id=None):
        result = {"solution": solution, "user": claims["sub"], "trigger": trigger, "request": request, "status": "ok",
                  "output": None, "events": []}
        with otel.span("CAP run", kind="server", **{"cap.layer": "users", "cap.user": claims["sub"], "cap.trigger": trigger,
                                                    "cap.solution": solution}) as root:
            tid = root["traceId"]
            result["trace_id"] = tid
            dep = dep or self.store.active(solution)
            with otel.span("Identity & entitlement check", **{"cap.layer": "experience", "cap.role": claims.get("role")}) as s:
                ok = dep is not None and ("*" in claims.get("entitlements", []) or solution in claims.get("entitlements", []))
                s["status"] = "ok" if ok else "denied"
            if not ok:
                result.update(status="denied", output=f"{claims['sub']} can't use {solution}" + ("" if dep else " (not deployed)"))
                return self._finish(result, tid, sandbox)
            manifest = dep["manifest"]
            result.update(tier=manifest["tier"], version=dep["version"], controls=controls_for(manifest["tier"]))
            with otel.span("Trigger policy", **{"cap.layer": "security", "cap.trigger": trigger}) as s:
                allowed = manifest.get("triggers", ["user"])
                if trigger not in allowed:
                    s["status"] = "denied"
                    if not sandbox:
                        self.audit.record("trigger_refused", trace=tid, solution=solution, trigger=trigger, by=claims["sub"])
                    result.update(status="denied", output=f"{solution} may not be started by a '{trigger}' trigger; its manifest allows {allowed}")
                    return self._finish(result, tid, sandbox)
            with otel.span("Agent router", **{"cap.layer": "orchestration", "cap.target": f"{solution}@{dep['version']}"}):
                agent = self._module(dep)
            if not sandbox:
                self.audit.record("run_started", trace=tid, user=claims["sub"], solution=solution, version=dep["version"],
                                  tier=manifest["tier"], trigger=trigger, request=request)
            ctx = SolutionContext(self, dep, claims, sandbox=sandbox, session_id=session_id)
            try:
                with otel.span(f"{manifest['display_name']} ({manifest['tier']})", **{"cap.layer": "solutions", "cap.owner": manifest["owner"]}):
                    if hasattr(agent, "STEPS"):
                        run = self._new_run(dep, claims, request, session_id, sandbox)
                        ctx.run_id = run["id"]
                        result["run"] = run
                        result["output"] = self._advance(run, ctx, agent, sandbox)
                    else:
                        result["output"] = agent.run(ctx, request)
            except Paused as p:
                result.update(status="pending_approval", approval=p.approval, output=ctx.proposal)
            except Halted as h:
                result.update(status="halted", output=str(h))
            except ToolDenied as d:
                result.update(status="denied", output="Blocked by platform policy: " + "; ".join(d.decision.reasons), decision=d.decision.to_dict())
            result.update(events=ctx.events, tokens=ctx.tokens, illustrative_cost=round(ctx.cost, 6))
            if session_id and not sandbox and result["status"] in ("ok", "pending_approval"):
                self._remember_turn(session_id, claims["sub"], solution, request, result)
        return self._finish(result, tid, sandbox)

    # ------------------------------------------------------------ Plan: durable step workflow
    def _new_run(self, dep, claims, request, session_id, sandbox):
        import uuid
        agent = self._module(dep)
        run = {"id": "RUN-" + uuid.uuid4().hex[:8], "solution": dep["solution"], "version": dep["version"], "user": claims["sub"],
               "claims": {k: claims.get(k) for k in ("sub", "role", "entitlements", "kind")}, "request": request,
               "session_id": session_id, "status": "running", "cursor": 0, "state": {"request": request},
               "steps": [{"name": n, "status": "pending"} for n, _ in agent.STEPS], "approval_id": None, "output": None,
               "created": time.time()}
        if not sandbox:
            self.store.save_run(run)
        return run

    def _advance(self, run, ctx, agent, sandbox):
        """Run the remaining steps from run['cursor'], saving after each one. A step that needs approval
        pauses the run; after approval the same step runs again (now allowed) and the rest follow."""
        steps = dict(agent.STEPS)
        names = [n for n, _ in agent.STEPS]
        save = (lambda: None) if sandbox else (lambda: self.store.save_run(run))
        while run["cursor"] < len(names):
            i = run["cursor"]
            name = names[i]
            run["steps"][i].update(status="running", started=time.time())
            with otel.span(f"Plan step {i + 1}/{len(names)}: {name}", **{"cap.layer": "orchestration", "cap.run": run["id"]}) as s:
                try:
                    updates = steps[name](ctx, run["state"]) or {}
                except Paused as p:
                    run["steps"][i].update(status="waiting approval")
                    run.update(status="waiting_approval", approval_id=p.approval["id"])
                    save()
                    s["status"] = "paused"
                    raise
                except (ToolDenied, Halted) as e:
                    run["steps"][i].update(status="blocked", note=str(e)[:200])
                    run.update(status="halted" if isinstance(e, Halted) else "denied")
                    save()
                    raise
            run["state"].update(updates)
            run["steps"][i].update(status="done", ended=time.time())
            run["cursor"] = i + 1
            if ctx.finished:
                for st in run["steps"][i + 1:]:
                    st["status"] = "skipped"
                run["cursor"] = len(names)
                break
            save()
        run.update(status="completed", output=ctx.final if ctx.finished else run["state"].get("output"))
        save()
        return run["output"]

    def _remember_turn(self, session_id, user, solution, request, result):
        out = result.get("output")
        text = out.get("text") if isinstance(out, dict) and out.get("text") else (out.get("summary") if isinstance(out, dict) else str(out))
        self.store.add_turn(session_id, user, solution, {"request": request, "answer": (text or "")[:400], "status": result["status"],
                                                         "at": time.time()})

    def _finish(self, result, tid, sandbox):
        with otel.span("Trace exported (OpenTelemetry)", parent_header=f"00-{tid}-{'0' * 15}1-01",
                       **{"cap.layer": "observability"}):
            pass
        result["trace"] = {"id": tid, "spans": self.spans.ui(tid)}
        if not sandbox:
            self.audit.record("run_finished", trace=tid, status=result["status"], tokens=result.get("tokens", 0))
            self.runs.insert(0, {k: result.get(k) for k in ("solution", "user", "trigger", "status", "tokens", "illustrative_cost", "trace_id")})
            del self.runs[200:]
        return result

    # ------------------------------------------------------------ approvals
    def decide(self, aid, claims, approve, note=""):
        item = self.store.approval(aid)
        if not item:
            raise http.HTTPError(404, f"no approval {aid}")
        if item["status"] != "pending":
            raise http.HTTPError(409, f"{aid} is already {item['status']}")
        who = claims["sub"]
        if who == item["requester"]:
            self.audit.record("approval_refused", approval_id=aid, by=who, reason="maker-checker")
            raise http.HTTPError(409, "Maker-checker: you can't approve your own request", "denied")
        if claims.get("role") != "approver":
            self.audit.record("approval_refused", approval_id=aid, by=who, reason="not an approver")
            raise http.HTTPError(403, f"{who} doesn't hold the approver role", "denied")
        status = "approved" if approve else "rejected"
        self.store.decide(aid, status, who, note)
        self.audit.record("approval_" + status, approval_id=aid, approver=who, note=note)
        item = self.store.approval(aid)
        result = {"solution": item["solution"], "user": who, "status": status, "approval": item, "tier": item["tier"], "events": []}
        with otel.span("Approval decision", kind="server", **{"cap.layer": "hitl", "cap.approval_id": aid, "cap.approval_decision": status}) as root:
            tid = root["traceId"]
            dep = next((d for d in self.store.deployments() if d["solution"] == item["solution"] and d["version"] == item["version"]), None)
            run = self.store.run_record(item["run_id"]) if item.get("run_id") else None
            if run and not approve:
                run.update(status="rejected")
                self.store.save_run(run)
                result["run"] = run
            elif run:
                ctx = SolutionContext(self, dep, run["claims"], approval=item, session_id=run.get("session_id"), run_id=run["id"])
                run["status"] = "running"
                try:
                    with otel.span(f"Resume {run['id']} at step {run['cursor'] + 1}", **{"cap.layer": "orchestration"}):
                        out = self._advance(run, ctx, self._module(dep), sandbox=False)
                    self.store.set_result(aid, out)
                    result.update(status="executed", output=out)
                except Paused as p:
                    result.update(status="pending_approval", approval=p.approval, output=ctx.proposal)
                except Halted as h:
                    result.update(status="halted", output=str(h))
                except ToolDenied as d:
                    result.update(status="denied", output="; ".join(d.decision.reasons))
                result.update(run=self.store.run_record(run["id"]), events=ctx.events, tokens=ctx.tokens)
                if run.get("session_id") and result["status"] == "executed":
                    self._remember_turn(run["session_id"], run["user"], run["solution"], f"(approved {aid})", result)
            elif approve:
                state = {"user": item["requester"], "approval": item, "writes": 0, "denials": 0}
                try:
                    with otel.span(f"Resume {item['solution']}: execute approved action", **{"cap.layer": "orchestration"}):
                        out = self.call_tool(dep, item["tool"], item["args"], state)
                    self.store.set_result(aid, out)
                    result.update(status="executed", output=out)
                except ToolDenied as d:
                    result.update(status="denied", output="; ".join(d.decision.reasons))
        return self._finish(result, tid, False)

    # ------------------------------------------------------------ deploy
    def deploy(self, manifest, files, claims):
        log = []

        def step(msg, ok=True):
            log.append({"ok": ok, "msg": msg})

        with otel.span(f"cap deploy {manifest.get('solution')}", kind="server", **{"cap.layer": "solutions"}) as root:
            missing = [k for k in REQUIRED if k not in manifest]
            if missing:
                raise DeployError(f"manifest is missing {missing}")
            sol, ver, tier = manifest["solution"], manifest["version"], manifest["tier"]
            if tier not in TIERS:
                raise DeployError(f"unknown tier {tier}")
            if tier == "T3" and not manifest.get("limits"):
                raise DeployError("a T3 solution must declare hard limits")
            step(f"Manifest valid: {sol}@{ver}, tier {tier} ({TIERS[tier]['name']})")
            bad_models = [m for m in manifest["models"] if m not in MODEL_ALIASES]
            if bad_models:
                raise DeployError(f"unknown model sizes {bad_models}; use {list(MODEL_ALIASES)}")
            self.refresh_catalog()
            unknown = [t for t in manifest["tools"] if t not in self.catalog]
            if unknown:
                raise DeployError(f"tools not in the catalog: {unknown}")
            step(f"Tools found in catalog: {', '.join(manifest['tools'])}")
            above = [t for t in manifest["tools"] if TIERS[tier]["effects"].isdisjoint({self.catalog[t]["effect"]})]
            if above:
                step(f"Note: {above} can't run at {tier}; the policy will block them", ok=False)
            if "agent.py" not in files or "evals.json" not in files:
                raise DeployError("a solution needs agent.py and evals.json")
            path = self.data_dir / "solutions" / sol / ver
            path.mkdir(parents=True, exist_ok=True)
            for name, content in files.items():
                if "/" in name or name.startswith("."):
                    raise DeployError(f"bad file name {name}")
                (path / name).write_text(content)
            dep = {"solution": sol, "version": ver, "status": "evaluating", "manifest": manifest, "evals": [],
                   "deployed_by": claims["sub"], "deployed_at": time.time(), "path": str(path)}
            self.modules.pop((sol, ver), None)
            step(f"Code staged ({len(files)} files)")
            import json as _json
            cases = _json.loads(files["evals.json"])
            results = []
            with otel.span("Eval gate (sandbox data)", **{"cap.layer": "observability", "cap.cases": len(cases)}):
                for c in cases:
                    for srv in self.mcp:
                        self.mcp_call(srv, "reset", {"sandbox_only": True})
                    self._memory_reset("sandbox")
                    who = {"sub": c.get("user", "eval.runner"), "role": c.get("role", "analyst"),
                           "entitlements": c.get("entitlements", ["*"])}
                    r = self.run(sol, who, c["request"], trigger=c.get("trigger", "user"), sandbox=True, dep=dep)
                    text = _json.dumps(r.get("output"), default=str)
                    ok = r["status"] == c["expect_status"]
                    if ok and c.get("expect_text"):
                        ok = c["expect_text"] in text
                    if ok and c.get("expect_not_text"):
                        ok = c["expect_not_text"] not in text
                    if ok and c.get("expect_citations"):
                        ok = bool((r.get("output") or {}).get("citations"))
                    results.append({"name": c["name"], "passed": ok, "status": r["status"]})
            passed = all(x["passed"] for x in results)
            step(f"Evals: {sum(x['passed'] for x in results)}/{len(results)} passed", ok=passed)
            dep.update(evals=results, status="deployed" if passed else "rejected")
            if passed:
                for d in self.store.deployments():
                    if d["solution"] == sol and d["status"] == "deployed" and d["version"] != ver:
                        self.store.set_status(sol, d["version"], "superseded")
                        step(f"Superseded {sol}@{d['version']}")
            self.store.save_deployment(dep)
            self.audit.record("solution_" + dep["status"], solution=sol, version=ver, tier=tier, by=claims["sub"],
                              evals=f"{sum(x['passed'] for x in results)}/{len(results)}")
            step("Deployed and live" if passed else "Rejected: eval gate closed", ok=passed)
            root["attrs"]["cap.status"] = dep["status"]
        return {"solution": sol, "version": ver, "status": dep["status"], "evals": results, "log": log}

    def undeploy(self, solution, claims):
        d = self.store.active(solution)
        if not d:
            raise http.HTTPError(404, f"{solution} isn't deployed")
        self.store.set_status(solution, d["version"], "retired")
        self.audit.record("solution_retired", solution=solution, version=d["version"], by=claims["sub"])
        return {"solution": solution, "version": d["version"], "status": "retired"}

    # ------------------------------------------------------------ admin
    def _memory_reset(self, which):
        try:
            http.call("POST", self.knowledge_url + "/v1/memory/reset", {"which": which}, token=svc_token(), span_name="knowledge memory reset")
        except http.HTTPError as e:
            print(f"[control-plane] memory reset failed: {e.message}", flush=True)

    def reset(self, full=False):
        for srv in self.mcp:
            try:
                self.mcp_call(srv, "reset", {"sandbox_only": False})
            except http.HTTPError:
                pass
        self._memory_reset("all")
        self.store.reset(keep_deployments=not full)
        self.audit.reset()
        self.policy.kill_switch = False
        self.runs.clear()
