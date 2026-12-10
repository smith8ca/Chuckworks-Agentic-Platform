# Chuckworks Agentic Platform: mini platform v0.2

A miniature, runnable version of the CAP reference architecture. Every layer runs as a
service talking over the network. Solutions are deployed onto it with `cap deploy`; the
platform supplies identity, routing, retrieval, model access, the tool gateway, policy,
approvals, audit and tracing.

v0.2 deepens three layers with real infrastructure:

- **Model layer:** the CAP AI gateway now sits in front of a **LiteLLM** proxy, which routes
  `cap-small` to a local **Ollama** model, `cap-large` to **Anthropic**, and `cap-embed` to an
  Ollama embedding model.
- **Tools layer:** the tool servers run on the **official MCP Python SDK (v2)** over Streamable
  HTTP with token verification. The tool gateway speaks the Streamable HTTP transport
  (sessions, SSE, protocol-version header).
- **Knowledge layer:** documents are embedded through the AI gateway and stored in
  **Postgres + pgvector**; search blends vector and keyword scores.

Architecture diagrams (open in a browser): [at a glance](docs/architecture/at-a-glance.html), the agent loop with governance at every step, and [detailed](docs/architecture/detailed.html), every layer and component (hover or tap for details).

All data is synthetic. Companies, orders, payments, tickets and policy documents are invented.

## Run it

Needs Docker with Compose. The first start downloads two local models (about 2-3 GB).

```bash
cp .env.example .env              # add ANTHROPIC_API_KEY for the large model (optional)
docker compose up --build         # console http://localhost:8100 · traces http://localhost:16686
```

Watch `docker compose logs -f ollama-pull` until both models are pulled. Then, in a second
terminal (Python 3.10+, no packages):

```bash
export CAP_PASSWORD=demo
python cli/cap.py login admin.1
python cli/cap.py status
python cli/cap.py reindex         # re-embed documents with the real embedding model
python cli/cap.py deploy solutions/knowledge_assistant
python cli/cap.py deploy solutions/refund_agent
```

The knowledge service also re-embeds by itself the first time it sees the real embedding
model working, so `reindex` is a shortcut, not a requirement.

**Offline mode** (no model downloads, no keys): in `.env` set `CAP_MODEL_SMALL=scripted:default`,
`CAP_MODEL_LARGE=scripted:default`, `CAP_MODEL_EMBED=scripted:hash`, and start without the
model containers: `docker compose up --build identity model-gateway knowledge postgres mcp-crm mcp-tickets scheduler control-plane jaeger litellm`.
Without Docker at all: `python dev.py` runs everything as local processes with dependency-free
stand-ins (in-memory vectors, stdlib MCP servers, scripted models).

## Demo script

1. **The platform is up.** Console, left panel: CAP services plus LiteLLM. `cap status` shows the same.
2. **Deploy.** `cap deploy` validates the manifest, discovers tools over MCP (`tools/list`) and
   checks each declared tool exists, stages the code, runs the solution's evals against sandbox
   data, and only then goes live. A failing eval rejects the release; the previous one stays live.
3. **T0 knowledge assistant.** "How do we handle a duplicate charge?": an answer with citations.
   The timeline shows the retrieval mode (hybrid · pgvector · embedding model) and which model
   answered. "Who has to approve a refund?": a planted prompt injection is dropped at retrieval.
   "Ask it to issue a refund": blocked, with every failed policy check listed.
4. **T2 refund agent.** "Work ticket T-1042": reads the ticket over MCP, finds the duplicate charge
   in the CRM, drafts the rationale with the large model, and proposes a refund. Nothing moves.
   "Approve as requester" is blocked by maker-checker; "Approve as approver.1" executes it.
5. **Self-starting agents are governed.** "nightly-auto-refunds" is refused: the refund agent may
   only be started by a person.
6. **One request, many services.** The trace link under a result opens one trace crossing the
   control plane, identity, knowledge, AI gateway and MCP tool servers.
7. **Trust.** Kill switch halts every write, even an approved one. "Tamper with a record" breaks
   the audit hash chain visibly.

## Services and layers

| Layer | v0.2 component | Port | Next step | AWS option |
| --- | --- | --- | --- | --- |
| 1. Users & Triggers | Console, `cap` CLI, scheduler service | 8106 | Event triggers, chat surface | EventBridge Scheduler |
| 2. Experience & Access | Identity service issuing signed tokens, verified by every service | 8101 | OIDC provider (Keycloak), API gateway | AgentCore Identity, API Gateway |
| 3. Agent Solutions | Manifest, `cap deploy`, eval gate, versioned registry | (control plane) | Packaging, promotion between environments | |
| 4. Agent Orchestration | Router, harness, durable approval wait and resume | 8100 | Isolated runtime per solution, workflow engine, planner/supervisor, memory | AgentCore Runtime, Step Functions |
| 5. Knowledge & Retrieval | **Knowledge service + Postgres/pgvector, embeddings via the AI gateway, hybrid ranking** | 8103 | Reranker, ingestion pipeline with access controls | Bedrock Knowledge Bases |
| 6. Model Layer | **CAP AI gateway → LiteLLM → Ollama / Anthropic** | 8102 | Semantic cache, budgets per solution | Amazon Bedrock |
| 7. Tools & Action | **Tool gateway (Streamable HTTP client) → MCP SDK tool servers** | 8104, 8105 | Standalone MCP gateway, more systems | AgentCore Gateway |
| 8. Data & Systems | Mock CRM and ticketing (SQLite with sandbox copies) | (tool servers) | Real system APIs | |
| Security rail | Tier, tool-call and trigger policy, maker-checker, guardrails, kill switch, hash-chained audit | (control plane) | Cedar policies, managed guardrails | AgentCore Policy, Bedrock Guardrails |
| Observability rail | Trace context + OTLP from every service, eval gate, tokens and cost per run | 16686 | OpenTelemetry SDK, dashboards, evals in CI | AgentCore Observability, CloudWatch |
| Runtime | Docker Compose | | Infrastructure as code | AWS accounts, ECS or AgentCore |

How the layers stay swappable: callers only ever see CAP's own interfaces. Solutions ask for
`cap-small` / `cap-large`, never a provider model; tools are found over MCP plus CAP policy
metadata (`GET /cap/tools`); the knowledge service hides which vector store it uses.

## Changing models

Edit `litellm/config.yaml` (which provider and model each alias maps to) and restart `litellm`.
Use an Anthropic model id your key can access, and check that the pinned LiteLLM version
supports it. Every response records which backend answered; if a call fails the gateway falls
back to scripted responses (unless `CAP_MODEL_FALLBACK=off`) and the trace shows it. Real models
phrase answers differently from the scripted backend; the evals check structure and policy
outcomes, so they should still pass, but review them after switching.

## What was and wasn't tested

Tested where this was built (19 tests, `python -m unittest discover -s tests`):
- the whole platform end to end as local processes: deploy, eval gate, policy, approvals, maker-checker, kill switch, schedule governance, audit tamper detection
- the AI gateway forwarding chat and embeddings to an OpenAI-compatible upstream (a stand-in for LiteLLM), and falling back when it's down
- the MCP client against a strict fake Streamable HTTP server: sessions, SSE responses, protocol header, expired-session recovery
- hybrid retrieval, and dropping to keyword-only when embedding models don't match

Not run where this was built (no Docker there). Check these on first start:
- the containers themselves, the LiteLLM image and config, Ollama model pulls
- the pgvector SQL against a real Postgres
- the MCP SDK v2 hosting code (`caplib/mcp_sdk.py`): written to the SDK docs, but SDK details
  (auth settings, `Context.headers`, transport security) can shift between versions.
  If `mcp-crm` or `mcp-tickets` won't start, switch their `command` to `services/<name>/server.py`
  (the dependency-free servers speak the same protocol) and tell me the error.
- Jaeger's image tag and OTLP port

## Honest limits

- Solution code runs inside the control-plane process; isolation comes with layer 4.
- Tokens are HS256 with a shared secret; demo users and passwords are test values.
- Inside the compose network the MCP servers' DNS-rebinding check is off (ports aren't published;
  every call needs a CAP service token).
- Costs use illustrative per-token rates, not real pricing.
- Tiers T0 to T3 are a CAP proposal, not a published standard.

## Adding a solution

A folder with `manifest.json`, `agent.py` (`run(ctx, request)`) and `evals.json`. The agent can
only use `ctx.retrieve`, `ctx.llm`, `ctx.tool`, `ctx.propose` and `ctx.log`. Then `cap deploy <folder>`.
