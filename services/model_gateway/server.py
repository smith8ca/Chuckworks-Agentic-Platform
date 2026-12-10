"""Layer 6, Model Layer: the CAP AI gateway (v0.2).

v0.2: when CAP_LLM_UPSTREAM is set (for example http://litellm:4000), every
call is forwarded to an OpenAI-compatible provider gateway such as the LiteLLM
proxy, which holds the provider routes (Anthropic, Ollama, ...). This service
stays in front as CAP's own policy point: caller identity, task metadata,
illustrative cost attribution, tracing and the scripted fallback.
Without an upstream it calls backends directly, as in v0.1.


Exposes an OpenAI-style POST /v1/chat/completions so it can later be swapped
for a gateway proxy such as LiteLLM, or the enterprise AI gateway, without
changing callers. Callers ask for a model alias; the gateway routes it:

    CAP_MODEL_SMALL=ollama:<model>        e.g. ollama:llama3.2:3b
    CAP_MODEL_LARGE=anthropic:<model id>  set to a model id your key can use
    (either can be scripted:default, the offline deterministic backend)

Backends: anthropic (Messages API over HTTPS), ollama (local /api/chat),
scripted (templates filled from the caller's context, no network).
Verify the Anthropic and Ollama request shapes against current docs if a call fails.
"""
import json
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from caplib import auth, http, otel  # noqa: E402

UPSTREAM = os.environ.get("CAP_LLM_UPSTREAM", "").rstrip("/")
UPSTREAM_KEY = os.environ.get("CAP_LLM_UPSTREAM_KEY", os.environ.get("LITELLM_MASTER_KEY", ""))
EMBED_DIM = int(os.environ.get("CAP_EMBED_DIM", "768"))
EMBED_ROUTE = os.environ.get("CAP_MODEL_EMBED", "scripted:hash")
ROUTES = {
    "cap-small": os.environ.get("CAP_MODEL_SMALL", "scripted:default"),
    "cap-large": os.environ.get("CAP_MODEL_LARGE", "scripted:default"),
}
# Illustrative per-1K-token rates for showback. NOT real pricing; set your own.
RATES = {"cap-small": (0.0003, 0.0015), "cap-large": (0.003, 0.015)}
FALLBACK = os.environ.get("CAP_MODEL_FALLBACK", "scripted") == "scripted"
OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")


def est(text):
    return max(1, len(text) // 4)


# ---------------------------------------------------------------- backends
def _post(url, body, headers, timeout=120):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def call_anthropic(model, system, user, max_tokens):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set")
    r = _post("https://api.anthropic.com/v1/messages",
              {"model": model, "max_tokens": max_tokens, "system": system, "messages": [{"role": "user", "content": user}]},
              {"x-api-key": key, "anthropic-version": "2023-06-01"})
    text = "".join(b.get("text", "") for b in r.get("content", []) if b.get("type") == "text")
    u = r.get("usage", {})
    return text, u.get("input_tokens", est(user)), u.get("output_tokens", est(text))


def call_ollama(model, system, user, max_tokens):
    r = _post(OLLAMA + "/api/chat", {"model": model, "stream": False, "options": {"num_predict": max_tokens},
                                     "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
    text = r.get("message", {}).get("content", "")
    return text, r.get("prompt_eval_count", est(user)), r.get("eval_count", est(text))


def call_scripted(model, system, user, max_tokens, task=None, ctx=None):
    ctx = ctx or {}
    if task == "answer_with_citations":
        hits = ctx.get("hits", [])
        if not hits:
            text = "I couldn't find this in the approved documents, so I can't answer it."
        else:
            s = [x.strip() for x in hits[0]["text"].replace("\n", " ").split(". ") if x.strip()]
            text = ". ".join(s[:3]).rstrip(".") + ". [1]"
            if len(hits) > 1:
                text += "\n\nRelated: " + hits[1]["text"].replace("\n", " ").split(". ")[0].rstrip(".") + ". [2]"
    elif task == "refund_rationale":
        text = (f"Customer {ctx.get('customer')} was charged {ctx.get('count')} times for order {ctx.get('order')} "
                f"(${ctx.get('amount'):,.2f} each, same day, same method). Policy says to refund each duplicate in full "
                f"to the original payment method. Proposed: refund payment {ctx.get('payment')} for ${ctx.get('amount'):,.2f}.")
    else:
        text = "(scripted backend has no template for this task)"
    return text, est(system + user), est(text)


BACKENDS = {"anthropic": call_anthropic, "ollama": call_ollama, "scripted": call_scripted}


def call_upstream(alias, system, user, max_tokens):
    """Forward to an OpenAI-compatible gateway (LiteLLM proxy). The alias is the upstream model_name."""
    r = _post(UPSTREAM + "/v1/chat/completions",
              {"model": alias, "max_tokens": max_tokens,
               "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]},
              {"Authorization": f"Bearer {UPSTREAM_KEY}"} if UPSTREAM_KEY else {})
    text = r["choices"][0]["message"]["content"] or ""
    u = r.get("usage") or {}
    return text, u.get("prompt_tokens", est(user)), u.get("completion_tokens", est(text)), r.get("model", alias)


# ---------------------------------------------------------------- embeddings
def hash_embed(text, dim=None):
    """Deterministic offline embedding: hashed bag of word stems, L2-normalised.
    Good enough to exercise the vector path; not semantically meaningful like a real model."""
    import hashlib
    import math
    import re
    dim = dim or EMBED_DIM
    v = [0.0] * dim
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        w = w[:6]
        h = int(hashlib.sha1(w.encode()).hexdigest(), 16)
        v[h % dim] += 1.0 if (h >> 8) % 2 else -1.0
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def embed(inputs):
    """Returns (vectors, backend_label, fallback)."""
    backend, _, model = EMBED_ROUTE.partition(":")
    try:
        if UPSTREAM and backend != "scripted":
            r = _post(UPSTREAM + "/v1/embeddings", {"model": "cap-embed", "input": inputs},
                      {"Authorization": f"Bearer {UPSTREAM_KEY}"} if UPSTREAM_KEY else {})
            return [d["embedding"] for d in sorted(r["data"], key=lambda d: d["index"])], "upstream:cap-embed", False
        if backend == "ollama":
            r = _post(OLLAMA + "/api/embed", {"model": model, "input": inputs})
            return r["embeddings"], f"ollama:{model}", False
    except Exception as e:
        if not FALLBACK:
            raise http.HTTPError(502, f"embedding call failed: {e}")
        return [hash_embed(t) for t in inputs], "scripted:hash", True
    return [hash_embed(t) for t in inputs], "scripted:hash", False


def embeddings(req):
    auth.require(req)
    b = req.json or {}
    inputs = b.get("input", [])
    if isinstance(inputs, str):
        inputs = [inputs]
    with otel.span("embeddings", **{"cap.inputs": len(inputs)}) as s:
        vecs, label, fb = embed(inputs)
        s["attrs"].update({"cap.backend": label, "cap.fallback": fb, "cap.dim": len(vecs[0]) if vecs else 0})
    return {"object": "list", "model": "cap-embed",
            "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vecs)],
            "usage": {"prompt_tokens": sum(est(t) for t in inputs), "total_tokens": sum(est(t) for t in inputs)},
            "x_cap": {"backend": label, "fallback": fb, "dim": len(vecs[0]) if vecs else 0}}


# ---------------------------------------------------------------- API
def completions(req):
    claims = auth.require(req)
    b = req.json or {}
    alias = b.get("model", "cap-small")
    if alias not in ROUTES:
        raise http.HTTPError(400, f"unknown model alias {alias}; use one of {list(ROUTES)}")
    backend, _, model = ROUTES[alias].partition(":")
    msgs = b.get("messages", [])
    system = "\n".join(m["content"] for m in msgs if m["role"] == "system")
    user = "\n".join(m["content"] for m in msgs if m["role"] != "system")
    meta = b.get("metadata") or {}
    max_tokens = int(b.get("max_tokens", 800))
    fallback = False
    with otel.span(f"model {alias} -> {backend}", **{"gen_ai.request.model": model, "gen_ai.system": backend,
                                                    "cap.caller": claims.get("sub")}) as s:
        try:
            if backend == "scripted":
                text, tin, tout = call_scripted(model, system, user, max_tokens, meta.get("task"), meta.get("context"))
            elif UPSTREAM:
                text, tin, tout, model = call_upstream(alias, system, user, max_tokens)
                backend = "litellm"
            else:
                text, tin, tout = BACKENDS[backend](model, system, user, max_tokens)
        except Exception as e:
            if not FALLBACK:
                raise http.HTTPError(502, f"{backend} call failed: {e}")
            s["attrs"]["cap.fallback_reason"] = str(e)[:200]
            text, tin, tout = call_scripted(model, system, user, max_tokens, meta.get("task"), meta.get("context"))
            backend, fallback = "scripted", True
        rin, rout = RATES[alias]
        cost = tin / 1000 * rin + tout / 1000 * rout
        s["attrs"].update({"gen_ai.usage.input_tokens": tin, "gen_ai.usage.output_tokens": tout, "cap.illustrative_cost": round(cost, 6)})
    return {
        "id": "cap-" + otel.current_trace_id() if otel.current_trace_id() else "cap",
        "object": "chat.completion", "model": alias,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": tin, "completion_tokens": tout, "total_tokens": tin + tout},
        "x_cap": {"backend": backend, "backend_model": model if not fallback else "scripted", "fallback": fallback,
                  "illustrative_cost": round(cost, 6)},
    }


def models(req):
    return {"object": "list", "data": [{"id": a, "route": r} for a, r in ROUTES.items()]}


if __name__ == "__main__":
    print(f"[cap-model-gateway] routes: {ROUTES} upstream: {UPSTREAM or 'none'} embed: {EMBED_ROUTE}", flush=True)
    http.serve("cap-model-gateway", int(os.environ.get("PORT", 8102)), {
        ("POST", "/v1/chat/completions"): completions,
        ("GET", "/v1/models"): models,
        ("POST", "/v1/embeddings"): embeddings,
        ("GET", "/health"): lambda r: {"status": "ok", "service": "model-gateway", "routes": ROUTES,
                                     "upstream": UPSTREAM or None, "embed": EMBED_ROUTE},
    })
