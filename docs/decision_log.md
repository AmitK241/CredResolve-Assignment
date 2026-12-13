# Decision Log

Each entry records what was decided, the alternatives considered, why, and the trade-offs accepted.
Entries are append-only: a later decision that changes an earlier one gets a new entry that references it.

---

## D-001 — Use Groq as the LLM provider, behind a provider abstraction

**Date:** 2026-12-13
**Status:** Accepted

### Context

The agent makes many LLM calls per request: classifying, deciding the next question, choosing tools,
investigating a bug over several tool-calling turns, drafting a PRD. Users wait on these calls in a
conversation, and the bug-investigation loop multiplies latency and cost by the number of turns.
The assignment explicitly asks for awareness of latency and cost, and for tool calling.

### Decision

1. **Groq** is the LLM provider, accessed through the official `groq` Python SDK.
2. All LLM access goes through one interface, `LLMProvider` (`app/llm/provider.py`), with a single
   implementation, `GroqProvider` (`app/llm/groq_provider.py`). No other module imports `groq`.
3. Model IDs come only from `.env` (`MODEL_CLASSIFIER`, `MODEL_REASONER`); code never names a model.

### Why Groq

- **Latency.** Groq serves open-weight models with very high tokens/second, which keeps a multi-turn
  agent loop responsive in a chat.
- **Cost.** Open-weight models on Groq are cheap per token, which matters when an investigation runs
  many tool-calling turns, and lets us run evaluations repeatedly.
- **Tool calling.** Groq exposes an OpenAI-compatible chat completions API with `tools` / `tool_calls`,
  which is what our agent design depends on.
- **Two tiers.** A small fast model can handle classification and short decisions while a larger model
  handles reasoning-heavy steps; splitting `MODEL_CLASSIFIER` / `MODEL_REASONER` keeps cost down.

### Why a provider abstraction

- **One place for cross-cutting concerns.** Audit logging (provider, model, tokens, latency), token-budget
  enforcement, retries/timeouts and error normalisation live in one layer instead of at every call site.
- **Testability.** Tests and evaluations can substitute a fake `LLMProvider` that returns scripted
  tool calls, so the state machine, tools and audit trail are tested deterministically without network
  calls or an API key.
- **Swappability.** If Groq's model catalogue, pricing or availability changes, or a model turns out to be
  weak at tool calling, a new provider is one new class; agent code does not change.
- **Enforceability.** "No other file imports the groq SDK" is a rule a test can check.

### Alternatives considered

- **Calling the groq SDK directly from agent code.** Rejected: spreads logging/budget/retry logic and
  makes deterministic testing hard.
- **A framework (LangChain, LlamaIndex, etc.) for the abstraction.** Rejected for now: adds a large
  dependency and hides control flow; project rule 6 prefers explicit code. Our interface is small
  (chat with tools, returning text/tool calls/usage).
- **Other hosted providers.** Not used in this project; the abstraction keeps that option open.

### Trade-offs accepted

- Open-weight models may be less reliable at complex multi-step tool use than frontier models. Mitigated
  by validating every LLM-proposed action in deterministic code (state machine, tool argument schemas)
  and by measuring tool-call quality in `evals/`.
- Groq's model list changes over time; models must be checked for tool-calling support before use,
  which is why model IDs are configuration, not code.
- Rate limits on Groq's tiers may throttle evaluation runs; the provider layer must handle 429s.

---

## D-002 — Scaffold choices (Step 0)

**Date:** 2026-12-13
**Status:** Accepted

- **uvicorn added** to dependencies: FastAPI needs an ASGI server to run; it is the minimal choice.
- **pytest in the base dependencies** rather than a `dev` extra, so `pip install -e .` is enough to run
  the test suite (part of the Step 0 gate). Trade-off: a slightly larger production install.
- **APScheduler pinned below 4**: the 4.x line changes the API substantially; 3.x is stable.
- **Python version:** the project targets 3.12 (`requires-python >= 3.12`). The local development machine
  for Step 0 has only Python 3.14 installed, so the virtual environment uses 3.14. Code must avoid
  features newer than 3.12.

---

## D-003 — The sandbox is its own git repository

**Date:** 2026-12-13
**Status:** Accepted

**Decision.** `sandbox_app/` (the Collections Dashboard the agent investigates and patches) is a separate
git repository with its own history. The agent project ignores it in `.gitignore`.

**Why.** The agent creates git worktrees and branches (`fix/req-<id>`) of the sandbox. Keeping the sandbox
in its own repository means those branches, merges and worktrees can never touch the agent's own code or
history, which makes rule 2 ("never modify production") checkable: the only repository a write tool can
reach is the sandbox. The commit with the planted bugs is tagged `planted-bugs`, so tests rebuild the
buggy baseline from that tag rather than from whatever the sandbox `main` currently holds.

**Rejected.** (a) Sandbox as a plain folder in the main repo: agent branches would live in the main repo's
history. (b) Git submodule: needs a remote URL and makes clean setup fragile.

**Trade-off.** Cloning the agent repository does not bring the sandbox with it. Setup must recreate it
(addressed in setup docs).

---

## D-004 — Deterministic state machine with data guards; LLM only proposes

**Date:** 2026-12-13
**Status:** Accepted

**Decision.** `app/workflow/state_machine.py` holds an explicit `TRANSITIONS` dict. `transition()` is the
only code path that changes `requests.status`; it raises `IllegalTransition` for moves not in the dict and
writes exactly one `state_change` audit event per successful move. Two edges carry *guards* that check stored
data, not the caller: `AWAITING_APPROVAL -> APPROVED` needs an `approved` approval row for the latest PRD
version, and `PR_READY -> MONITORING` (merge) needs an engineer approval row for the passing patch.

**Why.** The LLM is good at judging content (is this a bug? is the info sufficient?) and bad at being a
reliable bookkeeper. If it could write the state directly, one hallucinated tool call could skip approval or
close an unresolved request. Guards based on data mean even an admin API call or a prompt-injected agent
cannot approve or merge without the human record existing.

**Rejected.** (a) Letting the LLM set state freely and auditing afterwards: detects damage, doesn't prevent
it. (b) A workflow engine library: more moving parts than a 17-state dict needs.

**Also decided.** Append-only tables (`audit_events`, `classification_history`, `prd_versions`, `approvals`)
are enforced by SQLite triggers *and* an ORM flush hook. `requests.version` is an optimistic-lock column so
two writers to one request cannot silently overwrite each other. Identity is a demo `X-User-Id` header;
role checks are real and every route must declare roles (a test walks all routes). There is no implicit
superuser: admin access is listed per route.

---

## D-005 — Local environment workarounds (Windows development machine)

**Date:** 2026-12-13
**Status:** Accepted

- The project folder path is ~205 characters. Git needs `core.longpaths=true` (set in both repos; tooling
  passes `-c core.longpaths=true`). Python DLL loading is capped at 260 characters even with long paths
  enabled, so the virtual environment lives at a short path (`%USERPROFILE%\.venvs\apa`) instead of `.venv/`.
- A Windows Application Control policy blocks SQLAlchemy's unsigned compiled extensions. SQLAlchemy is
  installed from source with `DISABLE_SQLALCHEMY_CEXT=1` (pure Python, same behaviour, slightly slower).
  The OS security policy was not changed.

---

## D-006 — Agent core: custom loop, neutral tool schemas, hybrid checklists

**Date:** 2026-12-13
**Status:** Accepted

**Loop.** `app/agent/loop.py` is ~150 lines: rebuild context from the DB -> call the reasoner with tools ->
validate and execute each tool call -> feed results back. It stops on a terminal tool (`ask_user`), a plain
text reply, 8 steps, the per-request token budget, or a provider failure after retries. Each step is
committed. Rejected alternatives: LangGraph/CrewAI-style frameworks (more abstraction than the problem needs
and harder to explain step by step in an audit); a single giant prompt with no tools (no enforcement points).

**Context rebuilt every step** from facts, conflicts, classification history, checklist status and questions
already asked, instead of replaying the whole chat. Older messages get a deterministic summary (no extra LLM
call). Trade-off: a deterministic summary loses nuance an LLM summary would keep; it costs nothing and cannot
hallucinate.

**Tools** are Pydantic models: one definition gives the JSON schema sent to the model and validates every
call. Bad calls (unknown tool, malformed JSON, invalid args, refusals, handler exceptions) never crash the loop;
they are audited and returned to the model as errors so it can correct itself. Groq's own `tool_use_failed`
400 is treated the same way. Retries for 429/5xx/timeouts use exponential backoff, max 4 attempts, in one
place (`call_with_retries`); SDK-level retries are disabled so attempts are counted and logged once.

**Classifier vs reasoner.** The reasoner (`MODEL_REASONER`) runs the loop. `propose_classification` hands the
decision to `MODEL_CLASSIFIER` with a forced `classify` tool call; disagreement with the reasoner is recorded
in the reasoning. If the classifier is unavailable the reasoner's proposal is recorded and marked as such.

**Checklists (hybrid).** `checklists.yaml` lists the minimum facts per classification, never question text.
The LLM decides what to ask and records answers as facts; code (`readiness.py`) refuses to move a request onto
a resolution path until the required facts are *confirmed*. The LLM judges content; code enforces the floor.

**Facts are never overwritten.** A different value from the same source retracts the old row (kept); from a
different source it marks both as conflicting and asks the model to `flag_conflict`. The model cannot confirm
its own inferences (source `agent` is forced to `open`).

**Tool timeouts.** Each tool declares a timeout. DB-only tools complete in milliseconds and rely on the SQLite
busy timeout; tools that run subprocesses or HTTP calls (later phases) pass the timeout to those calls. Running
DB tools in a killable thread was rejected: a timed-out thread would keep using the shared session.

---

## D-007 — BM25 keyword search instead of a vector database

**Date:** 2026-12-13
**Status:** Accepted

`search_knowledge` uses `rank-bm25` over `docs/knowledge/**/*.md` (split by heading) and the latest version of
each PRD, rebuilt per query. Reasons: the corpus is small; the important tokens are exact identifiers
(`call_window_end`, `reversed`, `TRAI`, `IST`, table names) that lexical search matches precisely and
embeddings blur; no embedding model, service or index sync; results are explainable (matched terms are
returned and audited). Trade-off: weaker on paraphrase; mitigated by the agent issuing multiple queries. A
vector index becomes worth it at thousands of documents or for multilingual input. Only `docs/knowledge/` is
indexed (business knowledge), not engineering docs like this log, so the agent is not distracted by
documentation about itself.

---

## D-008 — Model selection (verified, not assumed)

**Date:** 2026-12-13
**Status:** Accepted

Models available to the project key on 2026-12-13 that are chat models: `openai/gpt-oss-120b`, `openai/gpt-oss-20b`,
`qwen/qwen3.8-27b` (plus speech, guard and small models not suited to agent work). Each was checked with
`python -m app.cli verify-models`, which sends a request that must be answered with a tool call and checks the
arguments parse to the expected object. All three passed.

- `MODEL_REASONER=openai/gpt-oss-120b`: the largest available model; runs multi-step tool use.
- `MODEL_CLASSIFIER=openai/gpt-oss-20b`: same family, ~2-3x lower latency and cost; classification is a short
  forced tool call.
- `qwen/qwen3.8-27b` is the fallback if either is withdrawn; switching is an `.env` change only.

Re-run `verify-models` whenever `.env` changes. Model names appear only in `.env` (a test scans `app/` for them).

---

## D-009 — Record/replay fixtures for deterministic tests of LLM behaviour

**Date:** 2026-12-13
**Status:** Accepted

**Decision.** `--mode live --record F` wraps the Groq provider in `RecordingProvider`, which saves every response
(and every provider failure) in call order with a digest of the request. `--mode replay` (the CLI default) plays
them back through `ReplayProvider`. Tests only replay; `get_provider(mode="live")` raises under pytest and a
conftest guard blocks non-loopback sockets and removes `GROQ_API_KEY`.

**Why sequential replay, not lookup by request digest.** Given the same model outputs, our code is deterministic,
so the same calls happen in the same order. Digest lookup would break on any prompt edit; sequential replay keeps
working and *reports* staleness (`mismatches`), so a stale fixture is visible without making every prompt tweak a
test failure. `strict=True` is available when exactness matters.

**What replay tests and what it does not.** Replay re-runs all of our code (tools, guards, state machine,
fact/conflict bookkeeping, audit) against real model outputs, so it catches regressions in our logic and in
how we handle what the model actually did. It does not tell us whether the *current* prompt would still make
the model behave that way; that needs a live run (and the eval suite, Phase 8).

**Simulated user.** Scenarios script the human side only. Conversational scenarios use a rule-based simulated
user that picks the answer whose keywords best match the agent's question. The agent's questions are never
scripted (project rule 5).

**Rate limits.** The free Groq tier allows 8,000 tokens/minute for the reasoner. 429s now honour Groq's
"try again in Ns" hint (header or message, capped at 30 s) on top of exponential backoff.

**Changes driven by live runs (kept in code, not only in the prompt):**
- A question whose fact key was already asked *and answered* is refused; the refusal quotes the answer and tells
  the model to record it. The context lists "answered but not yet recorded" items.
- Before classification, the context shows every checklist with its status, so facts use canonical keys.
- `flag_conflict` deterministically preserves both positions as fact rows (with sources) under one key and
  auto-routes the decision question to the approver; `ask_user` refuses conflict questions to anyone else.

---

## D-010 — Read-only investigation tools, layered SQL safety, state-gated tool offers (Phase 5)

**Date:** 2026-12-13
**Status:** Accepted

**Decision.** Investigation runs through seven read-only tools over the sandbox only: `query_logs`, `call_api`
(GET, allowlisted paths, in-process TestClient so no network), `run_readonly_sql`, `read_repo_file`, `search_repo`,
`reproduce_issue` (allowlisted scripts, on a temp copy of the DB, env scrubbed of keys/tokens) and
`record_hypothesis` (hypotheses + evidence in `investigations`; "supported"/"rejected"/"confirmed" require
evidence). They are offered to the model only once a request is classified (`tools_for(request)`), and
`execute()` refuses any tool not offered in the current state, so a model cannot call them early.

**SQL: three layers, not one.** (1) our lexer: one statement, starts with SELECT/WITH, no write/DDL/PRAGMA/ATTACH
keyword after stripping comments and string literals; (2) SQLite's authorizer callback allows only SELECT/READ/
FUNCTION/RECURSIVE at compile time, so a write that fooled the lexer is still denied by SQLite's own parser;
(3) the connection is `mode=ro` with `PRAGMA query_only=ON`. A progress handler aborts slow queries. Rejected:
regex-only filtering (bypassable), a full SQL parser dependency (heavier than the authorizer, which is the real parser).

**Paths.** One gate, `app/sandbox/guard.safe_path`: relative only, resolved (symlinks followed) inside the root,
no `.git`/`.ssh`/venv dirs, no secret-pattern names (`.env*`, `*.pem`, `*.key`, `id_rsa*`, `*secret*`, ...).
Denials are audited as `security_denied`. Phase 6's write tools reuse the same gate.

**Reclassification.** `classification_history` is append-only; a new label appends a row with the classifier's
verdict *and* the reasoner's explanation (which must say why the earlier label was wrong), and the audit action
is `reclassification`.

**Autonomous continuation.** Investigation needs more than 8 steps. Instead of raising the per-turn step cap
(which bounds runaway loops), `app/agent/worker.should_continue` lets the caller resume the agent without a
human message while the request is in BUG_INVESTIGATING and the investigation has no supported cause plus a
ruled-out alternative yet. Callers bound the number of continuations.

**Rate/quota handling (live runs).** A provider wait hint ≤ 65 s (per-minute limits) is honoured; a longer one
(daily quota) fails immediately with a clear `llm_error` instead of blocking the user for minutes. The free
tier's daily caps (200k tokens/day per model) on `openai/gpt-oss-120b` and then `openai/gpt-oss-20b` were
exhausted while trying to record scenario 1, so Phase 5 tests use scripted FakeProvider responses instead of
recordings (see D-011). `qwen/qwen3.8-27b` was tried and rejected: 7k input tokens/minute and a poorer first question.
Models remain a `.env` choice; nothing in code names a model.
