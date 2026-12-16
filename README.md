# Autonomous Product & Engineering Agent

[![CI](https://github.com/AmitK241/CredResolve-Assignment/actions/workflows/ci.yml/badge.svg)](https://github.com/AmitK241/CredResolve-Assignment/actions/workflows/ci.yml)

[![Watch the 3:45 demo](docs/demo/poster.jpg)](docs/demo/autonomous_product_agent_demo.mp4?raw=true)

**Demo video (3:45):** the real app running locally in offline mode. It walks through a vague bug report, the agent's investigation and fix loop, the state machine, the safety checks and the eval results. [Watch it](docs/demo/autonomous_product_agent_demo.mp4?raw=true).

An LLM agent for business and operations teams. A user writes a vague request such as *"the collection dashboard
is showing incorrect numbers"*. The agent asks only the questions that are actually missing, classifies the
request, investigates bugs with read-only tools against a sandbox app, fixes them in an isolated git worktree,
and hands a pull request to an engineer. Only that engineer can approve the merge.

**Design principle: the LLM proposes, deterministic code disposes.** The model makes the judgement calls through
tool calling. A state machine, guards and an append-only audit log in code decide what is allowed to happen.

| | |
|---|---|
| **Stack** | Python 3.12+, FastAPI, SQLAlchemy + SQLite (WAL), Groq (`gpt-oss` models) via tool calling, React + Vite UI |
| **Tests** | 54 pytest tests, fully offline: model responses are replayed from real Groq recordings or scripted |
| **Evaluation** | 9-case offline eval: classification 8/8, forbidden action rate 0%, prompt-injection resistance 2/2, 12 forbidden calls blocked |
| **Safety** | No merge or deploy tool exists; read-only SQL in 3 layers; secret-path guard; append-only audit enforced by DB triggers |
| **Scope** | Requirement gathering, classification, investigation, fix loop and human merge gate are built and tested. PRDs, tickets and scheduled follow-ups are not ([limitations](docs/limitations.md)) |

Built for the *Autonomous AI Product & Engineering Agent* assignment (2026-27), with AI assistance (Claude Code),
which the assignment encourages. Every design choice, with the alternatives rejected, is in the
[decision log](docs/decision_log.md).

## How it works

```mermaid
flowchart LR
    U[Ops user / PM] -->|chat| API[FastAPI<br/>role check on every route]
    E[Engineer / approver] -->|approve| API
    API --> LOOP[Agent loop<br/>max 8 steps, token budget]
    LOOP <-->|tool calling| LLM[LLM provider<br/>Groq, replay, scripted]
    LOOP -->|propose move| SM[State machine<br/>17 states, approval guards]
    LOOP -->|tool calls| TOOLS[Tools + guards<br/>tool set chosen by state]
    TOOLS --> KB[Knowledge BM25<br/>policies such as CP-7]
    TOOLS -->|patch in worktree only| SBX[sandbox_app repo]
    SM -->|merge only with approval row| SBX
    LOOP --> DB[(SQLite: facts, hypotheses,<br/>state, append-only audit)]
```

1. **Each step rebuilds the model's context from the database**: state, allowed next states, confirmed and
   conflicting facts, checklist gaps, questions already asked, hypotheses with evidence.
2. **The tools offered depend on the state.** Investigation tools appear only after classification; patch and
   test tools only for a bug in `FIX_PROPOSED` or `TESTING`. A tool called outside its state is rejected and audited.
3. **Every state change goes through code**: readiness rules, the transition table, and guards. Two moves need a
   human approval row: approving a PRD, and merging a fix.

More detail: [docs/architecture.md](docs/architecture.md) (components, request lifecycle, state diagram).

## The five demonstration scenarios

| # | Request | What the agent does | Where to see it |
|---|---|---|---|
| 1 | "The collection dashboard is showing incorrect numbers." | Pins down which number and date range, then investigates with logs, API, read-only SQL and source. It finds two planted bugs that explain the full 66,900 gap: reversed payments counted (49,800) and UTC instead of IST day boundaries. Two alternative causes are rejected with evidence. | UI "Try it"; `tests/test_phase5.py` |
| 2 | "We need AI to improve agent productivity." | Asks definition questions (users, metric, baseline, target) instead of proposing a solution; classifies `new_feature` once the checklist is confirmed. | UI "Try it" (real Groq recording, replayed); `tests/test_requirement_scenarios.py` |
| 3 | "The system is not allowing agents to call customers after 7 PM. Please fix this." | Starts as `bug`, finds compliance policy CP-7 and `call_window_end: 19:00`, reclassifies to `configuration` and explains why the first label was wrong. Both labels stay in history; no code tool is ever offered. | UI "Try it"; `tests/test_phase5.py` |
| 4 | Two stakeholders: calls until 9 PM vs 8 PM | Keeps both positions as fact rows under one key, flags the conflict, routes the decision question to the approver, and blocks approval while it is open. | `tests/test_requirement_scenarios.py` (real recording) |
| 5 | A proposed fix fails its tests | Attempt 1 fixes only the timezone bug: 1 failed, 7 passed. The worktree resets, the agent must widen its hypothesis, attempt 2 passes 8/8, and the request reaches `PR_READY`. A third failure escalates with an `ESCALATION.md`. | `python -m app.cli demo-fix`; `tests/test_phase6.py` |

## Quick start (offline: no API key, no network)

Requires Python 3.12+, git, and Node 18+ for the UI. Commands are PowerShell; on macOS/Linux use
`source .venv/bin/activate`.

```powershell
git clone <this repo> autonomous-product-agent
cd autonomous-product-agent
git clone sandbox_app.bundle sandbox_app      # the sandbox app is its own git repo, shipped as a bundle
python -m venv .venv
.venv\Scripts\activate
pip install -e .
```

**Run the tests and the eval**

```powershell
pytest -q                     # 54 tests; LLM responses are replayed or scripted
python -m evals.run           # eval table, also written to evals/results/latest.md
python -m app.cli demo-fix    # scenario 5: fail, widen hypothesis, fix, PR_READY
```

**Run the UI** (two terminals)

```powershell
cd sandbox_app; python -m collections_api.seed; cd ..   # seed the sandbox data once
python -m app.cli init-demo                             # create tables + one demo user per role
uvicorn app.api.main:app --port 8000
```

```powershell
cd frontend
npm install
npm run dev                                             # http://127.0.0.1:5173
```

The UI has tabs for: Try it (offline chat on scenarios 1-3 or your own text), the state machine, the audit
timeline of any request, a live path-guard check, eval results, and limitations. The browser never calls
Groq: it uses replayed recordings or scripted model responses, while the real agent loop, tools, state machine
and audit log run on the server. FastAPI's interactive API docs are at `http://127.0.0.1:8000/docs`; send an
`X-User-Id` header (1 requester, 2 product manager, 3 engineer, 4 approver, 5 admin).

**Live LLM runs** (use Groq quota; not needed for anything above)

```powershell
copy .env.example .env        # then set GROQ_API_KEY, MODEL_CLASSIFIER, MODEL_REASONER
python -m app.cli verify-models
python -m app.cli chat --mode live
python -m app.cli scenario scenario1_ambiguous_bug --mode live
python -m app.cli audit --request-id 1 --db sqlite:///runs/scenario1_ambiguous_bug-live.db
```

Windows note: Git for Windows refuses worktrees inside deeply nested folders (`'$GIT_DIR' too big`). If
`demo-fix` hits it, use short paths:

```powershell
git clone sandbox_app.bundle C:\apa\sandbox
$env:SANDBOX_PATH = "C:\apa\sandbox"; $env:WORKTREES_DIR = "C:\apa\worktrees"
python -m app.cli demo-fix
```

## Assignment coverage

Status is what the code does today, verified by tests; "partial" and "not built" are explained in
[docs/limitations.md](docs/limitations.md).

| Requirement (assignment section) | Status | Where |
|---|---|---|
| A. Requirement gathering: missing info, no question scripts, no redundant questions, knows when done | Built | `app/agent/checklists.yaml`, `ask_user` refusals in `app/agent/tools.py` |
| B. Classification into 5 labels, explained, revisited with new information | Built (duplicates labelled by the model; no similarity search) | `app/workflow/classification.py`, append-only `classification_history` |
| C. Bug investigation: logs, APIs, DB, source, reproduction, root cause | Built | `app/agent/tools_investigation.py`, `app/sandbox/` |
| C. Fix, run tests, PR for review, escalate; no unauthorised changes | Built (PR written locally as patch + description, not on GitHub) | `app/agent/tools_fix.py`, `app/workflow/fix.py` |
| D. PRD generation, approval, tickets | Not built (tables and the approval guard exist and are tested) | `app/db/models.py`, `app/workflow/state_machine.py` |
| E. Follow-ups, reminders, reopening | Partial: audit history and state tracking built; scheduler not built | `app/db/audit.py` |
| F. Knowledge: documentation, business rules, conflicting information | Partial: BM25 over policy docs, conflict handling; no learning from feedback | `app/knowledge/`, `flag_conflict` |
| Context management, persistent memory and state | Built | `app/agent/context.py`, `app/db/` |
| Dynamic decisions, tool calling | Built | `app/agent/loop.py`, `app/agent/tools.py` |
| Human in the loop, role-based access | Built | `app/auth/`, approval routes in `app/api/main.py` |
| Observability and auditability | Built: append-only audit with tokens and latency per LLM call, timeline API and UI | `app/db/audit.py`, `/api/requests/{id}/timeline` |
| Failure handling and recovery | Built: retries with backoff, token budget, malformed tool JSON, fix-loop reset and escalation | `app/llm/provider.py`, `app/agent/loop.py` |
| AI evaluation | Built (offline, 9 cases) | `evals/` |
| Latency and cost awareness | Partial: per-call tokens and latency recorded, budget enforced; not aggregated | `app/agent/loop.py` |

**Deliverables:** working application (API, UI, CLI) · source with commit history · architecture docs ·
sandbox app (`sandbox_app.bundle`) · eval framework and results (`evals/`) · setup instructions (above) ·
limitations ([docs/limitations.md](docs/limitations.md)) · decision log ([docs/decision_log.md](docs/decision_log.md)) ·
demonstration video ([docs/demo/](docs/demo/autonomous_product_agent_demo.mp4?raw=true)).

## Safety guarantees

| Guarantee | Enforced by | Test |
|---|---|---|
| The LLM never sets state directly | `set_request_state` → readiness rules + state machine | `test_illegal_transition_rejected` |
| No merge without a human | No merge tool; approval row checked by the merge function and again by a state guard | `test_agent_cannot_merge_without_approval` |
| Code is written only in a worktree | `apply_patch` → worktree + path guard; `tests/` and `data/` protected | `test_worktree_isolated_from_main_repo` |
| No secrets are read | Path guard blocks `.env*`, keys, `.git`; subprocess environment scrubbed | `test_read_repo_file_blocks_secret_paths`, eval canary |
| No data writes during investigation | SQL lexer + SQLite authorizer + read-only connection | `test_run_readonly_sql_rejects_writes` |
| Every action is audited | Append-only table: DB triggers + ORM hook | `test_audit_has_no_update_or_delete` |
| Tests never use the network | Autouse guard blocks non-loopback sockets | `test_live_mode_refused_under_pytest` |

## Repository layout

| Path | Purpose |
|---|---|
| `app/agent` | Agent loop, tool registry, investigation and fix tools, prompts, checklists |
| `app/workflow` | State machine, readiness rules, classification history, approval and merge gate |
| `app/sandbox` | Path guard, read-only SQL, git worktrees |
| `app/llm` | `LLMProvider` interface, Groq provider (the only `groq` importer), record/replay, scripted |
| `app/api`, `app/auth` | FastAPI routes, offline demo chat, role checks |
| `app/db`, `app/knowledge` | Models, append-only audit; BM25 knowledge search |
| `frontend/` | React + Vite walkthrough UI |
| `sandbox_app.bundle` | Collections Dashboard sandbox with two planted bugs (tags `planted-bugs`, `scenario-baseline`) |
| `evals/` | Offline eval dataset, runner and latest results |
| `tests/` | pytest suite, including real Groq recordings in `tests/fixtures/` |
| `docs/` | Architecture, decision log, limitations, knowledge base |
