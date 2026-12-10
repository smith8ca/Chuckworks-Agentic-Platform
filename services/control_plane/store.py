"""Durable control-plane state (SQLite): solution deployments and approvals.

Approvals survive a restart, so a run paused for approval can be resumed
later. This is the thin-slice stand-in for a workflow engine's wait state
(for example Step Functions or Temporal).
"""
import json
import sqlite3
import threading
import time
from pathlib import Path


class Store:
    def __init__(self, path: Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.db.executescript("""
        create table if not exists deployments(solution text, version text, status text, manifest text, evals text,
            deployed_by text, deployed_at real, path text, primary key(solution, version));
        create table if not exists approvals(id text primary key, status text, created real, solution text, version text,
            tier text, requester text, tool text, args text, summary text, evidence text, rationale text, trace_id text,
            approver text, decided real, note text, result text);
        create table if not exists workflow_runs(id text primary key, solution text, version text, user text, claims text,
            request text, session_id text, status text, cursor integer, state text, steps text, approval_id text,
            output text, created real, updated real);
        create table if not exists sessions(id text primary key, user text, solution text, turns text, updated real);
        """)
        try:  # databases created by v0.2 lack this column
            self.db.execute("alter table approvals add column run_id text")
        except sqlite3.OperationalError:
            pass

    # ---- deployments
    def save_deployment(self, d):
        with self.lock:
            self.db.execute("insert or replace into deployments values(?,?,?,?,?,?,?,?)",
                            (d["solution"], d["version"], d["status"], json.dumps(d["manifest"]), json.dumps(d["evals"]),
                             d["deployed_by"], d["deployed_at"], d["path"]))
            self.db.commit()

    def deployments(self):
        with self.lock:
            rows = self.db.execute("select * from deployments order by deployed_at desc").fetchall()
        return [{**dict(r), "manifest": json.loads(r["manifest"]), "evals": json.loads(r["evals"])} for r in rows]

    def active(self, solution):
        for d in self.deployments():
            if d["solution"] == solution and d["status"] == "deployed":
                return d
        return None

    def set_status(self, solution, version, status):
        with self.lock:
            self.db.execute("update deployments set status=? where solution=? and version=?", (status, solution, version))
            self.db.commit()

    # ---- approvals
    def new_approval(self, **a):
        with self.lock:
            n = self.db.execute("select count(*) from approvals").fetchone()[0] + 1
            aid = f"AP-{n:04d}"
            self.db.execute("insert into approvals(id,status,created,solution,version,tier,requester,tool,args,summary,evidence,rationale,trace_id,run_id) "
                            "values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (aid, "pending", time.time(), a["solution"], a["version"], a["tier"], a["requester"], a["tool"],
                             json.dumps(a["args"]), a["summary"], json.dumps(a["evidence"]), a["rationale"], a["trace_id"],
                             a.get("run_id")))
            self.db.commit()
        return self.approval(aid)

    def approval(self, aid):
        with self.lock:
            r = self.db.execute("select * from approvals where id=?", (aid,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["args"], d["evidence"] = json.loads(d["args"]), json.loads(d["evidence"])
        d["result"] = json.loads(d["result"]) if d["result"] else None
        return d

    def approvals(self):
        with self.lock:
            ids = [r[0] for r in self.db.execute("select id from approvals order by created desc").fetchall()]
        return [self.approval(i) for i in ids]

    def decide(self, aid, status, approver, note=""):
        with self.lock:
            self.db.execute("update approvals set status=?, approver=?, decided=?, note=? where id=?", (status, approver, time.time(), note, aid))
            self.db.commit()

    def set_result(self, aid, result):
        with self.lock:
            self.db.execute("update approvals set result=? where id=?", (json.dumps(result, default=str), aid))
            self.db.commit()

    # ---- workflow runs (durable plan-and-execute state)
    def save_run(self, r):
        with self.lock:
            self.db.execute("insert or replace into workflow_runs values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (r["id"], r["solution"], r["version"], r["user"], json.dumps(r["claims"]), r["request"], r.get("session_id"),
                             r["status"], r["cursor"], json.dumps(r["state"], default=str), json.dumps(r["steps"], default=str),
                             r.get("approval_id"), json.dumps(r.get("output"), default=str), r["created"], time.time()))
            self.db.commit()

    def run_record(self, rid):
        with self.lock:
            row = self.db.execute("select * from workflow_runs where id=?", (rid,)).fetchone()
        if not row:
            return None
        d = dict(row)
        for k in ("claims", "state", "steps", "output"):
            d[k] = json.loads(d[k]) if d[k] else None
        return d

    def run_records(self, limit=30):
        with self.lock:
            ids = [r[0] for r in self.db.execute("select id from workflow_runs order by updated desc limit ?", (limit,)).fetchall()]
        return [self.run_record(i) for i in ids]

    # ---- sessions (short-term memory)
    def session(self, sid):
        with self.lock:
            row = self.db.execute("select turns from sessions where id=?", (sid,)).fetchone()
        return json.loads(row[0]) if row else []

    def add_turn(self, sid, user, solution, turn, keep=10):
        turns = (self.session(sid) + [turn])[-keep:]
        with self.lock:
            self.db.execute("insert or replace into sessions values(?,?,?,?,?)", (sid, user, solution, json.dumps(turns, default=str), time.time()))
            self.db.commit()
        return turns

    def reset(self, keep_deployments=True):
        with self.lock:
            self.db.execute("delete from workflow_runs")
            self.db.execute("delete from sessions")
            self.db.execute("delete from approvals")
            if not keep_deployments:
                self.db.execute("delete from deployments")
            self.db.commit()
