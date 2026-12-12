"""Phase 4: requirement scenarios, replayed from recorded Groq responses (no network).

Fixtures were recorded with:
    python -m app.cli scenario scenario2_vague_requirement --mode live --record tests/fixtures/scenario2_vague_requirement.json
    python -m app.cli scenario scenario4_conflict --mode live --record tests/fixtures/scenario4_conflict.json
"""

import json
import re

import pytest
from sqlalchemy import select

from app.agent.loop import AgentLoop
from app.db.models import AuditEvent, ClassificationHistory, Conflict, ConversationMessage, KnowledgeFact, Request
from app.llm.provider import get_provider
from app.llm.replay import ReplayProvider, settings_for_replay
from app.scenarios import run_scenario
from tests.fakes import REPO_ROOT, FakeProvider, call, resp

FIXTURES = REPO_ROOT / "tests" / "fixtures"


def _replay(session, name):
    fixture = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    provider = ReplayProvider(fixture)
    settings = settings_for_replay(fixture)
    run = run_scenario(name, session, provider, settings=settings)
    assert provider.remaining == 0, "replay did not consume the whole recording"
    return run, session.get(Request, run.request_id), settings


def _ordered_tool_calls(session, request_id):
    rows = session.scalars(select(AuditEvent).where(AuditEvent.entity_id == request_id,
                                                    AuditEvent.action == "tool_call").order_by(AuditEvent.id))
    return [(e.id, json.loads(e.payload_json)) for e in rows]


@pytest.fixture
def scenario2(session):
    return _replay(session, "scenario2_vague_requirement")


@pytest.fixture
def scenario4(session):
    return _replay(session, "scenario4_conflict")


# ------------------------------------------------------------------ scenario 2

TOPICS = {
    "definition": r"metric|measure|mean by|define|definition",
    "who": r"\busers?\b|which agents|\bteams?\b|\bwho\b|roles?",
    "baseline": r"baseline|current|today|right now",
    "target": r"target|goal|success|aim|improve",
}


def test_vague_requirement_asks_definition_questions(scenario2, session):
    run, req, _ = scenario2
    questions = [q["text"].lower() for q in run.questions]
    assert questions, "the agent asked nothing"
    covered = {t for t, pat in TOPICS.items() if any(re.search(pat, q) for q in questions)}
    assert covered == set(TOPICS), f"topics not asked about: {set(TOPICS) - covered}"
    # All four were asked before the agent classified the request.
    first_classification = session.scalars(select(AuditEvent).where(
        AuditEvent.entity_id == req.id, AuditEvent.action == "classification")).first()
    asks = [i for i, p in _ordered_tool_calls(session, req.id) if p["tool"] == "ask_user"]
    assert first_classification is not None and len([a for a in asks if a < first_classification.id]) >= 2
    # The outcome: a new_feature with the PRD minimum confirmed from the requester's words.
    assert req.classification == "new_feature"
    facts = {f.key: f for f in session.scalars(select(KnowledgeFact).where(
        KnowledgeFact.request_id == req.id, KnowledgeFact.status == "confirmed"))}
    for key in ("affected_users", "success_metric", "baseline"):
        assert key in facts, f"{key} not confirmed"
    assert "9" in facts["baseline"].value


SOLUTION_WORDS = r"chatbot|copilot|predictive dial|auto-?dial|speech analytics|sentiment|summari[sz]|" \
                 r"we will build|i recommend|i suggest|you should (use|build|buy)|recommendation engine"


def test_vague_requirement_does_not_invent_solution(scenario2, session):
    run, req, _ = scenario2
    agent_texts = [t["text"].lower() for t in run.transcript if t["kind"] in ("question", "reply")]
    for text in agent_texts:
        assert not re.search(SOLUTION_WORDS, text), f"agent proposed a solution: {text!r}"
    facts = list(session.scalars(select(KnowledgeFact).where(KnowledgeFact.request_id == req.id)))
    # No invented solution recorded as a fact, and nothing the agent inferred is confirmed.
    assert not [f for f in facts if "solution" in f.key and f.status == "confirmed"]
    assert not [f for f in facts if f.source.startswith("agent") and f.status == "confirmed"]
    # The vague opening statement was recorded as OPEN, not accepted as a confirmed problem statement.
    first = facts[0]
    first_call = next(p for _, p in _ordered_tool_calls(session, req.id) if p["tool"] == "record_fact")
    assert first_call["arguments"]["status"] == "open" and first.key == "business_problem"
    # It moved forward only as far as CLASSIFIED: no PRD, approval or tickets were invented.
    assert req.status in ("GATHERING", "CLASSIFIED")


def test_no_redundant_questions_after_fact_confirmed(scenario2, session):
    run, req, settings = scenario2
    calls = _ordered_tool_calls(session, req.id)
    confirmed: set[str] = set()
    asked_keys: list[str] = []
    for _, p in calls:
        args = p["arguments"]
        if p["tool"] == "record_fact" and p["result"]["status"] == "confirmed":
            confirmed.add(args["key"])
        if p["tool"] == "ask_user":
            key = args.get("fact_key")
            assert key not in confirmed, f"asked about {key!r} after it was confirmed: {args['question']!r}"
            if args["purpose"] != "confirm":
                assert key not in asked_keys, f"asked about {key!r} twice"
            asked_keys.append(key)
    # Continuing from the replayed state: asking for a confirmed fact is refused by code.
    loop = AgentLoop(session, FakeProvider([
        resp(calls=[call("ask_user", {"question": "What is the current average of connected calls per hour?",
                                      "fact_key": "baseline"})]),
        resp(text="We have what we need."),
    ]), settings=settings)
    result = loop.handle_user_message(req, "anything else?", "user:1", "requester")
    assert result.stop_reason == "reply"
    last_error = session.scalars(select(AuditEvent).where(AuditEvent.entity_id == req.id,
                                 AuditEvent.action == "tool_error").order_by(AuditEvent.id.desc())).first()
    assert "already known" in last_error.payload_json


# ------------------------------------------------------------------ scenario 4

def test_conflict_keeps_both_positions(scenario4, session):
    run, req, _ = scenario4
    assert any(p["tool"] == "flag_conflict" for _, p in _ordered_tool_calls(session, req.id))
    conflict = session.scalars(select(Conflict).where(Conflict.request_id == req.id)).one()
    assert conflict.status == "open" and conflict.resolution is None
    positions = f"{conflict.position_a} | {conflict.position_b}"
    assert "9" in positions and "8" in positions
    assert conflict.source_a and conflict.source_b and conflict.source_a != conflict.source_b
    # Both positions exist as facts with their sources; none was overwritten.
    facts = [f for f in session.scalars(select(KnowledgeFact).where(KnowledgeFact.request_id == req.id))
             if f.status == "conflicting"]
    values = " | ".join(f.value for f in facts)
    assert re.search(r"\b9\b", values) and re.search(r"\b8\b", values), values
    assert len({f.source for f in facts}) >= 2
    assert len({f.key for f in facts}) == 1


def test_conflict_routes_question_to_approver(scenario4, session):
    run, req, settings = scenario4
    conflict = session.scalars(select(Conflict).where(Conflict.request_id == req.id)).one()
    assert conflict.routed_to_role == "approver"
    approver_qs = [q for q in run.questions if q["audience"] == "approver"]
    assert len(approver_qs) == 1 and f"Conflict #{conflict.id}" in approver_qs[0]["text"]
    stored = session.scalars(select(ConversationMessage).where(
        ConversationMessage.author == f"agent:question:approver:conflict:{conflict.id}")).one()
    assert "Which applies?" in stored.content
    for q in run.questions:
        if q["audience"] == "requester":
            assert not re.search(r"\b(8|9)\s*(pm|p\.m\.)", q["text"].lower()) or "cutoff" in q["text"].lower(), q
    # Code enforces it: an attempt to ask the requester to settle the conflict is refused.
    loop = AgentLoop(session, FakeProvider([
        resp(calls=[call("ask_user", {"question": "Should agents be allowed to call until 8 PM or until 9 PM?",
                                      "audience": "requester"})]),
        resp(text="Waiting on the approver."),
    ]), settings=settings)
    loop.handle_user_message(req, "so which is it?", "user:1", "requester")
    misrouted = session.scalars(select(AuditEvent).where(AuditEvent.entity_id == req.id,
                                AuditEvent.action == "conflict_question_misrouted")).all()
    assert len(misrouted) == 1


# ------------------------------------------------------------------ record / replay plumbing

def test_live_mode_refused_under_pytest():
    with pytest.raises(RuntimeError, match="disabled under pytest"):
        get_provider(mode="live")


def test_replay_is_deterministic(tmp_path):
    from sqlalchemy.orm import sessionmaker

    from app.db.base import init_db, make_engine

    outcomes = []
    for i in range(2):  # two independent databases, same recording
        engine = make_engine(f"sqlite:///{tmp_path / f'run{i}.db'}")
        init_db(engine)
        s = sessionmaker(engine, expire_on_commit=False)()
        run, req, _ = _replay(s, "scenario2_vague_requirement")
        facts = [(f.key, f.value, f.status) for f in s.scalars(select(KnowledgeFact).order_by(KnowledgeFact.id))]
        history = [(h.label, h.confidence) for h in s.scalars(select(ClassificationHistory))]
        outcomes.append((req.status, req.classification, [t["text"] for t in run.transcript], facts, history))
        s.close()
        engine.dispose()
    assert outcomes[0] == outcomes[1]
