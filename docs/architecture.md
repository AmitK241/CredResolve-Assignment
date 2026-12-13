# Architecture

## Components

```mermaid
flowchart LR
    U[Business user / engineer / approver] -->|HTTP, X-User-Id| API[FastAPI app/api<br/>require_role on every route]
    U -->|CLI| CLI[app/cli.py]
    API --> LOOP
    CLI --> LOOP[Agent loop app/agent/loop.py<br/>max 8 steps per turn, token budget]
    LOOP -->|system prompt + context block + tools| PROV[LLMProvider app/llm/provider.py]
    PROV --> GROQ[GroqProvider<br/>only importer of groq SDK]
    PROV -.tests, demo, evals.-> FAKE[FakeProvider / ScriptedProvider]
    LOOP -->|tool calls| REG[Tool registry app/agent/tools.py<br/>validate args, check state + role, savepoint, audit]
    REG --> CORE[ask_user, record_fact, flag_conflict,<br/>propose_classification, set_request_state, search_knowledge]
    REG --> INV[Read-only investigation tools<br/>logs, GET API, SELECT SQL, read/search repo, repro scripts]
    REG --> FIXT[Fix tools: apply_patch, run_tests, create_pull_request]
    CORE --> SM[State machine app/workflow<br/>TRANSITIONS + guards + readiness]
    CORE --> KB[BM25 search app/knowledge<br/>docs/knowledge, PRDs]
    INV --> SBX[(sandbox_app repo<br/>separate git repo, seeded SQLite)]
    FIXT --> WT[(git worktree<br/>worktrees/req-id on fix/req-id)]
    WT -.merge only after approval row.-> SBX
    API -->|engineer approves| GATE[app/workflow/fix.py<br/>approval row then merge]
    GATE --> WT
    SM --> DB[(SQLite: requests, facts, conflicts,<br/>classification_history, investigations,<br/>patches, approvals, audit_events)]
    REG --> DB
    LOOP --> DB
```

Guarantees and where they live:

| Guarantee | Enforced by |
|---|---|
| LLM never sets state directly | `set_request_state` → `readiness.readiness_refusal` + `state_machine.check` |
| No merge without a human | no merge tool; `fix.merge_approved_fix` checks the approval row; PR_READY→MONITORING guard |
| Code written only in a worktree | `tools_fix.apply_patch` → `worktree.ensure_worktree` + `guard.safe_path` |
| No secrets read | `guard.safe_path` (secret names, traversal, `.git`); subprocess env scrubbed |
| No data writes while investigating | SQL lexer + SQLite authorizer + read-only connection |
| Everything audited | `audit.record`; `audit_events` append-only (SQLite triggers + ORM hook) |

## Request lifecycle

1. A user creates a request (`POST /api/requests` or the CLI). State NEW → GATHERING on the first message.
2. Each turn the loop rebuilds a `<context>` block from the database: state and allowed moves, confirmed/open/
   conflicting facts, conflicts, classification history, checklist gaps, questions already asked, and during
   investigation the hypotheses and a digest of earlier tool results. Human text is wrapped as data.
3. The reasoner model answers with tool calls. Each call is validated, run in a savepoint, and audited.
   `ask_user` ends the turn; plain text ends it as a reply.
4. `propose_classification` asks the classifier model; history is appended, never overwritten.
5. A bug moves CLASSIFIED → BUG_INVESTIGATING. Read-only tools gather evidence; `record_hypothesis` stores
   each hypothesis with evidence and status (supported / rejected).
6. With a supported hypothesis the agent moves to FIX_PROPOSED, patches the worktree, runs the sandbox tests.
   Failure resets the worktree and returns to investigation; the third failure escalates with a package.
7. Passing tests → `create_pull_request` writes the PR locally → PR_READY. An engineer approves through the
   API; only then is `fix/req-<id>` merged into sandbox `main` and the request moves to MONITORING.
8. A configuration or compliance answer (e.g. the 19:00 call window) goes to CONFIG_RESOLVED with no code change.

## State machine

```mermaid
stateDiagram-v2
    [*] --> NEW
    NEW --> GATHERING
    GATHERING --> CLASSIFIED
    CLASSIFIED --> GATHERING
    CLASSIFIED --> BUG_INVESTIGATING
    CLASSIFIED --> PRD_DRAFTING
    CLASSIFIED --> CONFIG_RESOLVED
    CLASSIFIED --> DUPLICATE_LINKED
    BUG_INVESTIGATING --> FIX_PROPOSED: supported hypothesis for this attempt
    BUG_INVESTIGATING --> CLASSIFIED: reclassified (not a bug)
    BUG_INVESTIGATING --> GATHERING
    BUG_INVESTIGATING --> ESCALATED
    FIX_PROPOSED --> TESTING: run_tests
    TESTING --> PR_READY: tests pass + create_pull_request
    TESTING --> BUG_INVESTIGATING: tests fail (attempt < 3)
    TESTING --> ESCALATED: 3rd failure
    PR_READY --> MONITORING: guard: engineer approval row (merge)
    PR_READY --> BUG_INVESTIGATING
    PR_READY --> ESCALATED
    ESCALATED --> BUG_INVESTIGATING
    ESCALATED --> GATHERING
    ESCALATED --> CLOSED
    PRD_DRAFTING --> AWAITING_APPROVAL: no open conflicts
    PRD_DRAFTING --> GATHERING
    AWAITING_APPROVAL --> APPROVED: guard: approval of latest PRD version
    AWAITING_APPROVAL --> PRD_DRAFTING
    APPROVED --> TICKETS_CREATED
    TICKETS_CREATED --> MONITORING
    CONFIG_RESOLVED --> MONITORING
    CONFIG_RESOLVED --> CLOSED
    DUPLICATE_LINKED --> CLOSED
    DUPLICATE_LINKED --> GATHERING
    MONITORING --> CLOSED
    MONITORING --> REOPENED
    CLOSED --> REOPENED
    REOPENED --> GATHERING
    REOPENED --> CLASSIFIED
    REOPENED --> BUG_INVESTIGATING
    REOPENED --> PRD_DRAFTING
```

The PRD path (PRD_DRAFTING → TICKETS_CREATED) exists in the state machine and its approval guard is tested,
but PRD generation, tickets and the follow-up scheduler were not built (see limitations.md).
