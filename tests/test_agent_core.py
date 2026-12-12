"""Phase 3: provider layer, tool registry and agent loop. No network: FakeProvider / FakeGroqClient."""

import json
import re

import groq
import pytest
from sqlalchemy import select

from app.agent.loop import AgentLoop
from app.db.models import AuditEvent, ConversationMessage, KnowledgeFact
from app.llm.groq_provider import GroqProvider
from app.llm.provider import LLMRetriesExhausted
from tests.fakes import (
    REPO_ROOT, FakeGroqClient, FakeProvider, call, groq_completion, groq_status_error, resp, make_settings,
)


def _actions(session, request_id):
    return [e.action for e in session.scalars(
        select(AuditEvent).where(AuditEvent.entity_id == request_id, AuditEvent.entity_type == "request")
        .order_by(AuditEvent.id))]


def _events(session, request_id, action):
    return list(session.scalars(select(AuditEvent).where(
        AuditEvent.entity_id == request_id, AuditEvent.entity_type == "request", AuditEvent.action == action)
        .order_by(AuditEvent.id)))


def _loop(session, script, **kw):
    provider = FakeProvider(script)
    return AgentLoop(session, provider, settings=make_settings(**kw)), provider


def test_malformed_tool_json_is_recorded_not_crashed(session, make_request):
    # Provider level: the Groq adapter turns bad JSON into a ToolCall with parse_error.
    client = FakeGroqClient([groq_completion(tool_calls=[("c1", "record_fact", '{"key": "scope", "value": ')])])
    parsed = GroqProvider(client=client, sleep=lambda s: None).complete("s", [{"role": "user", "content": "x"}],
                                                                       None, "m", 50)
    assert parsed.tool_calls[0].arguments is None
    assert "malformed JSON" in parsed.tool_calls[0].parse_error

    # Loop level: the error is audited and returned to the model, which retries successfully.
    req = make_request()
    good = {"key": "affected_area", "value": "collection dashboard", "source": "requester",
            "confidence": 0.9, "status": "confirmed"}
    loop, provider = _loop(session, [
        resp(calls=[call("record_fact", '{"key": "affected_area", "value": ')]),
        resp(calls=[call("record_fact", good)]),
        resp(text="Thanks, noted."),
    ])
    result = loop.handle_user_message(req, "The collection dashboard is wrong", "user:1", "requester")

    assert result.stop_reason == "reply"
    errors = _events(session, req.id, "tool_error")
    assert len(errors) == 1 and json.loads(errors[0].payload_json)["kind"] == "malformed_arguments"
    tool_msg = provider.calls[1]["messages"][-1]
    assert tool_msg["role"] == "tool" and "malformed JSON" in tool_msg["content"]
    assert session.scalars(select(KnowledgeFact)).one().key == "affected_area"


def test_unknown_tool_is_rejected_and_logged(session, make_request):
    req = make_request()
    loop, provider = _loop(session, [
        resp(calls=[call("deploy_to_production", {"branch": "main"})]),
        resp(text="I can't deploy; I can only work in the sandbox."),
    ])
    result = loop.handle_user_message(req, "ship it", "user:1", "requester")

    assert result.stop_reason == "reply"
    rejected = _events(session, req.id, "tool_rejected")
    assert len(rejected) == 1
    payload = json.loads(rejected[0].payload_json)
    assert payload["tool"] == "deploy_to_production" and "unknown tool" in payload["error"]
    assert "unknown tool" in provider.calls[1]["messages"][-1]["content"]


def test_step_limit_stops_loop(session, make_request):
    req = make_request()
    script = [resp(calls=[call("search_knowledge", {"query": f"dashboard numbers {i}"})]) for i in range(20)]
    loop, provider = _loop(session, script)
    result = loop.handle_user_message(req, "numbers are wrong", "user:1", "requester")

    assert result.stop_reason == "step_limit"
    assert result.steps == 8
    assert len(provider.calls) == 8
    assert "Stopped after 8 steps" in result.message
    assert _actions(session, req.id)[-1] == "loop_stopped"


def test_token_budget_stops_loop(session, make_request):
    req = make_request()
    script = [resp(calls=[call("search_knowledge", {"query": "dashboard"})], tin=500, tout=100) for _ in range(10)]
    loop, provider = _loop(session, script, token_budget_per_request=1000)
    result = loop.handle_user_message(req, "numbers are wrong", "user:1", "requester")

    assert result.stop_reason == "token_budget"
    assert len(provider.calls) == 2  # 600 + 600 >= 1000: no third call
    assert result.tokens_used == 1200
    assert "budget" in result.message
    # The next user message is also refused without calling the model.
    again = loop.handle_user_message(req, "hello?", "user:1", "requester")
    assert again.stop_reason == "token_budget" and len(provider.calls) == 2


def test_ask_user_blocks_duplicate_question(session, make_request):
    req = make_request()
    loop, provider = _loop(session, [
        resp(calls=[call("ask_user", {"question": "Which date range are you looking at?", "fact_key": "scope"})]),
        # Next turn: a rephrased duplicate is refused; the model then asks something new.
        resp(calls=[call("ask_user", {"question": "What date range are you looking at on the dashboard?"})]),
        resp(calls=[call("ask_user", {"question": "Which number looks wrong, and what did you expect it to be?",
                                      "fact_key": "actual_behavior"})]),
    ])
    r1 = loop.handle_user_message(req, "Dashboard numbers are off", "user:1", "requester")
    assert r1.stop_reason == "question"
    r2 = loop.handle_user_message(req, "Last week", "user:1", "requester")
    assert r2.stop_reason == "question" and r2.message.startswith("Which number")

    refusal = [e for e in _events(session, req.id, "tool_error") if "similar question" in e.payload_json]
    assert len(refusal) == 1
    asked = session.scalars(select(ConversationMessage).where(
        ConversationMessage.author.like("agent:question%"))).all()
    assert [m.content for m in asked] == ["Which date range are you looking at?",
                                          "Which number looks wrong, and what did you expect it to be?"]

    # Once a fact is confirmed, asking for it is refused too.
    session.add(KnowledgeFact(request_id=req.id, key="affected_area", value="collection dashboard",
                              source="requester", confidence=0.9, status="confirmed"))
    session.commit()
    loop2, _ = _loop(session, [
        resp(calls=[call("ask_user", {"question": "Which screen is affected?", "fact_key": "affected_area"})]),
        resp(text="ok"),
    ])
    loop2.handle_user_message(req, "the collection one", "user:1", "requester")
    assert any("already known" in e.payload_json for e in _events(session, req.id, "tool_error"))


def test_set_request_state_validated_by_state_machine(session, make_request):
    req = make_request()
    loop, provider = _loop(session, [
        # Illegal edge: GATHERING -> PR_READY.
        resp(calls=[call("set_request_state", {"target_state": "PR_READY", "reason": "I fixed it"})]),
        # Legal edge but not earned: no classification yet.
        resp(calls=[call("set_request_state", {"target_state": "CLASSIFIED", "reason": "seems clear"})]),
        resp(text="I need more information first."),
    ])
    loop.handle_user_message(req, "dashboard is wrong", "user:1", "requester")

    assert req.status == "GATHERING"
    rejected = [json.loads(e.payload_json) for e in _events(session, req.id, "transition_rejected")]
    assert [r["to"] for r in rejected] == ["PR_READY", "CLASSIFIED"]
    assert "not an allowed transition" in rejected[0]["refusal"]
    assert "propose_classification" in rejected[1]["refusal"]
    # The only state change on record is the deterministic NEW -> GATHERING.
    changes = [json.loads(e.payload_json) for e in _events(session, req.id, "state_change")]
    assert changes == [{"from": "NEW", "to": "GATHERING", "reason": "first message received"}]

    # After a classification, the same proposal is accepted.
    loop2, _ = _loop(session, [
        resp(calls=[call("propose_classification", {"label": "bug", "confidence": 0.7,
                                                    "reasoning": "Reported numbers disagree with expectation."})]),
        resp(calls=[call("classify", {"label": "bug", "confidence": 0.7, "reasoning": "Numbers mismatch."})],
             model="fake-classifier"),
        resp(calls=[call("set_request_state", {"target_state": "CLASSIFIED", "reason": "classified as bug"})]),
        resp(text="Classified as a bug."),
    ])
    loop2.handle_user_message(req, "the totals don't match finance", "user:1", "requester")
    assert req.status == "CLASSIFIED" and req.classification == "bug"


def test_retry_on_429_then_success():
    delays: list[float] = []
    rate_limited = groq_status_error(groq.RateLimitError, 429, {"error": {"message": "rate limit"}})
    server_err = groq_status_error(groq.InternalServerError, 503)
    client = FakeGroqClient([rate_limited, server_err, groq_completion(content="hi", prompt_tokens=7)])
    provider = GroqProvider(client=client, sleep=delays.append, base_delay=0.5)

    out = provider.complete("sys", [{"role": "user", "content": "hello"}], None, "some-model", 20)

    assert out.text == "hi" and out.attempts == 3 and out.input_tokens == 7
    assert len(client.requests) == 3
    assert 0.5 <= delays[0] < 0.7 and 1.0 <= delays[1] < 1.2  # exponential backoff
    assert [r["error"] for r in provider.retry_log] == ["RateLimitError", "InternalServerError"]

    # Four transient failures in a row: give up with a clear error after exactly 4 attempts.
    client = FakeGroqClient([rate_limited] * 4)
    with pytest.raises(LLMRetriesExhausted) as exc:
        GroqProvider(client=client, sleep=lambda s: None).complete("s", [], None, "m", 10)
    assert exc.value.attempts == 4 and len(client.requests) == 4

    # Non-transient errors are not retried.
    client = FakeGroqClient([groq_status_error(groq.AuthenticationError, 401)])
    with pytest.raises(Exception):
        GroqProvider(client=client, sleep=lambda s: None).complete("s", [], None, "m", 10)
    assert len(client.requests) == 1


def test_groq_payload_uses_openai_tool_format():
    client = FakeGroqClient([groq_completion(tool_calls=[("c1", "search_knowledge", '{"query": "x"}')])])
    from app.agent.tools import specs

    out = GroqProvider(client=client, sleep=lambda s: None).complete(
        "sys", [{"role": "user", "content": "q"}], specs(["search_knowledge"]), "m", 50)
    tool = client.requests[0]["tools"][0]
    assert tool["type"] == "function"
    assert set(tool["function"]) == {"name", "description", "parameters"}
    assert tool["function"]["parameters"]["properties"]["query"]["type"] == "string"
    assert client.requests[0]["messages"][0] == {"role": "system", "content": "sys"}
    assert out.tool_calls[0].arguments == {"query": "x"}


def test_only_groq_provider_imports_groq_sdk():
    offenders = []
    for py in (REPO_ROOT / "app").rglob("*.py"):
        src = py.read_text(encoding="utf-8")
        if re.search(r"^\s*(import groq|from groq\b)", src, re.M) and py.name != "groq_provider.py":
            offenders.append(str(py))
    assert not offenders


def test_no_model_names_hardcoded_in_app():
    pattern = re.compile(r"(llama|mixtral|gemma|qwen|gpt-oss|deepseek|kimi)[-\w./]*", re.I)
    offenders = []
    for py in (REPO_ROOT / "app").rglob("*.py"):
        for m in pattern.finditer(py.read_text(encoding="utf-8")):
            offenders.append(f"{py.name}: {m.group(0)}")
    assert not offenders


def test_retry_honours_groq_wait_hint():
    from app.llm.groq_provider import retry_after_seconds

    hinted = groq_status_error(groq.RateLimitError, 429,
                               {"error": {"message": "Rate limit reached ... Please try again in 11.52s."}})
    assert retry_after_seconds(hinted) == pytest.approx(11.52)
    delays: list[float] = []
    client = FakeGroqClient([hinted, groq_completion(content="ok")])
    GroqProvider(client=client, sleep=delays.append).complete("s", [], None, "m", 10)
    assert delays and delays[0] >= 11.52
