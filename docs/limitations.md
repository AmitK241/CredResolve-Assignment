# Limitations

Plain list of what is not built, what is weak, and what I would do next.

## Not built

- **PRD generation, PRD versions, approval flow for PRDs, tickets (Phase 7).** The tables (`prds`, `prd_versions`,
  `tickets`) and the state-machine path with its approval guard exist and are tested; the generator, the
  approve/reject/request-changes API and ticket creation do not.
- **Follow-up scheduler (Phase 7).** No APScheduler jobs: no 48 h requester reminder, no 72 h approval reminder,
  no post-merge validation that reopens a request. REOPENED is reachable in the state machine but nothing
  triggers it automatically.
- **Feedback loop and duplicate detection (Phase 7).** Corrections are not fed back into context; duplicates
  are only labelled when the model says so (no similarity search over past requests).
- **Full eval suite (Phase 8 reduced).** 9 scripted cases instead of 40+. No LLM-as-judge, no PRD quality score,
  no cost or latency metrics (token counts are in the audit log but not aggregated), no regression gate file.
- **Live recordings.** Scenarios 1, 3 and 5 were never completed against Groq: the free tier's 200k tokens/day
  cap on both gpt-oss models ran out mid-recording. Scenarios 2 and 4 have real recordings (Phase 4).
- **Real GitHub pull requests.** `create_pull_request` writes a patch file and a PR description locally only.
- **Observability and chaos tests (Phase 9).** No JSON logging with request ids and no chaos test suite. A
  timeline endpoint (`/api/requests/{id}/timeline`) and the UI's audit tab read the audit log. Retry,
  malformed-tool-JSON handling and token budgets are implemented and unit-tested.
- **Live chat in the browser.** The UI's chat runs offline only: a replayed Groq recording for scenario 2,
  scripted model responses for scenarios 1 and 3, and a simple keyword-based fallback for any other text. The
  agent loop, tools, state machine and audit log are real. Live model chat is CLI-only (`app.cli chat --mode live`).
- **Deployment packaging.** Runs locally (uvicorn + Vite). No Dockerfile or hosted deployment.
- **Demonstration video.** Not recorded yet.
- **Authentication.** `X-User-Id` header identifies the user; there is no login or token. Fine for a demo,
  not for real use.

## Known weaknesses

- **Phase 5/6 tests are scripted.** They prove the tools, guards, state machine, git isolation and approval gate
  work and that the evidence supports the conclusions, but not that a live model would make those calls.
  The offline eval's 100% classification accuracy is the same: it measures the pipeline, not the model.
- **Live model quality is the real risk.** In the live runs gpt-oss-20b asked weak or repeated questions,
  recorded findings in the wrong place and re-ran steps after losing its tool results between turns. I fixed
  those causes in code (digest of earlier tool results in context, findings must be hypotheses, no-op
  reclassification refused, no state churn), but did not get to re-verify live.
- **Token cost per call is high (~4-6k input tokens):** the system prompt, tool schemas and context block are
  sent every step. Under an 8k tokens/minute limit that makes a full scenario take 25-40 minutes.
- **SQLite:** a single writer. WAL mode helps, but many concurrent agents would need Postgres.
- **Windows path length:** Git for Windows refuses worktrees under deeply nested folders (`'$GIT_DIR' too big`).
  Set `SANDBOX_PATH` and `WORKTREES_DIR` to short paths (README).
- **Sandbox dependency:** `sandbox_app/` is a separate git repo (not inside this repo's history). Tests that clone
  it need it present with its tags (`planted-bugs`, `scenario-baseline`).
- **Exact-text patches** fail when the model's `old` text does not match the file exactly. That is deliberate
  (it fails loudly) but costs an attempt.

## With two more weeks

1. Get live recordings of all five scenarios on a paid tier (or a larger model) and turn them into replay
   tests next to the scripted ones, so prompt changes are checked against real model behaviour.
2. Phase 7: PRD generator with traceability to confirmed facts, versioning and diffs, approval API, tickets,
   and the APScheduler follow-ups with post-merge validation that reopens a request.
3. Grow the eval set to 40+ labelled cases run live, add cost/latency (p50/p95) from the audit log, an
   LLM-as-judge for PRD quality calibrated against human scores, and a CI gate on regressions.
4. Cut tokens per call: send only the tools for the current state (partly done), shorten schemas, cache the
   static prompt.
5. Observability: structured JSON logs with request ids, a timeline endpoint built from the audit log.
6. Real auth (OIDC) and Postgres.
