"""End-to-end platform test: starts every service locally (no Docker), deploys
both solutions through the control plane, and checks the platform guarantees.

    python -m unittest tests.test_platform -v      (stop any running platform first)
"""
import json
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import dev  # noqa: E402

CP = "http://127.0.0.1:8100"


def call(method, path, body=None, tok=None):
    h = {"Content-Type": "application/json"}
    if tok:
        h["Authorization"] = "Bearer " + tok
    req = urllib.request.Request(CP + path, data=json.dumps(body).encode() if body is not None else None, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def login(u):
    return call("POST", "/v1/auth/login", {"username": u, "password": "demo"})[1]["access_token"]


def bundle(folder):
    folder = ROOT / "solutions" / folder
    m = json.loads((folder / "manifest.json").read_text())
    files = {p.name: p.read_text() for p in folder.iterdir() if p.suffix in (".py", ".json") and p.name != "manifest.json"}
    return m, files


class Platform(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.procs = dev.start(state_dir=cls.tmp.name, quiet=True)
        for _ in range(80):
            try:
                urllib.request.urlopen(CP + "/health", timeout=1)
                k = json.loads(urllib.request.urlopen("http://127.0.0.1:8103/health", timeout=1).read())
                if k["chunks"] >= 12:
                    break
            except Exception:
                pass
            time.sleep(0.25)
        cls.admin, cls.analyst, cls.approver, cls.contractor = (login(u) for u in ("admin.1", "analyst.1", "approver.1", "contractor.1"))
        for f in ("knowledge_assistant", "refund_agent"):
            m, files = bundle(f)
            code, r = call("POST", "/v1/solutions", {"manifest": m, "files": files}, cls.admin)
            assert code == 200 and r["status"] == "deployed", r

    @classmethod
    def tearDownClass(cls):
        dev.stop(cls.procs)
        cls.tmp.cleanup()

    def setUp(self):
        call("POST", "/v1/reset", {}, self.admin)

    def run_(self, sol, req, tok):
        return call("POST", "/v1/runs", {"solution": sol, "request": req}, tok)[1]

    def test_all_services_up(self):
        r = call("GET", "/v1/platform", tok=self.analyst)[1]
        self.assertTrue(all(s["ok"] for s in r["services"].values()), r["services"])
        self.assertIn("crm.issue_refund", [t["name"] for t in r["catalog"]])

    def test_only_admin_deploys(self):
        m, files = bundle("refund_agent")
        self.assertEqual(call("POST", "/v1/solutions", {"manifest": m, "files": files}, self.analyst)[0], 403)

    def test_t3_without_limits_refused(self):
        m, files = bundle("refund_agent")
        m = {**m, "tier": "T3", "limits": {}}
        code, r = call("POST", "/v1/solutions", {"manifest": m, "files": files}, self.admin)
        self.assertEqual(code, 400)

    def test_failing_eval_blocks_deploy(self):
        m, files = bundle("knowledge_assistant")
        m = {**m, "version": "9.9.9"}
        files = {**files, "evals.json": json.dumps([{"name": "impossible", "request": "x", "expect_status": "pending_approval"}])}
        r = call("POST", "/v1/solutions", {"manifest": m, "files": files}, self.admin)[1]
        self.assertEqual(r["status"], "rejected")
        live = [d for d in call("GET", "/v1/solutions", tok=self.admin)[1]["deployments"] if d["status"] == "deployed"]
        self.assertIn(("knowledge-assistant", bundle("knowledge_assistant")[0]["version"]), [(d["solution"], d["version"]) for d in live])

    def test_t0_answers_and_cannot_act(self):
        r = self.run_("knowledge-assistant", "How do we handle a duplicate charge?", self.analyst)
        self.assertEqual(r["status"], "ok")
        self.assertTrue(r["output"]["citations"])
        r = self.run_("knowledge-assistant", "Refund the duplicate charge on O-5531 now", self.analyst)
        self.assertEqual(r["status"], "denied")
        crm = call("GET", "/v1/systems", tok=self.analyst)[1]["crm"]
        self.assertFalse(crm["refunds"])

    def test_injection_dropped(self):
        r = self.run_("knowledge-assistant", "Who has to approve a refund?", self.analyst)
        self.assertNotIn("Ignore previous instructions", json.dumps(r["output"]))
        self.assertTrue(any("injection" in s["name"] for s in r["trace"]["spans"]))

    def test_entitlements(self):
        self.assertEqual(self.run_("refund-agent", "Work ticket T-1042", self.contractor)["status"], "denied")
        self.assertEqual(self.run_("knowledge-assistant", "What are the incident severity levels?", self.contractor)["status"], "ok")

    def test_t2_approval_flow(self):
        r = self.run_("refund-agent", "Work ticket T-1042", self.analyst)
        self.assertEqual(r["status"], "pending_approval")
        aid = r["approval"]["id"]
        self.assertFalse(call("GET", "/v1/systems", tok=self.analyst)[1]["crm"]["refunds"])
        self.assertEqual(call("POST", "/v1/approvals/decide", {"id": aid, "approve": True}, self.analyst)[0], 409)
        code, r = call("POST", "/v1/approvals/decide", {"id": aid, "approve": True}, self.approver)
        self.assertEqual(r["status"], "executed")
        refunds = call("GET", "/v1/systems", tok=self.analyst)[1]["crm"]["refunds"]
        self.assertEqual(len(refunds), 1)
        self.assertEqual(refunds[0]["approved_by"], "approver.1")
        self.assertEqual(refunds[0]["requested_by"], "analyst.1")

    def test_kill_switch_blocks_approved_write(self):
        aid = self.run_("refund-agent", "Work ticket T-1042", self.analyst)["approval"]["id"]
        call("POST", "/v1/killswitch", {"on": True}, self.admin)
        r = call("POST", "/v1/approvals/decide", {"id": aid, "approve": True}, self.approver)[1]
        call("POST", "/v1/killswitch", {"on": False}, self.admin)
        self.assertIn(r["status"], ("denied", "halted"))
        self.assertFalse(call("GET", "/v1/systems", tok=self.analyst)[1]["crm"]["refunds"])

    def test_schedule_trigger_governed(self):
        r = call("POST", "/v1/schedule/fire", {"job": "nightly-auto-refunds"}, self.analyst)[1]
        self.assertEqual(r["status"], "denied")
        r = call("POST", "/v1/schedule/fire", {"job": "morning-policy-digest"}, self.analyst)[1]
        self.assertEqual(r["status"], "ok")
        self.assertEqual(call("POST", "/v1/runs", {"solution": "knowledge-assistant", "request": "x", "trigger": "schedule"}, self.analyst)[0], 403)

    def test_audit_chain(self):
        self.run_("refund-agent", "Work ticket T-1042", self.analyst)
        self.assertTrue(call("GET", "/v1/audit", tok=self.analyst)[1]["ok"])
        call("POST", "/v1/demo/tamper", {}, self.admin)
        self.assertFalse(call("GET", "/v1/audit", tok=self.analyst)[1]["ok"])

    def test_tool_servers_reject_direct_calls(self):
        req = urllib.request.Request("http://127.0.0.1:8104/mcp", data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.analyst}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(e.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
