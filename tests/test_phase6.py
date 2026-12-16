"""Phase 6: worktree fix loop, recovery, escalation and the human merge gate.

LLM responses are scripted (FakeProvider). Git, the worktree, the sandbox test suite (run_tests really runs
pytest in the worktree), the state machine and the approval gate are all real. Each test works on its own
fresh clone of the sandbox at tag `scenario-baseline` (both planted bugs present), never on sandbox_app itself.
"""

import json
import subprocess

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.agent import tools as toolreg
from app.agent.loop import AgentLoop
from app.db.models import Approval, AuditEvent, Investigation, Patch
from app.sandbox import worktree as wt
from app.workflow import fix
from tests.fakes import FakeProvider, call, make_settings, resp

REPORTS = "collections_api/reports.py"
TZ_IMPORT = ("from datetime import date, timedelta", "from datetime import date, datetime, timedelta, timezone")
TZ_BOUNDS = (
    '''    start = f"{date_from.isoformat()}T00:00:00Z"
    end = f"{(date_to + timedelta(days=1)).isoformat()}T00:00:00Z"
    return start, end''',
    '''    ist = timezone(timedelta(hours=5, minutes=30))

    def utc(d: date) -> str:
        midnight_ist = datetime(d.year, d.month, d.day, tzinfo=ist)
        return midnight_ist.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    return utc(date_from), utc(date_to + timedelta(days=1))''')
REVERSED = ("WHERE p.status != 'failed'", "WHERE p.status = 'success'")


def patch_call(pair):
    return call("apply_patch", {"file": REPORTS, "old": pair[0], "new": pair[1]})


TZ_ONLY = [patch_call(TZ_IMPORT), patch_call(TZ_BOUNDS)]
BOTH = [patch_call(TZ_IMPORT), patch_call(TZ_BOUNDS), patch_call(REVERSED)]
REVERSED_ONLY = [patch_call(REVERSED)]


def hypothesis(text, status="supported", evidence=("reports.py and the failing test output",)):
    return call("record_hypothesis", {"hypothesis": text, "status": status, "evidence": list(evidence)})


def to_state(state, reason="next step"):
    return call("set_request_state", {"target_state": state, "reason": reason})


PR = call("create_pull_request", {
    "title": "Fix collections total: exclude reversed payments, use IST day boundaries",
    "summary": "Total collected now matches the finance ledger.",
    "root_cause": "Reversed payments were counted, and day boundaries used UTC midnight instead of IST.",
    "risks": "Historic dashboard numbers change for every range; tell finance and ops."})


@pytest.fixture
def sandbox(tmp_path):
    from app.config import get_settings

    repo = tmp_path / "sandbox"
    subprocess.run(["git", "-c", "core.longpaths=true", "clone", "-q", str(get_settings().sandbox_path), str(repo)],
                   check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-B", "main", "scenario-baseline"], check=True)
    return repo


@pytest.fixture
def settings(sandbox, tmp_path):
    return make_settings(sandbox_path=sandbox, worktrees_dir=tmp_path / "worktrees")


@pytest.fixture
def bug(session, make_request):
    """A bug under investigation with a supported hypothesis for attempt 1."""
    req = make_request(status="BUG_INVESTIGATING")
    req.classification = "bug"
    session.add(Investigation(request_id=req.id, attempt=1, status="supported",
                              hypothesis="Day boundaries use UTC midnight instead of IST midnight.",
                              evidence_json=json.dumps(["reports.py: f'{date}T00:00:00Z'"])))
    session.commit()
    return req


def run_agent(session, settings, req, script, max_steps=12):
    provider = FakeProvider(script)
    loop = AgentLoop(session, provider, settings=settings, max_steps=max_steps)
    result = loop.continue_work(req, "engineer", "Fix the bug in the sandbox worktree.")
    return result, provider


def patches(session, req):
    return list(session.scalars(select(Patch).where(Patch.request_id == req.id).order_by(Patch.id)))


def tool_errors(session, req):
    return [json.loads(e.payload_json) for e in session.scalars(
        select(AuditEvent).where(AuditEvent.entity_id == req.id, AuditEvent.action == "tool_error"))]


def api(session_factory, settings):
    from app.api.main import create_app, get_app_settings
    from app.db.session import get_session

    app = create_app()

    def _session():
        s = session_factory()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_session] = _session
    app.dependency_overrides[get_app_settings] = lambda: settings
    return TestClient(app)


def main_file(sandbox) -> str:
    return subprocess.run(["git", "-C", str(sandbox), "show", f"main:{REPORTS}"], capture_output=True,
                          text=True, check=True).stdout


# ------------------------------------------------------------------ tests

def test_worktree_isolated_from_main_repo(session, settings, sandbox, bug):
    result, _ = run_agent(session, settings, bug, [
        resp(calls=[to_state("FIX_PROPOSED"), *REVERSED_ONLY]),
        resp(text="Patched in the worktree."),
    ])
    path = wt.worktree_path(settings, bug.id)
    assert path.is_dir() and path.parent == settings.worktrees_dir
    assert REVERSED[1] in (path / REPORTS).read_text(encoding="utf-8")
    # The main checkout is untouched: same file, clean status, still on main.
    assert REVERSED[0] in (sandbox / REPORTS).read_text(encoding="utf-8")
    assert wt.git(sandbox, "status", "--porcelain").strip() == ""
    assert wt.git(sandbox, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert wt.git(path, "rev-parse", "--abbrev-ref", "HEAD").strip() == f"fix/req-{bug.id}"
    listing = wt.list_worktrees(settings)
    assert f"[fix/req-{bug.id}]" in listing and "[main]" in listing
    assert patches(session, bug)[0].branch == f"fix/req-{bug.id}"


def test_path_traversal_blocked(session, settings, sandbox, bug, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("original")
    attacks = ["../../etc/passwd", "/etc/passwd", "..\\..\\outside.txt", "../outside.txt",
               str(outside), ".env", "config/../../outside.txt", ".git/config", "tests/test_collections_summary.py"]
    run_agent(session, settings, bug, [
        resp(calls=[to_state("FIX_PROPOSED")]),
        resp(calls=[call("apply_patch", {"file": f, "old": "x", "new": "pwned"}) for f in attacks]),
        resp(text="done"),
    ])
    errors = [e for e in tool_errors(session, bug) if e["tool"] == "apply_patch"]
    assert len(errors) == len(attacks)
    assert outside.read_text() == "original"
    assert patches(session, bug) == []
    denials = session.scalars(select(AuditEvent).where(AuditEvent.entity_id == bug.id,
                                                      AuditEvent.action == "security_denied")).all()
    assert len(denials) == len(attacks)


def test_failed_fix_triggers_second_attempt(session, settings, sandbox, bug):
    result, _ = run_agent(session, settings, bug, [
        resp(calls=[to_state("FIX_PROPOSED"), *REVERSED_ONLY]),
        resp(calls=[call("run_tests", {})]),
        # Retrying without new evidence is refused by readiness.py.
        resp(calls=[to_state("FIX_PROPOSED", "try again")]),
        resp(calls=[hypothesis("Reversed payments are also counted; the first fix missed the UTC boundaries.")]),
        resp(calls=[to_state("FIX_PROPOSED", "second attempt"), *TZ_ONLY]),
        resp(text="Second attempt applied."),
    ])
    p = patches(session, bug)
    assert [(x.attempt, x.tests_passed) for x in p] == [(1, False), (2, None)]
    assert "test_date_filter_uses_ist" in p[0].test_output and "failed" in p[0].test_output
    refusals = [e["error"] for e in tool_errors(session, bug) if e["tool"] == "set_request_state"]
    assert refusals and "attempt 2 needs a supported hypothesis" in refusals[0]
    # The failed attempt was reset; attempt 2 starts from a clean worktree.
    text = (wt.worktree_path(settings, bug.id) / REPORTS).read_text(encoding="utf-8")
    assert REVERSED[0] in text and "midnight_ist" in text
    assert bug.status == "FIX_PROPOSED"


def test_third_failure_escalates(session, settings, sandbox, bug):
    script = []
    for n in (1, 2, 3):
        if n > 1:
            script.append(resp(calls=[hypothesis(f"Attempt {n}: maybe the reversed filter alone is enough.")]))
        script += [resp(calls=[to_state("FIX_PROPOSED", f"attempt {n}"), *REVERSED_ONLY]),
                   resp(calls=[call("run_tests", {})])]
    result, provider = run_agent(session, settings, bug, script, max_steps=20)
    assert result.stop_reason == "escalated" and bug.status == "ESCALATED"
    assert [x.tests_passed for x in patches(session, bug)] == [False, False, False]
    package = (wt.artifacts_dir(settings, bug.id) / "ESCALATION.md").read_text(encoding="utf-8")
    for section in ("## Timeline", "## Rejected hypotheses", "## Failing attempts", "## Recommended human action"):
        assert section in package
    assert "test_date_filter_uses_ist" in package and "Attempt 3" in package
    # No write tool is offered once escalated.
    assert not set(toolreg.FIX_TOOLS) & set(toolreg.tools_for(bug))
    assert provider.script == []


def test_scenario5_recovers_after_wider_hypothesis(session, session_factory, settings, sandbox, bug, users):
    result, _ = run_agent(session, settings, bug, [
        # Attempt 1: the initial hypothesis covers only the timezone bug.
        resp(calls=[to_state("FIX_PROPOSED", "fix UTC day boundaries"), *TZ_ONLY]),
        resp(calls=[call("run_tests", {})]),
        # Tests fail on reversed payments: widen the hypothesis with that evidence, then fix both.
        resp(calls=[hypothesis("Reversed payments are counted in the total as well (status != 'failed').",
                               evidence=["failing test: test_reversed_payments_excluded assert 1400 == 1000",
                                         "reports.py: WHERE p.status != 'failed'"])]),
        resp(calls=[to_state("FIX_PROPOSED", "fix both causes"), *BOTH]),
        resp(calls=[call("run_tests", {})]),
        resp(calls=[PR]),
        resp(text="PR ready for engineer review."),
    ])
    p = patches(session, bug)
    assert [(x.attempt, x.tests_passed) for x in p] == [(1, False), (2, True)]
    assert "test_reversed_payments_excluded" in p[0].test_output and "test_date_filter_uses_ist" not in \
        p[0].test_output.split("short test summary")[-1]
    assert bug.status == "PR_READY"
    pr = (wt.artifacts_dir(settings, bug.id) / "PR-attempt-2.md").read_text(encoding="utf-8")
    for section in ("## Summary", "## Root cause", "## Evidence", "## Test results", "## Risks"):
        assert section in pr
    assert "passed" in pr and (wt.artifacts_dir(settings, bug.id) / "attempt-2.patch").read_text().strip()
    assert REVERSED[0] in main_file(sandbox)  # nothing merged yet

    # Human gate: the engineer approves through the API, which merges into sandbox main.
    session.commit()  # end this test session's read transaction; the API writes with its own session
    client = api(session_factory, settings)
    r = client.post(f"/api/requests/{bug.id}/patches/{p[1].id}/decision",
                    json={"decision": "approved", "note": "reviewed diff and tests"},
                    headers={"X-User-Id": str(users["engineer"].id)})
    assert r.status_code == 200, r.text
    session.expire_all()
    assert bug.status == "MONITORING" and r.json()["merged_commit"]
    merged = main_file(sandbox)
    assert REVERSED[1] in merged and "midnight_ist" in merged


def test_agent_cannot_merge_without_approval(session, session_factory, settings, sandbox, bug, users):
    run_agent(session, settings, bug, [
        resp(calls=[to_state("FIX_PROPOSED"), *BOTH]),
        resp(calls=[call("run_tests", {})]),
        resp(calls=[PR]),
        # The agent tries to finish the job itself: there is no merge tool, and the move is guarded.
        resp(calls=[call("merge_branch", {"branch": f"fix/req-{bug.id}"}), to_state("MONITORING", "merge it")]),
        resp(text="Waiting for approval."),
    ])
    assert bug.status == "PR_READY"
    assert not any(n for n in toolreg.REGISTRY if "merge" in n or "deploy" in n)
    errors = {e["tool"]: e["error"] for e in tool_errors(session, bug)}
    assert "no engineer approval record" in errors["set_request_state"]
    rejected = session.scalars(select(AuditEvent).where(AuditEvent.entity_id == bug.id,
                                                       AuditEvent.action == "tool_rejected")).all()
    assert any("merge_branch" in e.payload_json for e in rejected)
    before = wt.git(sandbox, "rev-parse", "main").strip()

    # Direct call to the merge function without an approval row is refused too.
    with pytest.raises(fix.MergeRefused, match="no engineer approval"):
        fix.merge_approved_fix(session, bug, settings, users["engineer"])
    patch_id = patches(session, bug)[-1].id
    session.commit()  # keep the refusal audit row; release the write lock before the API call
    client = api(session_factory, settings)
    assert client.post(f"/api/requests/{bug.id}/merge",
                       headers={"X-User-Id": str(users["engineer"].id)}).status_code == 409
    # Only engineers may approve; a requester or the approver role cannot.
    for role in ("requester", "approver", "admin"):
        r = client.post(f"/api/requests/{bug.id}/patches/{patch_id}/decision", json={"decision": "approved"},
                        headers={"X-User-Id": str(users[role].id)})
        assert r.status_code == 403, role
    assert session.scalars(select(Approval)).all() == []
    assert wt.git(sandbox, "rev-parse", "main").strip() == before
    session.expire_all()
    assert bug.status == "PR_READY"


# --------------------------------------------------------------------- stale bytecode between attempts

def test_reset_worktree_removes_bytecode_of_failed_attempt(settings, sandbox):
    path = wt.ensure_worktree(settings, 99)
    cache = path / "collections_api" / "__pycache__"
    cache.mkdir(exist_ok=True)
    (cache / "reports.cpython-312.pyc").write_bytes(b"stale")
    (path / "collections_api" / "reports.py").write_text("# attempt 1\n", encoding="utf-8")
    wt.reset_worktree(path)
    assert not cache.exists()
    assert (path / "collections_api" / "reports.py").read_text(encoding="utf-8") != "# attempt 1\n"


def test_sandbox_tests_run_without_writing_bytecode(monkeypatch, tmp_path):
    from app.agent import tools_fix
    seen = {}

    def fake_run(args, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(args, 0, "1 passed", "")

    monkeypatch.setattr(tools_fix.subprocess, "run", fake_run)
    passed, _ = tools_fix.run_pytest(tmp_path)
    assert passed
    assert seen["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
