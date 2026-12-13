"""Offline demo of scenario 5 on the real sandbox repo: scripted LLM decisions, real git/tests/state machine.

    python -m app.cli demo-fix

Attempt 1 fixes only the timezone bug; the sandbox tests fail on reversed payments; the agent records a wider
hypothesis and attempt 2 fixes both; tests pass; a local PR description is written. The run stops at PR_READY:
merging needs an engineer approval through the API, which this demo does not give.
"""

import json
import uuid
from dataclasses import replace

from app.agent.loop import AgentLoop
from app.config import get_settings
from app.db.base import init_db, make_engine
from app.db.demo import ensure_demo_users
from app.db.models import Investigation, Patch, Request
from app.db.session import configure, session_factory
from app.llm.provider import LLMResponse, ToolCall
from app.llm.scripted import ScriptedProvider
from app.sandbox import worktree as wt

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


def _call(name, args):
    return ToolCall(f"call_{uuid.uuid4().hex[:8]}", name, args, json.dumps(args))


def _resp(*calls, text=None):
    return LLMResponse(text=text, tool_calls=list(calls), input_tokens=0, output_tokens=0, provider="scripted",
                       model="scripted", latency_ms=0)


def _patch(pair):
    return _call("apply_patch", {"file": REPORTS, "old": pair[0], "new": pair[1]})


SCRIPT = [
    _resp(_call("set_request_state", {"target_state": "FIX_PROPOSED", "reason": "fix UTC day boundaries"}),
          _patch(TZ_IMPORT), _patch(TZ_BOUNDS)),
    _resp(_call("run_tests", {})),
    _resp(_call("record_hypothesis", {
        "hypothesis": "Reversed payments are also counted in the total (status != 'failed').", "status": "supported",
        "evidence": ["failing test: test_reversed_payments_excluded", "reports.py: WHERE p.status != 'failed'"]})),
    _resp(_call("set_request_state", {"target_state": "FIX_PROPOSED", "reason": "fix both causes"}),
          _patch(TZ_IMPORT), _patch(TZ_BOUNDS), _patch(REVERSED)),
    _resp(_call("run_tests", {})),
    _resp(_call("create_pull_request", {
        "title": "Fix collections total: exclude reversed payments, use IST day boundaries",
        "summary": "Total collected now matches the finance ledger for every IST business day.",
        "root_cause": "Reversed payments were counted, and day boundaries used UTC midnight instead of IST.",
        "risks": "Historic dashboard numbers change for every range; tell finance and ops."})),
    _resp(text="Fix ready on branch fix/req-1 with passing tests. Waiting for engineer approval to merge."),
]


def run(echo=print) -> int:
    settings = get_settings()
    from app.config import PROJECT_ROOT

    db_file = PROJECT_ROOT / "runs" / "demo-fix.db"
    db_file.parent.mkdir(exist_ok=True)
    db_file.unlink(missing_ok=True)
    url = f"sqlite:///{db_file.as_posix()}"
    init_db(make_engine(url))
    configure(url)
    settings = replace(settings, database_url=url, model_classifier="scripted", model_reasoner="scripted")
    session = session_factory()()
    users = ensure_demo_users(session)
    req = Request(requester_id=users["requester"].id if isinstance(users, dict) else 1,
                  raw_text="The collection dashboard is showing incorrect numbers.", status="BUG_INVESTIGATING",
                  classification="bug")
    session.add(req)
    session.flush()
    wt.remove_agent_worktree(settings, req.id)  # a previous demo run's branch, never main
    session.add(Investigation(request_id=req.id, attempt=1, status="supported",
                              hypothesis="Day boundaries use UTC midnight instead of IST midnight.",
                              evidence_json=json.dumps(["reports.py: f'{date}T00:00:00Z'"])))
    session.commit()

    loop = AgentLoop(session, ScriptedProvider(SCRIPT), settings=settings, max_steps=12)
    result = loop.continue_work(req, "engineer", "Fix the bug in the sandbox worktree.")
    for p in session.query(Patch).filter(Patch.request_id == req.id).order_by(Patch.id):
        summary = [ln for ln in (p.test_output or "").splitlines() if " passed" in ln or " failed" in ln]
        echo(f"attempt {p.attempt}: files={json.loads(p.files_json)} tests_passed={p.tests_passed} "
             f"-> {summary[-1] if summary else ''}")
    echo(f"final state: {req.status} (stop: {result.stop_reason})")
    echo(f"PR description: {wt.artifacts_dir(settings, req.id) / 'PR-attempt-2.md'}")
    echo("git worktree list:")
    echo(wt.list_worktrees(settings).rstrip())
    echo(f"audit trail: python -m app.cli audit --request-id {req.id} --db {url}")
    return 0 if req.status == "PR_READY" else 1
