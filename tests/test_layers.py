"""Layer tests that don't need the whole platform:
- AI gateway forwarding to an OpenAI-compatible upstream (stand-in for LiteLLM), and falling back
- knowledge index: hybrid ranking, and keyword-only when embedding models don't match

    python -m unittest tests.test_layers -v
"""
import json
import urllib.error
import os
import subprocess
import sys
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from caplib import token  # noqa: E402
from services.knowledge import server as ks  # noqa: E402


class FakeLiteLLM(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.headers.get("Authorization") == "Bearer test-master"
        if self.path == "/v1/chat/completions":
            out = {"model": "provider/" + b["model"], "choices": [{"message": {"content": "upstream answer"}}],
                   "usage": {"prompt_tokens": 11, "completion_tokens": 7}}
        else:
            out = {"data": [{"index": i, "embedding": [0.5] * 768} for i, _ in enumerate(b["input"])]}
        d = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(d)))
        self.end_headers()
        self.wfile.write(d)


def post(url, body, tok):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": "Bearer " + tok})
    return json.loads(urllib.request.urlopen(req, timeout=10).read())


class GatewayUpstream(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = ThreadingHTTPServer(("127.0.0.1", 8299), FakeLiteLLM)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        env = {**os.environ, "PORT": "8298", "CAP_LLM_UPSTREAM": "http://127.0.0.1:8299", "CAP_LLM_UPSTREAM_KEY": "test-master",
               "CAP_MODEL_SMALL": "litellm:cap-small", "CAP_MODEL_EMBED": "litellm:cap-embed"}
        cls.gw = subprocess.Popen([sys.executable, str(ROOT / "services/model_gateway/server.py")], env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.0)
        cls.tok = token.issue({"sub": "test", "role": "service"})

    @classmethod
    def tearDownClass(cls):
        cls.gw.terminate()
        cls.up.shutdown()

    def test_chat_goes_upstream(self):
        r = post("http://127.0.0.1:8298/v1/chat/completions", {"model": "cap-small", "messages": [{"role": "user", "content": "hi"}]}, self.tok)
        self.assertEqual(r["choices"][0]["message"]["content"], "upstream answer")
        self.assertEqual(r["x_cap"]["backend"], "litellm")
        self.assertFalse(r["x_cap"]["fallback"])
        self.assertEqual(r["usage"]["total_tokens"], 18)

    def test_embeddings_go_upstream(self):
        r = post("http://127.0.0.1:8298/v1/embeddings", {"input": ["a", "b"]}, self.tok)
        self.assertEqual(len(r["data"]), 2)
        self.assertEqual(r["x_cap"]["backend"], "upstream:cap-embed")

    def test_unknown_alias_refused(self):
        with self.assertRaises(urllib.error.HTTPError):
            post("http://127.0.0.1:8298/v1/chat/completions", {"model": "gpt-anything", "messages": []}, self.tok)


class KnowledgeIndex(unittest.TestCase):
    def setUp(self):
        self.orig = ks.embed
        from services.model_gateway.server import hash_embed
        self.hash_embed = hash_embed
        ks.embed = lambda texts: ([hash_embed(t) for t in texts], "scripted:hash")
        self.idx = ks.Index(ks.MemoryStore())
        for p in sorted((ROOT / "data" / "docs").glob("*.md")):
            self.idx.ingest(p.stem, p.read_text())

    def tearDown(self):
        ks.embed = self.orig

    def test_hybrid_finds_section(self):
        hits, info = self.idx.search("How do we handle a duplicate charge?")
        self.assertEqual(info["mode"], "hybrid")
        self.assertEqual(hits[0]["section"], "Duplicate charges")
        self.assertGreater(hits[0]["vector"], 0)

    def test_keyword_only_when_embedding_models_differ(self):
        ks.embed = lambda texts: ([self.hash_embed(t) for t in texts], "upstream:cap-embed")
        hits, info = self.idx.search("What are the incident severity levels?")
        self.assertEqual(info["mode"], "keyword-only")
        self.assertEqual(hits[0]["section"], "Severity levels")


if __name__ == "__main__":
    unittest.main()
