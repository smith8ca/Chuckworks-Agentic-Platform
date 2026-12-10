"""MVP loop stages that v0.2 lacked: Plan (durable step workflows that resume after
approval, even across a control-plane restart) and Remember (session memory and
long-term outcome memory).

    python -m unittest tests.test_mvp -v      (stop any running platform first)
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import dev  # noqa: E402
from tests.test_platform import CP, bundle, call, login  # noqa: E402


def wait_ready():
    for _ in range(80):
        try:
            urllib.request.urlopen(CP + "/health", timeout=1)
            k = json.loads(urllib.request.urlopen("http://127.0.0.1:8103/health", timeout=1).read())
            if k["chunks"] >= 12:
                return
        except Exception:
            pass
        time.sleep(0.25)


class MVP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.procs = dev.start(state_dir=cls.tmp.name, quiet=True)
        wait_ready()
        cls.admin, cls.analyst, cls.approver = (login(u) for u in ("admin.1", "analyst.1", "approver.1"))
        for f in ("knowledge_assistant", "refund_agent"):
            m, files = bundle(f)
            r = call("POST", "/v1/solutions", {"manifest": m, "files": files}, cls.admin)[1]
            assert r["status"] == "deployed", r

    @classmethod
    def tearDownClass(cls):
        dev.stop(cls.procs)
        cls.tmp.cleanup()

    def setUp(self):
        call("POST", "/v1/reset", {}, self.admin)

    def restart_control_plane(self):
        cp = self.procs[-1]  # dev.SERVICES lists the control plane last
        cp.terminate()
        cp.wait(timeout=5)
        env = {**os.environ, "PORT": "8100", "CAP_DATA_DIR": self.tmp.name, "OTEL_SERVICE_NAME": "cap-control-plane"}
        self.procs[-1] = subprocess.Popen([sys.executable, str(ROOT / "services/control_plane/server.py")], env=env, cwd=ROOT,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_ready()

    def test_plan_pauses_and_resumes_after_restart(self):
        r = call("POST", "/v1/runs", {"solution": "refund-agent", "request": "Work ticket T-1042", "session": "s-refund"}, self.analyst)[1]
        self.assertEqual(r["status"], "pending_approval")
        run = r["run"]
        self.assertEqual(run["status"], "waiting_approval")
        self.assertEqual([s["status"] for s in run["steps"]][:5], ["done", "done", "done", "done", "waiting approval"])
        self.assertEqual(run["steps"][5]["status"], "pending")
        self.restart_control_plane()  # the paused plan must survive this
        approver = login("approver.1")
        r = call("POST", "/v1/approvals/decide", {"id": r["approval"]["id"], "approve": True}, approver)[1]
        self.assertEqual(r["status"], "executed")
        self.assertEqual(r["run"]["status"], "completed")
        self.assertTrue(all(s["status"] == "done" for s in r["run"]["steps"]))
        sysm = call("GET", "/v1/systems", tok=approver)[1]
        self.assertEqual(len(sysm["crm"]["refunds"]), 1)
        drafts = [c for c in sysm["tickets"]["comments"] if c["kind"] == "draft" and c["ticket_id"] == "T-1042"]
        self.assertEqual(len(drafts), 1)  # the step after the approved one ran too

    def test_rejected_plan_stops(self):
        r = call("POST", "/v1/runs", {"solution": "refund-agent", "request": "Work ticket T-1042"}, self.analyst)[1]
        r = call("POST", "/v1/approvals/decide", {"id": r["approval"]["id"], "approve": False}, self.approver)[1]
        self.assertEqual(r["run"]["status"], "rejected")
        self.assertFalse(call("GET", "/v1/systems", tok=self.admin)[1]["crm"]["refunds"])

    def test_long_term_memory_informs_later_runs(self):
        r = call("POST", "/v1/runs", {"solution": "refund-agent", "request": "Work ticket T-1042"}, self.analyst)[1]
        call("POST", "/v1/approvals/decide", {"id": r["approval"]["id"], "approve": True}, self.approver)
        r = call("POST", "/v1/runs", {"solution": "refund-agent", "request": "Work ticket T-1042 again"}, self.analyst)[1]
        self.assertEqual(r["status"], "ok")
        self.assertIn("no duplicate", r["output"]["text"])
        self.assertIn("handled before", r["output"]["text"])
        self.assertTrue(any("Memory:" in e["msg"] for e in r["events"]))

    def test_session_follow_up(self):
        s = "s-follow"
        call("POST", "/v1/runs", {"solution": "knowledge-assistant", "request": "How do we handle a duplicate charge?", "session": s}, self.analyst)
        r = call("POST", "/v1/runs", {"solution": "knowledge-assistant", "request": "And who approves it?", "session": s}, self.analyst)[1]
        self.assertTrue(any("Follow-up" in e["msg"] for e in r["events"]))
        self.assertIn("Approval", [c["section"] for c in r["output"]["citations"]])
        turns = call("GET", f"/v1/session?id={s}", tok=self.analyst)[1]["turns"]
        self.assertEqual(len(turns), 2)

    def test_memory_needs_declared_scope(self):
        m = {"solution": "nosy-agent", "version": "0.1.0", "display_name": "Nosy agent", "owner": "test", "tier": "T0",
             "pattern": "test", "models": ["small"], "tools": ["tickets.search"], "data_scopes": ["tickets"], "entrypoint": "agent:run"}
        files = {"agent.py": "def run(ctx, request):\n    return {'type': 'answer', 'text': str(ctx.recall('anything'))}\n",
                 "evals.json": json.dumps([{"name": "memory refused without scope", "request": "x", "expect_status": "denied"}])}
        r = call("POST", "/v1/solutions", {"manifest": m, "files": files}, self.admin)[1]
        self.assertEqual(r["status"], "deployed")  # its own eval proves recall() is refused
        r = call("POST", "/v1/runs", {"solution": "nosy-agent", "request": "x"}, self.analyst)[1]
        self.assertEqual(r["status"], "denied")
        self.assertIn("memory", r["output"])

if __name__ == "__main__":
    unittest.main()
