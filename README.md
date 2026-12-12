# autonomous-product-agent

A platform where business and operations users describe problems in natural language. An LLM agent
(Groq) gathers requirements, classifies the request (bug / new feature / enhancement / configuration
issue / duplicate), investigates and fixes bugs in a sandbox repository (never production), turns
product requirements into PRDs with human approval, and follows up until closure.

> Status: **Step 0 — scaffold only.** No features are implemented yet.

See [CLAUDE.md](CLAUDE.md) for the project rules and [docs/decision_log.md](docs/decision_log.md)
for design decisions.

## Setup

Requires Python 3.12 or newer and git.

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e .
cp .env.example .env   # then fill in GROQ_API_KEY, MODEL_CLASSIFIER, MODEL_REASONER
pytest
```

## Layout

| Path | Purpose |
|---|---|
| `app/api` | FastAPI routes (role-checked) |
| `app/auth` | Roles and enforcement |
| `app/agent` | Agent loop, tool registry, prompts, checklists |
| `app/workflow` | Deterministic state machine |
| `app/db` | Models and append-only audit log |
| `app/knowledge` | BM25 retrieval over history and docs |
| `app/sandbox` | Git worktrees of the sandbox repo |
| `app/followup` | Scheduled follow-ups |
| `app/llm` | `LLMProvider` interface and Groq implementation |
| `docs/` | Decision log and design docs |
| `evals/` | AI evaluation cases and results |
| `tests/` | Test suite |

## Not yet written

Architecture docs, run instructions, demo scenarios, evaluation results, known limitations.
