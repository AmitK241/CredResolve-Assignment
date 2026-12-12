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
