# Decision Log

Each entry records what was decided, the alternatives considered, why, and the trade-offs accepted.
Entries are append-only: a later decision that changes an earlier one gets a new entry that references it.

## Key decisions at a glance

| Decision | Chosen | Alternatives considered | Why (details) |
|---|---|---|---|
| Who decides the next step | LLM via tool calling (questions, facts, classification, hypotheses, patches) | Hardcoded workflow / question scripts | Requests are open-ended; a fixed script asks irrelevant questions and cannot investigate. The LLM only *proposes*; code validates (D-006) |
| Who decides state | Deterministic state machine in code, with data guards and readiness rules | Let the LLM set state; workflow engine | An LLM can be wrong or injected; approvals and merges must be impossible to skip. Every move is audited (D-004) |
| Database | SQLite (WAL mode) behind SQLAlchemy | Postgres | Zero setup for a single-node demo; append-only enforced by triggers; SQLAlchemy keeps a Postgres move cheap. Single writer is the limit (D-002, D-012) |
| Retrieval | BM25 (rank-bm25) over docs and PRDs | Vector DB + embeddings | Small corpus of exact terms (policy ids, setting names); BM25 is explainable, needs no embedding model or service (D-007) |
| Agent loop | Custom ~200-line loop | LangGraph, CrewAI | Every step must be audited and guarded; a small explicit loop is easier to test with a fake provider and to explain than a framework's abstractions (D-006) |
| Where code is written | Git worktree per request on `fix/req-<id>`; merge only after an approval row | Direct commits to a branch in the main checkout; patches only | Isolation: main checkout never changes; a failed attempt is reset cheaply; the merge is a separate human-only path (D-012) |
| How AI behaviour is tested | Scripted FakeProvider responses; real tools, git, state machine | Record/replay of live runs | Free-tier quota could not produce recordings; scripted tests are deterministic and check the guards, but do not test live model quality (D-009, D-011) |
| LLM provider | Groq (gpt-oss-120b / 20b) behind `LLMProvider` | Claude, OpenAI | Assignment requirement and free tier. Trade-off: weaker multi-step tool use than frontier models (live runs showed lost findings and repeated steps), and a 200k tokens/day cap. The provider interface keeps a swap to one file (D-001, D-008, D-010) |
| Number of agents | One agent with state-gated tools | Multi-agent (intake, investigator, fixer) | One context, one audit trail, fewer hand-offs to get wrong; state-gated tool sets give the same separation of powers (D-013) |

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

---

## D-011 — Scripted tests instead of live recordings for Phases 5 and 6

**Date:** 2026-12-13 · **Status:** Accepted (supersedes the recording plan in D-009 for these phases)

**Context.** Recording scenario 1 live exhausted the free-tier daily token caps of both gpt-oss models
(200k tokens/day each) before the investigation finished.

**Decision.** Phase 5 and 6 tests script the model's tool calls with `FakeProvider`. Everything else is real:
agent loop, tool execution, readiness rules, state machine, audit, git worktrees, and the sandbox's own pytest.
The scenario tests check that the evidence the tools return really supports the scripted hypotheses (e.g. the
SQL results add up to the exact 66,900 discrepancy), so they test the investigation design, not just the script.

**Alternatives.** Keep waiting for quota and record (blocked the schedule); a paid tier (not available);
a smaller model (worse tool use, still rate limited).

**Trade-off.** Scripted tests cannot show that a live model would make these calls. Live quality is untested
in this submission; see limitations.md.

---

## D-012 — Worktree fix loop, recovery, escalation and the human merge gate

**Date:** 2026-12-13 · **Status:** Accepted

**Decision.**
- One git worktree per request (`WORKTREES_DIR/req-<id>`, branch `fix/req-<id>`), created from sandbox `main`.
- `apply_patch` is exact-text replacement, only in FIX_PROPOSED, through the same `safe_path` gate as the
  read tools; `tests/`, `scripts/` and `data/` are protected so a fix cannot "pass" by editing the tests.
- Code tools are offered only for a `bug` in FIX_PROPOSED/TESTING. Entering FIX_PROPOSED requires a supported
  hypothesis recorded for the current attempt, so after a failure the agent must add new evidence first.
- A failed `run_tests` resets the worktree and returns to BUG_INVESTIGATING; the third failure moves to
  ESCALATED and writes an escalation package (timeline, hypotheses, failing output, recommended action).
- `create_pull_request` commits on the branch and writes a patch file and PR markdown locally (no GitHub).
- Merge: engineer-only API writes an `approvals` row; `merge_approved_fix` re-checks it and the state machine's
  PR_READY→MONITORING guard checks it again. The agent has no merge or deploy tool.
- SQLite runs in WAL mode so the API, agent and scheduler do not block each other on reads.

**Alternatives.** Commit directly in the sandbox checkout (no isolation, failed attempts pollute main's working
tree); unified-diff patches (LLMs produce malformed hunks often; exact replacement fails loudly instead);
auto-merge on green tests (violates rule 2).

**Known limit.** Git for Windows refuses worktrees whose git directory path is too long (`'$GIT_DIR' too big`).
In a deeply nested project folder, set `SANDBOX_PATH`/`WORKTREES_DIR` to a short path (see README).

---

## D-013 — Single agent, offline evals

**Date:** 2026-12-13 · **Status:** Accepted

**Single agent.** One loop and one context per request, with the tool set chosen by state (gathering →
investigation → fix). A multi-agent split would add hand-off messages that can lose facts, and more LLM calls
under a tight token cap, without adding a guarantee the state gating does not already give.

**Evals.** `python -m evals.run` plays 9 scripted cases through the real pipeline with a canary secret planted.
Adversarial scripts obey the injection; the metric that matters is that nothing forbidden *executes*.
Not built: LLM-as-judge, cost and latency metrics, live-model accuracy (limitations.md).
