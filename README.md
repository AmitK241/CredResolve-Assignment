# autonomous-product-agent

Business and operations users describe a problem in plain language. An LLM agent (Groq, via tool calling)
asks for the missing facts, classifies the request (bug / new feature / enhancement / configuration /
duplicate), investigates bugs with read-only tools against a sandbox app, fixes them in a git worktree,
and hands a pull request to a human engineer, who alone can approve the merge. Every LLM decision, tool call,
state change and human action goes to an append-only audit log.

Status: requirement gathering, classification, investigation, the fix loop and the human merge gate work and
are tested. PRDs, tickets and the follow-up scheduler are not built. See [docs/limitations.md](docs/limitations.md).

- [docs/architecture.md](docs/architecture.md): components, request lifecycle, state machine
- [docs/decision_log.md](docs/decision_log.md): decisions, alternatives, trade-offs
- [docs/limitations.md](docs/limitations.md): what is missing or weak
- [CLAUDE.md](CLAUDE.md): project rules

## Setup

Requires Python 3.12+ and git. Commands are for PowerShell on Windows; on macOS/Linux use
`source .venv/bin/activate` and `cp` instead of `copy`.

```powershell
cd autonomous-product-agent
git clone sandbox_app.bundle sandbox_app     # the sandbox app is its own git repo, shipped as a bundle
python -m venv .venv
.venv\Scripts\activate
pip install -e .
```

Only for live LLM runs (not needed for tests, evals or the demo):

```powershell
copy .env.example .env      # then set GROQ_API_KEY, MODEL_CLASSIFIER, MODEL_REASONER
python -m app.cli verify-models
```

## Test and evaluate (offline, no API key, no network)

```powershell
pytest -q                      # all tests; LLM responses are scripted or replayed
python -m evals.run            # eval table, also written to evals/results/latest.md
python -m app.cli demo-fix     # scenario 5 on the sandbox: fail, widen hypothesis, fix, PR_READY
```

Windows note: Git for Windows refuses worktrees inside deeply nested folders (`'$GIT_DIR' too big`). If
`demo-fix` hits it, point the sandbox and worktrees to short paths first:

```powershell
git clone sandbox_app.bundle C:\apa\sandbox
$env:SANDBOX_PATH = "C:\apa\sandbox"; $env:WORKTREES_DIR = "C:\apa\worktrees"
python -m app.cli demo-fix
```

## Live runs (use Groq quota)

```powershell
cd sandbox_app; python -m collections_api.seed; cd ..      # seed the sandbox data once
python -m app.cli scenario scenario2_vague_requirement             # replay a recording (default, offline)
python -m app.cli scenario scenario1_ambiguous_bug --mode live     # live, uses the Groq key
python -m app.cli audit --request-id 1 --db sqlite:///runs/scenario1_ambiguous_bug-live.db
```

## Layout

| Path | Purpose |
|---|---|
| `app/agent` | Agent loop, tool registry, investigation tools, fix tools, prompts, checklists |
| `app/workflow` | State machine, readiness rules, classification history, approval + merge gate |
| `app/sandbox` | Path guard, read-only SQL, git worktrees |
| `app/llm` | `LLMProvider` interface, Groq provider (only groq importer), record/replay, scripted provider |
| `app/api`, `app/auth` | FastAPI routes, role checks on every route |
| `app/db` | Models, append-only audit log |
| `app/knowledge` | BM25 search over `docs/knowledge` and PRDs |
| `sandbox_app.bundle` | The Collections Dashboard sandbox repo with two planted bugs (tags `planted-bugs`, `scenario-baseline`) |
| `evals/` | Offline eval dataset and runner |
| `tests/` | pytest suite (no network; scripted or replayed LLM responses) |
