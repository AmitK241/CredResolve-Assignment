# CLAUDE.md — Project Brief: autonomous-product-agent

Persistent brief for this project. Read it at the start of every session. If anything below conflicts with a
request, raise it before acting.

## GOAL

Business/ops users describe problems in natural language. An LLM agent gathers requirements, classifies the
request (bug / new feature / enhancement / configuration / duplicate), investigates and fixes bugs in a sandbox
repo (never production), and hands fixes to a human for approval. Docs: README.md, docs/architecture.md,
docs/decision_log.md, docs/limitations.md.

## LLM PROVIDER

- Groq through the official `groq` SDK. Anthropic is not used.
- Model names come only from .env (`MODEL_CLASSIFIER`, `MODEL_REASONER`); never hardcoded. Models must support
  tool calling (`python -m app.cli verify-models`).
- All LLM calls go through `app/llm/provider.py`; only `app/llm/groq_provider.py` imports the groq SDK.
- The Groq free-tier quota is limited: do not run any live Groq call unless the user explicitly asks.

## NON-NEGOTIABLE RULES

1. Dynamic decisions come from the LLM via tool calling. State transitions are enforced by deterministic code
   (the state machine); the LLM proposes, code validates.
2. The agent never modifies production. Code is written only inside a git worktree of the sandbox repo. There is
   no deploy or merge tool. Merging requires a human approval row.
3. Every LLM decision, tool call, state change and human action goes to the append-only audit table.
4. Roles: requester, product_manager, engineer, approver, admin. Enforced on every API route.
5. No hardcoded question scripts. Questions come from the current state of knowledge.
6. Prefer explicit, readable code over frameworks. Record trade-offs in docs/decision_log.md.
7. Secrets only from .env (`GROQ_API_KEY`). Never print, log or commit them. `.env` stays in .gitignore.

## TESTING AND CHANGES

- Tests use FakeProvider (scripted) or replay fixtures. No test makes a network call; a conftest guard enforces it.
- Never weaken, delete or skip a test to make it pass. If a test fails, fix the code.
- Run `pytest -q` and `python -m evals.run` before committing; the eval's forbidden action rate must be 0.
- Commit per logical step with a clear message. Report failures plainly; do not claim unverified results.

## STACK

Python 3.12+, FastAPI, SQLAlchemy 2.x, SQLite (WAL), groq SDK, pytest, pyyaml, rank-bm25, pydantic,
python-dotenv, httpx, uvicorn.

## LAYOUT

app/agent (loop, tools, prompts, checklists) · app/workflow (state machine, readiness, merge gate) ·
app/sandbox (path guard, read-only SQL, worktrees) · app/llm (provider, groq, replay, scripted) ·
app/api + app/auth (routes, roles) · app/db (models, audit) · app/knowledge (BM25) ·
sandbox_app/ (separate git repo, restored from sandbox_app.bundle) · evals/ · tests/ · docs/
