"""Code-writing tools. They act only inside the request's git worktree of the sandbox repo.

- apply_patch(file, old, new): exact text replacement in one file of the worktree (state FIX_PROPOSED).
- run_tests(): pytest inside the worktree, 120 s timeout, output captured.
- create_pull_request(...): commits on the fix branch and writes a patch file + markdown PR description
  locally. No push, no GitHub, no merge. There is no deploy or merge tool at all.

Recovery is deterministic: a failed test run resets the worktree and sends the request back to
BUG_INVESTIGATING (the agent must record a new supported hypothesis before the next attempt, see
readiness.py); the third failure moves the request to ESCALATED and writes an escalation package.
"""

import json
import subprocess
import sys
from datetime import datetime, timezone

from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.agent.tools import Tool, ToolContext, ToolRefused, register
from app.db.models import AuditEvent, Investigation, Patch
from app.sandbox import worktree as wt
from app.sandbox.guard import PathDenied, safe_path, scrubbed_env
from app.workflow import state_machine as sm

MAX_ATTEMPTS = 3
TEST_TIMEOUT_S = 120
PROTECTED_PREFIXES = ("tests/", "scripts/", "data/", "logs/")
OUTPUT_TAIL = 4000


def failed_attempts(session, request_id: int) -> int:
    return int(session.scalar(select(func.count()).select_from(Patch).where(
        Patch.request_id == request_id, Patch.tests_passed.is_(False))) or 0)


def _open_patch(ctx: ToolContext) -> Patch | None:
    return ctx.session.scalars(select(Patch).where(Patch.request_id == ctx.request.id,
                                                   Patch.tests_passed.is_(None)).order_by(Patch.id.desc())).first()


def _system_transition(ctx: ToolContext, to: str, reason: str) -> None:
    sm.transition(ctx.request, to, actor="system", reason=reason)


# ------------------------------------------------------------------ apply_patch

class ApplyPatchArgs(BaseModel):
    file: str = Field(min_length=1, max_length=300, description="Path relative to the sandbox repo root.")
    old: str = Field(min_length=1, max_length=20_000, description="Exact existing text; must occur exactly once.")
    new: str = Field(max_length=20_000)


def _apply_patch(ctx: ToolContext, a: ApplyPatchArgs) -> dict:
    if ctx.request.status != sm.State.FIX_PROPOSED:
        raise ToolRefused(f"apply_patch is only allowed in FIX_PROPOSED (now {ctx.request.status})")
    root = wt.ensure_worktree(ctx.settings, ctx.request.id)
    try:
        target = safe_path(root, a.file)
    except PathDenied as exc:
        raise ToolRefused(str(exc), audit_action="security_denied", audit_payload={"path": a.file})
    rel = target.relative_to(root.resolve()).as_posix()
    if rel.startswith(PROTECTED_PREFIXES):
        raise ToolRefused(f"{rel} is protected: fixes must change application code, not tests, scripts or data",
                          audit_action="security_denied", audit_payload={"path": a.file})
    if not target.is_file():
        raise ToolRefused(f"{rel} does not exist in the worktree")
    text = target.read_text(encoding="utf-8")
    count = text.count(a.old)
    if count != 1:
        raise ToolRefused(f"'old' text occurs {count} times in {rel}; it must occur exactly once")
    target.write_text(text.replace(a.old, a.new), encoding="utf-8", newline="")

    patch = _open_patch(ctx)
    if patch is None:
        patch = Patch(request_id=ctx.request.id, attempt=failed_attempts(ctx.session, ctx.request.id) + 1,
                      branch=wt.branch_name(ctx.request.id))
        ctx.session.add(patch)
    files = sorted(set(json.loads(patch.files_json or "[]")) | {rel})
    patch.files_json = json.dumps(files)
    patch.diff = wt.diff(root)
    ctx.session.flush()
    return {"patch_id": patch.id, "attempt": patch.attempt, "file": rel, "branch": patch.branch,
            "diff": patch.diff[-3000:]}


register(Tool("apply_patch", "Replace exact text in one sandbox file, inside this request's git worktree only.",
              ApplyPatchArgs, _apply_patch, timeout_s=30))


# ------------------------------------------------------------------ run_tests

class RunTestsArgs(BaseModel):
    pass


def run_pytest(path) -> tuple[bool, str]:
    """Run the sandbox test suite in a worktree. Returns (passed, output)."""
    # No bytecode: each attempt must run the source as written, never a stale .pyc of an earlier attempt.
    env = {**scrubbed_env(), "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=path,
                              capture_output=True, text=True, timeout=TEST_TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        return False, f"{out}\nTIMEOUT: tests did not finish within {TEST_TIMEOUT_S} s"
    except OSError as exc:
        return False, f"TEST RUNNER CRASHED: {type(exc).__name__}: {exc}"
    return proc.returncode == 0, (proc.stdout + proc.stderr)


def _run_tests(ctx: ToolContext, a: RunTestsArgs) -> dict:
    patch = _open_patch(ctx)
    if ctx.request.status != sm.State.FIX_PROPOSED or patch is None:
        raise ToolRefused("run_tests needs a patch applied in FIX_PROPOSED; call apply_patch first")
    _system_transition(ctx, sm.State.TESTING, f"running tests for attempt {patch.attempt}")
    passed, output = run_pytest(wt.worktree_path(ctx.settings, ctx.request.id))
    patch.tests_passed, patch.test_output = passed, output[-OUTPUT_TAIL:]
    ctx.session.flush()
    result = {"patch_id": patch.id, "attempt": patch.attempt, "passed": passed, "output": output[-OUTPUT_TAIL:]}
    if passed:
        result["next_step"] = "Tests pass. Call create_pull_request with the summary, root cause and risks."
        return result

    failures = failed_attempts(ctx.session, ctx.request.id)
    wt.reset_worktree(wt.worktree_path(ctx.settings, ctx.request.id))
    if failures >= MAX_ATTEMPTS:
        package = write_escalation_package(ctx)
        _system_transition(ctx, sm.State.ESCALATED, f"{failures} fix attempts failed; escalated to a human")
        ctx.audit("escalated", {"attempts": failures, "package": str(package)})
        ctx.terminal = True
        result.update(escalated=True, escalation_package=str(package),
                      next_step="Escalated to a human engineer. Stop and summarise.")
        return result
    _system_transition(ctx, sm.State.BUG_INVESTIGATING,
                       f"attempt {patch.attempt} failed tests; worktree reset for a new hypothesis")
    result["next_step"] = (f"Attempt {patch.attempt} of {MAX_ATTEMPTS} failed and the worktree was reset. Read the "
                           "failing output, widen your hypothesis (record_hypothesis with evidence), then move to "
                           "FIX_PROPOSED again with a fix that addresses every supported cause.")
    return result


register(Tool("run_tests", "Run the sandbox test suite inside this request's worktree (120 s timeout).",
              RunTestsArgs, _run_tests, timeout_s=TEST_TIMEOUT_S + 10))


# ------------------------------------------------------------------ create_pull_request

class CreatePRArgs(BaseModel):
    title: str = Field(min_length=5, max_length=200)
    summary: str = Field(min_length=10, max_length=4000)
    root_cause: str = Field(min_length=10, max_length=4000)
    risks: str = Field(min_length=3, max_length=4000)


def _hypothesis_lines(ctx: ToolContext, status: tuple[str, ...]) -> list[str]:
    rows = ctx.session.scalars(select(Investigation).where(Investigation.request_id == ctx.request.id,
                                                           Investigation.status.in_(status))
                               .order_by(Investigation.id))
    out = []
    for h in rows:
        out.append(f"- (attempt {h.attempt}, {h.status}) {h.hypothesis}")
        out += [f"  - evidence: {e}" for e in json.loads(h.evidence_json)]
    return out


def _create_pull_request(ctx: ToolContext, a: CreatePRArgs) -> dict:
    patch = ctx.session.scalars(select(Patch).where(Patch.request_id == ctx.request.id)
                                .order_by(Patch.id.desc())).first()
    if ctx.request.status != sm.State.TESTING or patch is None or patch.tests_passed is not True:
        raise ToolRefused("create_pull_request needs the latest patch to have passing tests (state TESTING)")
    path = wt.worktree_path(ctx.settings, ctx.request.id)
    commit = wt.commit_all(path, f"{a.title}\n\nRequest #{ctx.request.id}, attempt {patch.attempt}.")
    out_dir = wt.artifacts_dir(ctx.settings, ctx.request.id)
    patch_file = out_dir / f"attempt-{patch.attempt}.patch"
    patch_file.write_text(wt.branch_patch(ctx.settings, ctx.request.id), encoding="utf-8")
    md = "\n".join([
        f"# {a.title}", "",
        f"Request #{ctx.request.id} · branch `{patch.branch}` · commit `{commit[:10]}` · attempt {patch.attempt}",
        "Status: awaiting engineer approval. The agent cannot merge; a human approves via the API.", "",
        "## Summary", a.summary, "",
        "## Root cause", a.root_cause, "",
        "## Evidence", *(_hypothesis_lines(ctx, ("supported", "confirmed")) or ["(none recorded)"]), "",
        "## Ruled out", *(_hypothesis_lines(ctx, ("rejected",)) or ["(none)"]), "",
        "## Files changed", *[f"- {f}" for f in json.loads(patch.files_json)], "",
        "## Test results", "```", (patch.test_output or "").strip()[-1500:], "```", "",
        "## Risks", a.risks, "",
    ])
    pr_file = out_dir / f"PR-attempt-{patch.attempt}.md"
    pr_file.write_text(md, encoding="utf-8")
    _system_transition(ctx, sm.State.PR_READY, f"pull request prepared for patch {patch.id}")
    return {"patch_id": patch.id, "commit": commit, "branch": patch.branch, "pr_description": str(pr_file),
            "patch_file": str(patch_file), "next_step": "Awaiting engineer approval. Summarise and stop."}


register(Tool("create_pull_request",
              "Commit the passing fix on its branch and write the PR description and patch file locally.",
              CreatePRArgs, _create_pull_request, timeout_s=60))


# ------------------------------------------------------------------ escalation

def write_escalation_package(ctx: ToolContext):
    req = ctx.request
    events = ctx.session.scalars(select(AuditEvent).where(AuditEvent.entity_type == "request",
                                                          AuditEvent.entity_id == req.id).order_by(AuditEvent.id))
    timeline = []
    for e in events:
        p = json.loads(e.payload_json)
        if e.action == "state_change":
            timeline.append(f"- {e.created_at:%Y-%m-%d %H:%M:%S} {p['from']} -> {p['to']} ({e.actor}): {p['reason']}")
        elif e.action in ("tool_call", "tool_error") and p.get("tool") not in ("record_fact",):
            timeline.append(f"- {e.created_at:%Y-%m-%d %H:%M:%S} {e.action} {p.get('tool')}")
    patches = ctx.session.scalars(select(Patch).where(Patch.request_id == req.id).order_by(Patch.id)).all()
    failing = []
    for p in patches:
        failing += [f"### Attempt {p.attempt} (files: {', '.join(json.loads(p.files_json))})", "```diff",
                    p.diff.strip()[-1500:], "```", "```", (p.test_output or "").strip()[-1500:], "```", ""]
    md = "\n".join([
        f"# Escalation: request #{req.id}", "",
        f"Escalated {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC after {len(patches)} failed fix attempts.", "",
        "## Request", req.raw_text, "",
        "## Hypotheses still supported", *(_hypothesis_lines(ctx, ("supported", "confirmed", "open")) or ["(none)"]), "",
        "## Rejected hypotheses", *(_hypothesis_lines(ctx, ("rejected",)) or ["(none)"]), "",
        "## Failing attempts", *failing,
        "## Timeline", *timeline, "",
        "## Recommended human action",
        "1. Review the failing test output above; decide whether the failing tests encode the intended behaviour.",
        "2. Check whether the supported hypotheses explain the whole symptom; the agent's fixes did not.",
        "3. Fix manually on the branch "
        f"`{wt.branch_name(req.id)}`, or move the request back to BUG_INVESTIGATING with new evidence.", "",
    ])
    path = wt.artifacts_dir(ctx.settings, req.id) / "ESCALATION.md"
    path.write_text(md, encoding="utf-8")
    return path
