"""Layer 5, Knowledge & Retrieval: knowledge service (v0.2).

Pipeline: markdown docs -> one chunk per '## ' section -> embeddings from the
CAP AI gateway (/v1/embeddings, model alias cap-embed) -> vector store.
Search is hybrid: vector similarity blended with a keyword (TF-IDF) score,
so exact terms such as an order id still match.

Vector stores:
  memory    (default) in-process cosine search; no dependencies; used by tests
  pgvector  Postgres with the pgvector extension (CAP_VECTOR_STORE=pgvector,
            CAP_PG_DSN=postgresql://...); needs the psycopg package

If the gateway returns fallback (hash) embeddings while the index was built
with a real model, or the other way round, search drops to keyword-only and
says so, rather than comparing vectors from different models.
"""
import math
import os
import re
import sys
import threading
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from caplib import auth, http, otel  # noqa: E402

STOP = set("a an and are as at be by can for from has have how if in into is it its of on or our the this to was we what when which who with within do does".split())
SUFFIXES = ("ation", "ing", "als", "ers", "al", "er", "ed", "es", "s", "e")
MODEL_URL = http.env_url("CAP_MODEL_GATEWAY_URL", "http://127.0.0.1:8102")
STORE = os.environ.get("CAP_VECTOR_STORE", "memory")
W_VEC = float(os.environ.get("CAP_HYBRID_VECTOR_WEIGHT", "0.6"))


def _stem(w):
    for suf in SUFFIXES:
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[: -len(suf)]
    return w


def _tokens(text):
    return [_stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOP and len(w) > 1]


def chunk(doc_id, markdown):
    title = markdown.strip().splitlines()[0].lstrip("# ").strip()
    out = []
    for sec in re.split(r"\n(?=## )", markdown):
        lines = sec.strip().splitlines()
        if not lines or lines[0].startswith("# "):
            continue
        heading = lines[0].lstrip("# ").strip()
        out.append({"id": f"{doc_id}#{len(out)}", "doc": doc_id, "title": title, "section": heading,
                    "text": "\n".join(lines[1:]).strip()})
    return title, out


def embed(texts):
    """Embeddings via the AI gateway. Returns (vectors, backend label)."""
    r = http.call("POST", MODEL_URL + "/v1/embeddings", {"input": texts}, token=auth.service_token("knowledge"),
                  span_name="model-gateway /v1/embeddings", timeout=120)
    return [d["embedding"] for d in r["data"]], r.get("x_cap", {}).get("backend", "unknown")


# ---------------------------------------------------------------- keyword scorer (always in memory)
class Keyword:
    def __init__(self):
        self.tf, self.idf = {}, {}

    def rebuild(self, chunks):
        self.tf = {c["id"]: Counter(_tokens(c["section"] + " " + c["text"])) for c in chunks}
        n = len(self.tf)
        df = Counter(t for tf in self.tf.values() for t in set(tf))
        self.idf = {t: math.log((n + 1) / (d + 1)) + 1 for t, d in df.items()}

    def scores(self, query):
        q = Counter(_tokens(query))
        qv = {t: f * self.idf.get(t, 0) for t, f in q.items()}
        qn = math.sqrt(sum(v * v for v in qv.values())) or 1.0
        out = {}
        for cid, tf in self.tf.items():
            vec = {t: f * self.idf.get(t, 0) for t, f in tf.items()}
            n = math.sqrt(sum(v * v for v in vec.values())) or 1.0
            out[cid] = sum(qv[t] * vec.get(t, 0) for t in qv) / (qn * n)
        return out


# ---------------------------------------------------------------- vector stores
class MemoryStore:
    name = "memory"

    def __init__(self):
        self.rows = {}

    def upsert(self, doc_id, chunks, vectors, label):
        self.rows = {k: v for k, v in self.rows.items() if v["doc"] != doc_id}
        for c, v in zip(chunks, vectors):
            self.rows[c["id"]] = {**c, "vec": v, "label": label}

    def add(self, c, vec, label):
        self.rows[c["id"]] = {**c, "vec": vec, "label": label}

    def clear(self):
        self.rows = {}

    def all_chunks(self):
        return [{k: v for k, v in r.items() if k != "vec"} for r in self.rows.values()]

    def labels(self):
        return {r["label"] for r in self.rows.values()}

    def nearest(self, qvec, k):
        def cos(a, b):
            return sum(x * y for x, y in zip(a, b)) / ((math.sqrt(sum(x * x for x in a)) or 1) * (math.sqrt(sum(y * y for y in b)) or 1))
        scored = sorted(((cos(qvec, r["vec"]), cid) for cid, r in self.rows.items()), reverse=True)
        return {cid: s for s, cid in scored[:k]}


class PgVectorStore:
    """Postgres + pgvector. Vectors are passed as text literals cast to ::vector,
    so no numpy or adapter registration is needed."""
    name = "pgvector"

    def __init__(self, dsn, dim, table="cap_chunks"):
        import psycopg  # installed in the container image
        self.dim, self.t = dim, table
        for attempt in range(30):
            try:
                self.conn = psycopg.connect(dsn, autocommit=True)
                break
            except Exception as e:  # database still starting
                print(f"[cap-knowledge] waiting for Postgres: {e}", flush=True)
                time.sleep(2)
        else:
            raise RuntimeError("Postgres not reachable")
        self.lock = threading.Lock()
        with self.lock:
            self.conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            self.conn.execute(f"""CREATE TABLE IF NOT EXISTS {self.t} (
                id text PRIMARY KEY, doc text, title text, section text, text text,
                label text, embedding vector({dim}))""")
            self.conn.execute(f"CREATE INDEX IF NOT EXISTS {self.t}_hnsw ON {self.t} USING hnsw (embedding vector_cosine_ops)")

    @staticmethod
    def _lit(v):
        return "[" + ",".join(f"{x:.6f}" for x in v) + "]"

    def upsert(self, doc_id, chunks, vectors, label):
        with self.lock, self.conn.transaction():
            self.conn.execute(f"DELETE FROM {self.t} WHERE doc = %s", (doc_id,))
            for c, v in zip(chunks, vectors):
                self.conn.execute(f"INSERT INTO {self.t} (id, doc, title, section, text, label, embedding) "
                                  "VALUES (%s, %s, %s, %s, %s, %s, %s::vector)",
                                  (c["id"], c["doc"], c["title"], c["section"], c["text"], label, self._lit(v)))

    def add(self, c, vec, label):
        with self.lock:
            self.conn.execute(f"INSERT INTO {self.t} (id, doc, title, section, text, label, embedding) "
                              "VALUES (%s, %s, %s, %s, %s, %s, %s::vector) ON CONFLICT (id) DO NOTHING",
                              (c["id"], c["doc"], c["title"], c["section"], c["text"], label, self._lit(vec)))

    def clear(self):
        with self.lock:
            self.conn.execute(f"DELETE FROM {self.t}")

    def all_chunks(self):
        with self.lock:
            rows = self.conn.execute(f"SELECT id, doc, title, section, text, label FROM {self.t}").fetchall()
        return [dict(zip(("id", "doc", "title", "section", "text", "label"), r)) for r in rows]

    def labels(self):
        with self.lock:
            return {r[0] for r in self.conn.execute(f"SELECT DISTINCT label FROM {self.t}").fetchall()}

    def nearest(self, qvec, k):
        lit = self._lit(qvec)
        with self.lock:
            rows = self.conn.execute(f"SELECT id, 1 - (embedding <=> %s::vector) AS score FROM {self.t} "
                                     "ORDER BY embedding <=> %s::vector LIMIT %s", (lit, lit, k)).fetchall()
        return {r[0]: float(r[1]) for r in rows}


# ---------------------------------------------------------------- index
class Index:
    def __init__(self, store):
        self.store, self.kw, self.lock = store, Keyword(), threading.Lock()
        self.chunks, self.docs = {}, {}
        self.reindexing = False
        self._refresh()

    def _reindex_bg(self):
        try:
            print(f"[cap-knowledge] re-embedding with the real model: {load_dir(DOCS_DIR, self)}", flush=True)
        finally:
            self.reindexing = False

    def _refresh(self):
        rows = self.store.all_chunks()
        self.chunks = {c["id"]: c for c in rows}
        self.docs = {}
        for c in rows:
            self.docs.setdefault(c["doc"], {"title": c["title"], "chunks": 0})["chunks"] += 1
        self.kw.rebuild(rows)

    def ingest(self, doc_id, markdown):
        title, chunks = chunk(doc_id, markdown)
        with otel.span("knowledge.ingest", **{"cap.doc": doc_id, "cap.chunks": len(chunks)}):
            vecs, label = embed([c["section"] + "\n" + c["text"] for c in chunks])
            with self.lock:
                self.store.upsert(doc_id, chunks, vecs, label)
                self._refresh()
        return len(chunks), label

    def add_item(self, c):
        vecs, label = embed([c["section"] + "\n" + c["text"]])
        with self.lock:
            self.store.add(c, vecs[0], label)
            self._refresh()
        return label

    def clear(self):
        with self.lock:
            self.store.clear()
            self._refresh()

    def search(self, query, k=3, scope=None):
        kw = self.kw.scores(query)
        vecs, qlabel = embed([query])
        labels = self.store.labels()
        mode = "hybrid" if labels == {qlabel} else "keyword-only"
        if mode == "keyword-only" and qlabel != "scripted:hash" and labels == {"scripted:hash"} and not self.reindexing:
            # The index was built while the real embedding model was unavailable; rebuild it in the background.
            self.reindexing = True
            threading.Thread(target=self._reindex_bg, daemon=True).start()
        vs = self.store.nearest(vecs[0], max(k * 3, 10)) if mode == "hybrid" else {}
        w = W_VEC if mode == "hybrid" else 0.0
        scored = []
        for cid, c in self.chunks.items():
            if scope is not None and c["doc"] != scope:
                continue
            s = w * max(vs.get(cid, 0.0), 0.0) + (1 - w) * kw.get(cid, 0.0)
            scored.append((s, c))
        scored.sort(key=lambda x: -x[0])
        scored = [(s, c) for s, c in scored if s >= 0.05]
        if scored:
            scored = [(s, c) for s, c in scored if s >= 0.5 * scored[0][0]]
        hits = [{"doc": c["doc"], "title": c["title"], "section": c["section"], "text": c["text"], "score": round(s, 3),
                 "vector": round(vs.get(c["id"], 0.0), 3), "keyword": round(kw.get(c["id"], 0.0), 3)} for s, c in scored[:k]]
        return hits, {"mode": mode, "store": self.store.name, "query_embedding": qlabel, "index_embedding": sorted(labels)}


INDEX = None
MEMORY = {}  # "live" and "sandbox" long-term memory indexes, one item per remembered outcome


def memory_add(req):
    auth.require(req, roles=["service"])
    import time
    import uuid
    b = req.json or {}
    idx = MEMORY["sandbox" if b.get("sandbox") else "live"]
    item = {"id": "mem-" + uuid.uuid4().hex[:10], "doc": b["scope"], "title": b["scope"],
            "section": b.get("tags") or "outcome", "text": b["text"], "created": time.time()}
    with otel.span("memory.add", **{"cap.scope": b["scope"]}):
        label = idx.add_item(item)
    return {"id": item["id"], "embedding": label}


def memory_search(req):
    auth.require(req, roles=["service"])
    b = req.json or {}
    idx = MEMORY["sandbox" if b.get("sandbox") else "live"]
    hits, info = idx.search(b.get("query", ""), int(b.get("k", 3)), scope=b.get("scope"))
    return {"hits": hits, "retrieval": info}


def memory_reset(req):
    auth.require(req, roles=["service", "platform-admin"])
    which = (req.json or {}).get("which", "all")
    for name, idx in MEMORY.items():
        if which in ("all", name):
            idx.clear()
    return {"reset": which}


def search(req):
    auth.require(req)
    b = req.json or {}
    with otel.span("knowledge.search", **{"cap.query": b.get("query", "")[:200]}) as s:
        hits, info = INDEX.search(b.get("query", ""), int(b.get("k", 3)))
        s["attrs"].update({"cap.hits": len(hits), "cap.mode": info["mode"], "cap.store": info["store"]})
    return {"hits": hits, "retrieval": info}


def ingest(req):
    auth.require(req, roles=["platform-admin", "service"])
    b = req.json or {}
    n, label = INDEX.ingest(b["doc_id"], b["markdown"])
    return {"doc_id": b["doc_id"], "chunks": n, "embedding": label}


def reindex(req):
    auth.require(req, roles=["platform-admin", "service"])
    return load_dir(DOCS_DIR)


DOCS_DIR = os.environ.get("CAP_DOCS_DIR", str(Path(__file__).resolve().parents[2] / "data" / "docs"))


def load_dir(path, idx=None):
    idx = idx or INDEX
    out = {}
    for p in sorted(Path(path).glob("*.md")):
        for attempt in range(30):  # the AI gateway may still be starting
            try:
                out[p.stem] = idx.ingest(p.stem, p.read_text())
                break
            except http.HTTPError as e:
                print(f"[cap-knowledge] waiting for AI gateway: {e.message}", flush=True)
                time.sleep(1)
    return {"indexed": out}


def make_store(table="cap_chunks"):
    if STORE == "pgvector":
        return PgVectorStore(os.environ["CAP_PG_DSN"], int(os.environ.get("CAP_EMBED_DIM", "768")), table)
    return MemoryStore()


if __name__ == "__main__":
    otel.set_service("cap-knowledge")
    INDEX = Index(make_store())
    MEMORY["live"] = Index(make_store("cap_memory"))
    MEMORY["sandbox"] = Index(MemoryStore())  # eval runs never touch live memory
    threading.Thread(target=lambda: print(f"[cap-knowledge] {load_dir(DOCS_DIR)}", flush=True), daemon=True).start()
    http.serve("cap-knowledge", int(os.environ.get("PORT", 8103)), {
        ("POST", "/v1/search"): search,
        ("POST", "/v1/ingest"): ingest,
        ("POST", "/v1/reindex"): reindex,
        ("POST", "/v1/memory"): memory_add,
        ("POST", "/v1/memory/search"): memory_search,
        ("POST", "/v1/memory/reset"): memory_reset,
        ("GET", "/v1/docs"): lambda r: INDEX.docs,
        ("GET", "/health"): lambda r: {"status": "ok", "service": "knowledge", "store": INDEX.store.name,
                                       "docs": len(INDEX.docs), "chunks": len(INDEX.chunks)},
    })
