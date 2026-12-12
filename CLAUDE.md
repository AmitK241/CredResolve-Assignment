# CLAUDE.md — Project Brief: autonomous-product-agent

This file is the persistent brief for this project. Read it at the start of every session.
It overrides defaults. If anything below conflicts with a request, raise it before acting.

## PROJECT GOAL

A platform where business/ops users describe problems in natural language. An LLM agent
gathers requirements, classifies the request (bug / new feature / enhancement / configuration issue /
duplicate), investigates and fixes bugs in a sandbox repo (never production), turns product requirements
into PRDs with human approval, and follows up until closure.

## LLM PROVIDER

Groq, through the official `groq` Python SDK. Anthropic is NOT used.

- Models are read from .env only: `MODEL_CLASSIFIER` and `MODEL_REASONER`. Never hardcode a model name in code.
- The Groq model(s) used must support tool calling. Verify this before using a model.
- All LLM calls go through `app/llm/provider.py` (the `LLMProvider` interface) and `app/llm/groq_provider.py`.
  No other file imports the groq SDK.

## NON-NEGOTIABLE RULES

1. Dynamic decisions come from the LLM via tool calling. State transitions are enforced by deterministic
   code (a state machine). The LLM proposes transitions; code validates them.
2. The agent can never modify production. Code-writing tools only run inside a git worktree of the
   sandbox repo. There is no deploy tool. Merging requires a human approval record.
3. Every LLM decision, tool call, state change and human action is written to an append-only audit table
   with timestamp, actor, input, output, provider, model, tokens and latency.
4. Roles: `requester`, `product_manager`, `engineer`, `approver`, `admin`. Enforce on every API route.
5. No hardcoded question scripts. Follow-up questions come from the current state of knowledge.
6. Prefer explicit, readable code over frameworks. Record trade-offs in `docs/decision_log.md`.
7. Secrets only from .env (`GROQ_API_KEY`). Never print, log or commit them. `.env` is in `.gitignore`.

## PHASE GATE RULE (applies to every phase)

A phase is complete only when ALL of its tests pass, its verification steps have been run and their
output shown, and its commit is made. Do NOT start the next phase until the current phase passes.
If a test fails, fix the code and re-run until it passes. Do not skip, delete, or weaken a test to make
it pass. If you cannot make a phase pass, stop and report exactly which test fails and why.

## STACK

Python 3.12 (`requires-python >= 3.12`), FastAPI, SQLAlchemy 2.x, SQLite (`DATABASE_URL` in .env),
groq SDK, pytest, pyyaml, rank-bm25, apscheduler, pydantic, python-dotenv, httpx.
(uvicorn is added only to serve the FastAPI app; see decision log D-002.)

## PROJECT LAYOUT

```
app/
  api/        FastAPI routers; every route declares the roles allowed to call it
  auth/       role model and the dependency that enforces it
  agent/      agent loop, tool registry (tools.py), prompts/, checklists.yaml
  workflow/   deterministic state machine: states, allowed transitions, validation
  db/         SQLAlchemy models, session, append-only audit log
  knowledge/  retrieval over past tickets, PRDs, docs, business rules (BM25)
  sandbox/    git-worktree management for the sandbox repo (the only place code is written)
  followup/   scheduler jobs for follow-ups, reminders, closure checks
  llm/        provider.py (LLMProvider interface), groq_provider.py (only groq SDK importer)
docs/         decision_log.md and design documentation
evals/        AI evaluation cases and results
tests/        pytest suite
```

## WORKING CONVENTIONS

- Configuration (models, budgets, DB URL) is read from environment via python-dotenv; no defaults that
  silently pick a model.
- `TOKEN_BUDGET_PER_REQUEST` caps LLM tokens spent on a single user request.
- Every new architectural choice or rejected alternative gets an entry in `docs/decision_log.md`.
