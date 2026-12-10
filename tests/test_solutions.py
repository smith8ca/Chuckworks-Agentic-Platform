"""Solution tests that run agent code against a fake context, without the platform:
- the knowledge assistant gives the model the earlier question on a follow-up

    python -m unittest tests.test_solutions -v
"""
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(solution):
    spec = importlib.util.spec_from_file_location(f"test_{solution}_agent", ROOT / "solutions" / solution / "agent.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeContext:
    """Records what the agent sends to retrieval and to the model."""

    def __init__(self, session=None):
        self.session = session or []
        self.queries, self.prompts, self.logs = [], [], []

    def retrieve(self, query, k=3):
        self.queries.append(query)
        return [{"title": "Refund Policy", "section": "Approval", "text": "A named approver signs off each refund."}]

    def llm(self, task, system, prompt, context=None, size="small"):
        self.prompts.append(prompt)
        return "A named approver. [1]"

    def log(self, msg, kind="info"):
        self.logs.append(msg)

    def tool(self, name, **args):
        raise AssertionError(f"unexpected tool call {name}")


class KnowledgeAssistant(unittest.TestCase):
    agent = load("knowledge_assistant")

    def test_follow_up_prompt_carries_earlier_question(self):
        ctx = FakeContext(session=[{"request": "How do we handle a duplicate charge?"}])
        self.agent.run(ctx, "And who approves it?")
        self.assertIn("How do we handle a duplicate charge?", ctx.queries[0])
        self.assertIn("Earlier question: How do we handle a duplicate charge?", ctx.prompts[0])
        self.assertIn("Follow-up question: And who approves it?", ctx.prompts[0])

    def test_first_question_prompt_unchanged(self):
        ctx = FakeContext()
        self.agent.run(ctx, "How do we handle a duplicate charge?")
        self.assertTrue(ctx.prompts[0].startswith("Question: How do we handle a duplicate charge?\n"))
        self.assertNotIn("Earlier question", ctx.prompts[0])

    def test_long_question_in_a_session_is_not_a_follow_up(self):
        ctx = FakeContext(session=[{"request": "How do we handle a duplicate charge?"}])
        self.agent.run(ctx, "What evidence does the incident runbook require before we escalate an outage?")
        self.assertNotIn("Earlier question", ctx.prompts[0])


if __name__ == "__main__":
    unittest.main()
