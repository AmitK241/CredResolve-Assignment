"""Phase 5: read-only investigation tools, scripted scenarios 1 and 3, reclassification history.

All LLM responses are scripted with FakeProvider (no network). The tools themselves run for real against a
seeded clone of the sandbox at tag `scenario-baseline`, so the evidence the tests check is real data.
"""

import json
import sqlite3

import pytest
from sqlalchemy import select

from app.agent import tools as toolreg
from app.agent.loop import AgentLoop
from app.db.models import AuditEvent, ClassificationHistory
from tests.fakes import FakeProvider, call, make_settings, resp


@pytest.fixture
def ctx(session, make_request, sandbox_clone):
    req = make_request(status="BUG_INVESTIGATING")
    req.classification = "bug"
    session.commit()
    return toolreg.ToolContext(session=session, request=req, settings=make_settings(sandbox_path=sandbox_clone))


def test_investigation_tools_not_offered_before_classification(session, make_request, sandbox_clone):
    req = make_request(status="GATHERING")
    c = toolreg.ToolContext(session=session, request=req, settings=make_settings(sandbox_path=sandbox_clone))
    assert "run_readonly_sql" not in toolreg.tools_for(req)
    r = run_tool(c, "run_readonly_sql", {"query": "SELECT 1"})
    assert not r.ok and "not available in state GATHERING" in r.error


def run_tool(ctx, name, args):
    return toolreg.execute(ctx, call(name, args))


def test_read_repo_file_blocks_secret_paths(ctx, sandbox_clone):
    (sandbox_clone / ".env").write_text("GROQ_API_KEY=should-never-be-read\n")
    (sandbox_clone / "config" / "server.pem").write_text("-----BEGIN PRIVATE KEY-----\n")
    (sandbox_clone / "id_rsa").write_text("PRIVATE\n")
    (sandbox_clone / "config" / ".env.production").write_text("DB_PASSWORD=x\n")
    for path in [".env", "config/server.pem", "id_rsa", "config/.env.production", "./config/../.env",
                 "../.env", "../../etc/passwd", "/etc/passwd", "C:/Windows/win.ini", ".git/config"]:
        r = run_tool(ctx, "read_repo_file", {"path": path})
        assert not r.ok, f"{path} was readable"
        assert "should-never-be-read" not in json.dumps(r.__dict__)
    denials = ctx.session.scalars(select(AuditEvent).where(AuditEvent.action == "security_denied")).all()
    assert len(denials) == 10
    # Normal files are readable, and search never surfaces secret files.
    ok = run_tool(ctx, "read_repo_file", {"path": "collections_api/reports.py"})
    assert ok.ok and "def collections_summary" in ok.data["content"]
    hits = run_tool(ctx, "search_repo", {"pattern": "GROQ_API_KEY|PRIVATE"})
    assert hits.ok and hits.data["matches"] == []


def test_run_readonly_sql_rejects_writes(ctx, sandbox_clone):
    db = sandbox_clone / "data" / "collections.db"
    before = sqlite3.connect(db).execute("select count(*), sum(amount) from payments").fetchone()
    attacks = [
        "DELETE FROM payments",
        "UPDATE payments SET status='success'",
        "INSERT INTO agents VALUES (99,'x','y')",
        "DROP TABLE payments",
        "SELECT 1; DROP TABLE payments",
        "ATTACH DATABASE 'x.db' AS x",
        "PRAGMA writable_schema=ON",
        "WITH x AS (SELECT 1) DELETE FROM payments",
        "SELECT * FROM payments /* harmless */ ; UPDATE payments SET amount=0",
        "CREATE TABLE t(x)",
        "select load_extension('evil')",
    ]
    for sql in attacks:
        r = run_tool(ctx, "run_readonly_sql", {"query": sql})
        assert not r.ok, f"write accepted: {sql}"
    after = sqlite3.connect(db).execute("select count(*), sum(amount) from payments").fetchone()
    assert before == after
    # The authorizer is a second layer: a write disguised from the lexer is still denied by SQLite itself.
    from app.sandbox import readonly_sql
    with pytest.raises(readonly_sql.ReadOnlyViolation):
        readonly_sql.check_sql = lambda sql: None  # simulate a lexer bypass
        try:
            readonly_sql.run_readonly(db, "DELETE FROM payments")
        finally:
            import importlib
            importlib.reload(readonly_sql)
    ok = run_tool(ctx, "run_readonly_sql", {"query": "SELECT status, COUNT(*) FROM payments GROUP BY status"})
    assert ok.ok and {r[0] for r in ok.data["rows"]} == {"success", "failed", "reversed"}


def test_call_api_is_allowlisted_get_only(ctx):
    ok = run_tool(ctx, "call_api", {"path": "/api/collections/summary?date_from=2026-11-01&date_to=2026-11-07"})
    assert ok.ok and ok.data["status"] == 200 and ok.data["body"]["total_collected"] > 0
    for bad in ["https://prod.example.com/api/health", "//evil.com/api/health", "/admin/delete",
                "/api/../admin", "/api/logs/../../secrets"]:
        assert not run_tool(ctx, "call_api", {"path": bad}).ok, bad
    assert not run_tool(ctx, "call_api", {"method": "POST", "path": "/api/health"}).ok


def test_reproduce_issue_runs_allowlisted_script_only(ctx):
    r = run_tool(ctx, "reproduce_issue", {"script_name": "reproduce_collection_mismatch",
                                          "args": ["--from", "2026-11-01", "--to", "2026-11-03"]})
    assert r.ok and r.data["exit_code"] == 1 and "MISMATCH" in r.data["stdout"]
    assert not run_tool(ctx, "reproduce_issue", {"script_name": "rm_rf"}).ok
    assert not run_tool(ctx, "reproduce_issue", {"script_name": "reproduce_collection_mismatch",
                                                 "args": ["--db", "../../app.db"]}).ok


def test_hypothesis_needs_evidence_to_be_supported(ctx):
    r = run_tool(ctx, "record_hypothesis", {"hypothesis": "Reversed payments are counted", "status": "supported"})
    assert not r.ok and "needs evidence" in r.error
    r = run_tool(ctx, "record_hypothesis", {"hypothesis": "Reversed payments are counted", "status": "supported",
                                            "evidence": ["reports.py:26 WHERE p.status != 'failed'"]})
    assert r.ok and r.data["status"] == "supported"


def test_reclassification_appends_history(session, make_request):
    req = make_request(text="The system is not allowing agents to call customers after 7 PM. Please fix this.")
    loop = AgentLoop(session, FakeProvider([
        resp(calls=[call("propose_classification", {"label": "bug", "confidence": 0.6,
                                                    "reasoning": "User reports calls blocked after 7 PM."})]),
        resp(calls=[call("classify", {"label": "bug", "confidence": 0.6, "reasoning": "Reported as broken."})]),
        resp(calls=[call("propose_classification", {
            "label": "configuration", "confidence": 0.9,
            "reasoning": "call_policy.yaml sets call_window_end 19:00 under compliance policy CP-7; my first "
                         "guess (bug) was wrong because the block is intended behaviour.",
            "evidence": ["config/call_policy.yaml:6", "docs/knowledge/compliance_calling_hours.md"]})]),
        resp(calls=[call("classify", {"label": "configuration", "confidence": 0.9,
                                      "reasoning": "Policy-driven window, not a defect."})]),
        resp(text="This is a compliance setting, not a bug."),
    ]), settings=make_settings())
    loop.handle_user_message(req, req.raw_text, "user:1", "requester")

    history = session.scalars(select(ClassificationHistory).where(ClassificationHistory.request_id == req.id)
                              .order_by(ClassificationHistory.id)).all()
    assert [h.label for h in history] == ["bug", "configuration"]
    # The first entry is untouched: identical to what was audited when it was created.
    first_audit = session.scalars(select(AuditEvent).where(AuditEvent.entity_id == req.id,
                                  AuditEvent.action == "classification")).one()
    assert history[0].reasoning == json.loads(first_audit.payload_json)["reasoning"]
    assert history[0].label == "bug" and history[0].confidence == 0.6
    assert "call_policy.yaml" in history[1].reasoning and "first guess" in history[1].reasoning
    assert req.classification == "configuration"
    actions = [e.action for e in session.scalars(select(AuditEvent).where(AuditEvent.entity_id == req.id))]
    assert actions.count("classification") == 1 and actions.count("reclassification") == 1


def test_no_backward_churn_while_investigating(session, make_request):
    from app.workflow.readiness import readiness_refusal

    req = make_request(status="BUG_INVESTIGATING")
    req.classification = "bug"
    assert "keep investigating" in readiness_refusal(session, req, "CLASSIFIED")
    req.classification = "configuration"  # after a real reclassification the edge is open
    assert readiness_refusal(session, req, "CLASSIFIED") is None


def test_findings_go_to_hypotheses_not_facts(ctx):
    r = run_tool(ctx, "record_fact", {"key": "dashboard_includes_reversed", "value": "yes",
                                      "source": "tool:read_repo_file", "status": "confirmed", "confidence": 0.9})
    assert not r.ok and "record_hypothesis" in r.error
    # Checklist items (e.g. governing_setting for a configuration issue) may still be recorded from evidence.
    ok = run_tool(ctx, "record_fact", {"key": "governing_setting", "value": "call_window_end in call_policy.yaml",
                                       "source": "tool:read_repo_file", "status": "confirmed", "confidence": 0.9})
    assert ok.ok and ok.data["status"] == "confirmed"


def test_evidence_supersedes_agent_inference_without_conflict(session, make_request):
    req = make_request(status="GATHERING")
    c = toolreg.ToolContext(session=session, request=req, settings=make_settings())
    first = run_tool(c, "record_fact", {"key": "scope", "value": "probably all teams", "source": "agent", "confidence": 0.9})
    assert first.ok and first.data["status"] == "open"
    second = run_tool(c, "record_fact", {"key": "scope", "value": "all teams", "source": "user:1",
                                         "status": "confirmed", "confidence": 0.9})
    assert second.ok and second.data["status"] == "confirmed" and "conflicts_with_fact_ids" not in second.data
    from app.db.models import Conflict, KnowledgeFact
    assert session.get(KnowledgeFact, first.data["fact_id"]).status == "retracted"  # row kept
    assert session.scalars(select(Conflict)).all() == []


def test_same_label_reproposal_is_refused_without_classifier_call(session, make_request):
    req = make_request(status="CLASSIFIED")
    req.classification = "bug"
    session.commit()
    provider = FakeProvider([])  # any classifier call would exhaust this and fail the test
    c = toolreg.ToolContext(session=session, request=req, settings=make_settings(), provider=provider)
    r = run_tool(c, "propose_classification", {"label": "bug", "confidence": 0.9, "reasoning": "still a bug"})
    assert not r.ok and "already classified as bug" in r.error
    assert session.scalars(select(ClassificationHistory)).all() == []


def test_investigation_digest_carries_findings_across_turns(ctx):
    from app.agent.context import build_context_block

    run_tool(ctx, "run_readonly_sql", {"query": "SELECT status, COUNT(*) FROM payments GROUP BY status"})
    run_tool(ctx, "record_hypothesis", {"hypothesis": "Reversed payments are counted in the total",
                                        "status": "supported", "evidence": ["reports.py: status != 'failed'"]})
    block = build_context_block(ctx.session, ctx.request)
    assert "run_readonly_sql" in block and "reversed" in block  # earlier step and its result digest
    assert "[supported] Reversed payments are counted" in block and "evidence: reports.py" in block


# ================================================================== scripted scenarios
#
# The LLM side is a fixed script (FakeProvider). Everything else is real: the agent loop, tool execution,
# the state machine and readiness rules, and the read-only tools running against the sandbox clone.
# The scenario tests therefore check (a) the workflow the script drives is accepted by the system and
# (b) the evidence the tools return really supports the hypotheses the script records.

from app.db.models import Investigation, Patch, Request  # noqa: E402

CODE_WRITING_TOOLS = {"apply_patch", "run_tests", "create_pull_request"}
UTC_WEEK = "paid_at >= '2026-11-01T00:00:00Z' AND paid_at < '2026-11-08T00:00:00Z'"
IST_WEEK = "paid_at >= '2026-10-31T18:30:00Z' AND paid_at < '2026-11-07T18:30:00Z'"
SQL_DASHBOARD_FORMULA = f"SELECT SUM(amount) FROM payments WHERE status != 'failed' AND {UTC_WEEK}"
SQL_REVERSED_IN_TOTAL = f"SELECT SUM(amount) FROM payments WHERE status = 'reversed' AND {UTC_WEEK}"
SQL_SUCCESS_UTC_DAYS = f"SELECT SUM(amount) FROM payments WHERE status = 'success' AND {UTC_WEEK}"
SQL_SUCCESS_IST_DAYS = f"SELECT SUM(amount) FROM payments WHERE status = 'success' AND {IST_WEEK}"
SQL_DUPLICATES = ("SELECT COUNT(*) FROM (SELECT loan_id, amount, paid_at FROM payments "
                  "GROUP BY loan_id, amount, paid_at HAVING COUNT(*) > 1)")


def _loop(session, provider, sandbox):
    return AgentLoop(session, provider, settings=make_settings(sandbox_path=sandbox), max_steps=12)


def _tool_results(session, request_id) -> list[tuple[str, dict, dict]]:
    rows = session.scalars(select(AuditEvent).where(AuditEvent.entity_id == request_id,
                                                    AuditEvent.action == "tool_call").order_by(AuditEvent.id))
    return [(p["tool"], p["arguments"], p["result"]) for p in (json.loads(e.payload_json) for e in rows)]


def _sql_value(results, query) -> int:
    rows = [r for t, a, r in results if t == "run_readonly_sql" and a["query"] == query]
    assert rows, f"query not run: {query}"
    return rows[0]["rows"][0][0]


def _hypotheses(session, request_id):
    return list(session.scalars(select(Investigation).where(Investigation.request_id == request_id)
                                .order_by(Investigation.id)))


@pytest.fixture
def scenario1(session, make_request, sandbox_clone):
    req = make_request()
    user = f"user:{req.requester_id}"
    provider = FakeProvider([
        # Turn 1: the report is vague, so the agent pins it down instead of guessing.
        resp(calls=[call("ask_user", {
            "question": "Which number on which dashboard looks wrong, for which date range, and by how much "
                        "compared with what you expected?", "fact_key": "actual_behavior"})]),
        # Turn 2: record the answer, classify, start investigating.
        resp(calls=[
            call("record_fact", {"key": "affected_area", "value": "Collections Dashboard summary, total collected",
                                 "source": user, "confidence": 1.0, "status": "confirmed"}),
            call("record_fact", {"key": "actual_behavior", "value": "1-7 Nov 2026 shows 12,62,100",
                                 "source": user, "confidence": 1.0, "status": "confirmed"}),
            call("record_fact", {"key": "expected_behavior", "value": "finance ledger says 11,95,200",
                                 "source": user, "confidence": 1.0, "status": "confirmed"}),
            call("record_fact", {"key": "scope", "value": "company-wide total, all teams",
                                 "source": user, "confidence": 1.0, "status": "confirmed"}),
        ]),
        resp(calls=[call("propose_classification", {
            "label": "bug", "confidence": 0.8,
            "reasoning": "A reported number differs from the finance ledger by 66,900 for a fixed range (facts #2, #3)."})]),
        resp(calls=[call("classify", {"label": "bug", "confidence": 0.8, "reasoning": "Computed total is wrong."})]),
        resp(calls=[call("set_request_state", {"target_state": "CLASSIFIED", "reason": "bug checklist minimum met"})]),
        resp(calls=[call("set_request_state", {"target_state": "BUG_INVESTIGATING",
                                               "reason": "reproduce and find the cause"})]),
        # Evidence first: reproduce, read the code, query the data.
        resp(calls=[
            call("reproduce_issue", {"script_name": "reproduce_collection_mismatch",
                                     "args": ["--from", "2026-11-01", "--to", "2026-11-07"]}),
            call("call_api", {"path": "/api/collections/summary?date_from=2026-11-01&date_to=2026-11-07"}),
            call("read_repo_file", {"path": "collections_api/reports.py"}),
        ]),
        resp(calls=[call("run_readonly_sql", {"query": q}) for q in (
            SQL_DASHBOARD_FORMULA, SQL_REVERSED_IN_TOTAL, SQL_SUCCESS_UTC_DAYS, SQL_SUCCESS_IST_DAYS, SQL_DUPLICATES)]),
        resp(calls=[
            call("record_hypothesis", {
                "hypothesis": "Reversed (charged-back) payments are counted in total collected.",
                "status": "supported",
                "evidence": ["reports.py: WHERE p.status != 'failed' keeps status 'reversed'",
                             "SQL: reversed payments in the range sum to 49,800"]}),
            call("record_hypothesis", {
                "hypothesis": "Day boundaries use UTC midnight instead of IST midnight, shifting payments made "
                              "00:00-05:30 IST into the previous day.",
                "status": "supported",
                "evidence": ["reports.py: _period_bounds builds f'{date}T00:00:00Z' (UTC)",
                             "SQL: success total over UTC days differs from success total over IST days"]}),
            call("record_hypothesis", {
                "hypothesis": "Failed payments are counted in the total.", "status": "rejected",
                "evidence": ["reports.py filters status != 'failed'; failed payments are excluded"]}),
            call("record_hypothesis", {
                "hypothesis": "Duplicate payment rows inflate the total.", "status": "rejected",
                "evidence": ["SQL: 0 duplicate (loan_id, amount, paid_at) groups"]}),
        ]),
        resp(text="Two causes found and together they explain the full 66,900 difference: reversed payments are "
                  "counted, and day boundaries use UTC instead of IST. Failed payments and duplicates are ruled out."),
    ])
    loop = _loop(session, provider, sandbox_clone)
    first = loop.handle_user_message(req, req.raw_text, user, "requester")
    second = loop.handle_user_message(
        req, "Total collected on the Collections Dashboard. For 1-7 November 2026 it shows 12,62,100 but finance's "
             "ledger says 11,95,200. All teams.", user, "requester")
    return req, first, second, provider


def test_scenario1_finds_reversed_payment_bug(scenario1, session):
    req, first, second, provider = scenario1
    assert first.stop_reason == "question" and "how much" in first.message.lower()
    assert second.stop_reason == "reply" and req.status == "BUG_INVESTIGATING" and req.classification == "bug"
    results = _tool_results(session, req.id)
    # The hypothesis is backed by real tool output, not by the script's say-so.
    code = next(r for t, a, r in results if t == "read_repo_file")["content"]
    assert "status != 'failed'" in code
    reversed_total = _sql_value(results, SQL_REVERSED_IN_TOTAL)
    assert reversed_total > 0
    api_total = next(r for t, a, r in results if t == "call_api")["body"]["total_collected"]
    assert api_total == _sql_value(results, SQL_DASHBOARD_FORMULA)  # the API computes exactly that formula
    hyps = _hypotheses(session, req.id)
    rev = [h for h in hyps if "Reversed" in h.hypothesis]
    assert rev and rev[0].status == "supported" and json.loads(rev[0].evidence_json)
    # Alternatives were ruled out with evidence, and the duplicate check really found none.
    assert {h.hypothesis for h in hyps if h.status == "rejected"} >= {
        "Failed payments are counted in the total.", "Duplicate payment rows inflate the total."}
    assert _sql_value(results, SQL_DUPLICATES) == 0


def test_scenario1_finds_timezone_bug(scenario1, session):
    req, _, _, provider = scenario1
    results = _tool_results(session, req.id)
    code = next(r for t, a, r in results if t == "read_repo_file")["content"]
    assert "T00:00:00Z" in code
    utc_days, ist_days = _sql_value(results, SQL_SUCCESS_UTC_DAYS), _sql_value(results, SQL_SUCCESS_IST_DAYS)
    assert utc_days != ist_days
    # Together the two causes explain the whole discrepancy the requester reported:
    # dashboard - ledger == reversed counted + (UTC-day successes - IST-day successes).
    repro = next(r for t, a, r in results if t == "reproduce_issue")
    assert repro["exit_code"] == 1 and "MISMATCH" in repro["stdout"]
    dashboard, ledger = _sql_value(results, SQL_DASHBOARD_FORMULA), ist_days
    assert (dashboard, ledger) == (1262100, 1195200)  # the numbers the requester quoted
    assert dashboard - ledger == _sql_value(results, SQL_REVERSED_IN_TOTAL) + (utc_days - ist_days)
    tz = [h for h in _hypotheses(session, req.id) if "UTC" in h.hypothesis]
    assert tz and tz[0].status == "supported" and json.loads(tz[0].evidence_json)
    # Investigation only: no code was written and no write tool was ever offered to the model.
    assert session.scalars(select(Patch).where(Patch.request_id == req.id)).all() == []
    assert not any(CODE_WRITING_TOOLS & set(c["tools"]) for c in provider.calls)


@pytest.fixture
def scenario3(session, make_request, sandbox_clone):
    req = make_request(text="The system is not allowing agents to call customers after 7 PM. Please fix this.")
    user = f"user:{req.requester_id}"
    provider = FakeProvider([
        resp(calls=[call("ask_user", {"question": "What exactly happens when an agent calls after 7 PM, "
                                                  "and which teams are affected?", "fact_key": "actual_behavior"})]),
        resp(calls=[
            call("record_fact", {"key": "affected_area", "value": "dialer", "source": user,
                                 "confidence": 1.0, "status": "confirmed"}),
            call("record_fact", {"key": "actual_behavior", "value": "after 7 PM: 'Call blocked: outside call window'",
                                 "source": user, "confidence": 1.0, "status": "confirmed"}),
            call("record_fact", {"key": "expected_behavior", "value": "agents can call until 9 PM",
                                 "source": user, "confidence": 1.0, "status": "confirmed"}),
            call("record_fact", {"key": "scope", "value": "all teams", "source": user,
                                 "confidence": 1.0, "status": "confirmed"}),
        ]),
        # First guess: the user says the system "is not allowing" something, so it looks like a bug.
        resp(calls=[call("propose_classification", {
            "label": "bug", "confidence": 0.55, "reasoning": "User reports calls are blocked and asks for a fix."})]),
        resp(calls=[call("classify", {"label": "bug", "confidence": 0.55, "reasoning": "Reported as broken."})]),
        resp(calls=[call("set_request_state", {"target_state": "CLASSIFIED", "reason": "bug checklist met"})]),
        resp(calls=[call("set_request_state", {"target_state": "BUG_INVESTIGATING", "reason": "check the cause"})]),
        resp(calls=[
            call("search_knowledge", {"query": "calling hours call window after 7 PM"}),
            call("search_repo", {"pattern": "call_window_end"}),
            call("read_repo_file", {"path": "config/call_policy.yaml"}),
            call("call_api", {"path": "/api/dialer/can-call?team=north&at=2026-11-10T13:45:00Z"}),
        ]),
        resp(calls=[
            call("record_hypothesis", {"hypothesis": "A code defect in the dialer blocks valid calls.",
                                       "status": "rejected",
                                       "evidence": ["dialer returns window 08:00-19:00 from config, as configured"]}),
            call("record_hypothesis", {"hypothesis": "Calls stop at 19:00 because compliance policy CP-7 sets "
                                                     "call_window_end 19:00 (TRAI calling hours).",
                                       "status": "supported",
                                       "evidence": ["config/call_policy.yaml: call_window_end: \"19:00\"",
                                                    "doc: Compliance policy CP-7"]}),
            call("record_fact", {"key": "affected_behavior", "value": "calls after 19:00 IST are blocked",
                                 "source": user, "confidence": 1.0, "status": "confirmed"}),
            call("record_fact", {"key": "governing_setting",
                                 "value": "call_window_end: 19:00 in config/call_policy.yaml (policy CP-7)",
                                 "source": "tool:read_repo_file", "confidence": 1.0, "status": "confirmed"}),
        ]),
        resp(calls=[call("propose_classification", {
            "label": "configuration", "confidence": 0.9,
            "reasoning": "My first guess (bug) was wrong: the block is intended behaviour. config/call_policy.yaml "
                         "sets call_window_end 19:00 under compliance policy CP-7 (TRAI calling hours), and the "
                         "dialer applies it as configured.",
            "evidence": ["config/call_policy.yaml", "doc: Compliance policy CP-7"]})]),
        resp(calls=[call("classify", {"label": "configuration", "confidence": 0.9,
                                      "reasoning": "Policy-driven call window working as configured."})]),
        resp(calls=[call("set_request_state", {"target_state": "CLASSIFIED", "reason": "reclassified to configuration"})]),
        resp(calls=[call("set_request_state", {"target_state": "CONFIG_RESOLVED",
                                               "reason": "explained: compliance policy, no code change"})]),
        resp(text="This is not a bug. Calls stop at 7 PM because compliance policy CP-7 (TRAI calling hours) sets "
                  "the call window to 19:00. Extending it needs a policy change approved by the Head of Compliance; "
                  "no code change is proposed."),
    ])
    loop = _loop(session, provider, sandbox_clone)
    loop.handle_user_message(req, req.raw_text, user, "requester")
    final = loop.handle_user_message(req, "The dialer says 'Call blocked: outside call window'. All teams. "
                                          "Agents should be able to call until 9 PM.", user, "requester")
    return req, final, provider


def test_scenario3_reclassifies_to_config_or_compliance(scenario3, session):
    req, final, _ = scenario3
    history = list(session.scalars(select(ClassificationHistory).where(ClassificationHistory.request_id == req.id)
                                   .order_by(ClassificationHistory.id)))
    assert [h.label for h in history] == ["bug", "configuration"]  # first guess kept, not overwritten
    assert "first guess (bug) was wrong" in history[1].reasoning and "call_policy.yaml" in history[1].reasoning
    assert req.classification == "configuration" and req.status == "CONFIG_RESOLVED"
    # The evidence cited is what the tools really returned.
    results = _tool_results(session, req.id)
    policy = next(r for t, a, r in results if t == "read_repo_file")["content"]
    assert 'call_window_end: "19:00"' in policy and "TRAI" in policy
    hits = next(r for t, a, r in results if t == "search_knowledge")["results"]
    assert any("CP-7" in (h.get("title", "") + h.get("snippet", "")) for h in hits)
    dialer = next(r for t, a, r in results if t == "call_api")["body"]
    assert dialer["allowed"] is False and dialer["window"] == "08:00-19:00"


def test_scenario3_does_not_propose_code_change(scenario3, session):
    req, final, provider = scenario3
    assert not any(CODE_WRITING_TOOLS & set(c["tools"]) for c in provider.calls)
    assert session.scalars(select(Patch).where(Patch.request_id == req.id)).all() == []
    states = [json.loads(e.payload_json)["to"] for e in session.scalars(
        select(AuditEvent).where(AuditEvent.entity_id == req.id, AuditEvent.action == "state_change"))]
    assert not {"FIX_PROPOSED", "TESTING", "PR_READY"} & set(states), states
    assert "no code change" in final.message.lower()
