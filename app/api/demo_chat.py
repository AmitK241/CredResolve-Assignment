"""Offline replay/scripted providers for the frontend 'Try it' chat.

Never calls Groq or any network endpoint: uses ReplayProvider for recorded fixtures
and ScriptedProvider / deterministic offline responses for the other demo prompts and
custom user inputs. All tool calls, classification history, state transitions and audit
events still run through the real AgentLoop.
"""

import json
import re
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import PROJECT_ROOT, Settings
from app.db.models import AuditEvent, ConversationMessage, Request
from app.llm.provider import LLMProvider, LLMResponse, ToolCall
from app.llm.replay import ReplayProvider, settings_for_replay
from app.llm.scripted import ScriptedProvider

FIXTURES_DIR = PROJECT_ROOT / "tests" / "fixtures"

PROMPT_SCENARIO_1 = "the collection dashboard is showing incorrect numbers."
PROMPT_SCENARIO_2 = "we need ai to improve agent productivity."
PROMPT_SCENARIO_3 = "the system is not allowing agents to call customers after 7 pm. please fix this."


def _tc(name: str, args: dict[str, Any]) -> ToolCall:
    return ToolCall(f"demo_{uuid.uuid4().hex[:8]}", name, args, json.dumps(args))


def _resp(text: str | None = None, calls: list[ToolCall] | None = None, model: str = "scripted-offline") -> LLMResponse:
    return LLMResponse(
        text=text,
        tool_calls=list(calls or []),
        input_tokens=120,
        output_tokens=40,
        provider="scripted",
        model=model,
        latency_ms=1,
    )


def _scenario1_script(user_actor: str) -> list[LLMResponse]:
    utc_week = "paid_at >= '2026-11-01T00:00:00Z' AND paid_at < '2026-11-08T00:00:00Z'"
    ist_week = "paid_at >= '2026-10-31T18:30:00Z' AND paid_at < '2026-11-07T18:30:00Z'"
    queries = [
        f"SELECT SUM(amount) FROM payments WHERE status != 'failed' AND {utc_week}",
        f"SELECT SUM(amount) FROM payments WHERE status = 'reversed' AND {utc_week}",
        f"SELECT SUM(amount) FROM payments WHERE status = 'success' AND {utc_week}",
        f"SELECT SUM(amount) FROM payments WHERE status = 'success' AND {ist_week}",
        "SELECT COUNT(*) FROM (SELECT loan_id, amount, paid_at FROM payments GROUP BY loan_id, amount, paid_at HAVING COUNT(*) > 1)",
    ]
    return [
        _resp(calls=[_tc("ask_user", {
            "question": "Which number on which dashboard looks wrong, for which date range, and by how much compared with what you expected?",
            "fact_key": "actual_behavior",
        })]),
        _resp(calls=[
            _tc("record_fact", {"key": "affected_area", "value": "Collections Dashboard summary, total collected", "source": user_actor, "confidence": 1.0, "status": "confirmed"}),
            _tc("record_fact", {"key": "actual_behavior", "value": "1-7 Nov 2026 shows 12,62,100", "source": user_actor, "confidence": 1.0, "status": "confirmed"}),
            _tc("record_fact", {"key": "expected_behavior", "value": "finance ledger says 11,95,200", "source": user_actor, "confidence": 1.0, "status": "confirmed"}),
            _tc("record_fact", {"key": "scope", "value": "company-wide total, all teams", "source": user_actor, "confidence": 1.0, "status": "confirmed"}),
        ]),
        _resp(calls=[_tc("propose_classification", {
            "label": "bug",
            "confidence": 0.85,
            "reasoning": "A reported dashboard total differs from the finance ledger by 66,900 for 1-7 Nov 2026.",
        })]),
        _resp(calls=[_tc("classify", {"label": "bug", "confidence": 0.85, "reasoning": "Computed total disagrees with ledger."})], model="scripted-classifier"),
        _resp(calls=[_tc("set_request_state", {"target_state": "CLASSIFIED", "reason": "bug checklist minimum met"})]),
        _resp(calls=[_tc("set_request_state", {"target_state": "BUG_INVESTIGATING", "reason": "reproduce and investigate the discrepancy"})]),
        _resp(calls=[
            _tc("reproduce_issue", {"script_name": "reproduce_collection_mismatch", "args": ["--from", "2026-11-01", "--to", "2026-11-07"]}),
            _tc("call_api", {"path": "/api/collections/summary?date_from=2026-11-01&date_to=2026-11-07"}),
            _tc("read_repo_file", {"path": "collections_api/reports.py"}),
        ]),
        _resp(calls=[_tc("run_readonly_sql", {"query": q}) for q in queries]),
        _resp(calls=[
            _tc("record_hypothesis", {
                "hypothesis": "Reversed (charged-back) payments are counted in total collected.",
                "status": "supported",
                "evidence": ["reports.py: WHERE p.status != 'failed' keeps status 'reversed'", "SQL: reversed payments in range sum to 49,800"],
            }),
            _tc("record_hypothesis", {
                "hypothesis": "Day boundaries use UTC midnight instead of IST midnight, shifting 00:00-05:30 IST payments.",
                "status": "supported",
                "evidence": ["reports.py: _period_bounds builds UTC midnight bounds", "SQL: UTC-day total differs from IST-day total"],
            }),
            _tc("record_hypothesis", {
                "hypothesis": "Failed payments are counted in the total.",
                "status": "rejected",
                "evidence": ["reports.py filters status != 'failed'"],
            }),
            _tc("record_hypothesis", {
                "hypothesis": "Duplicate payment rows inflate the total.",
                "status": "rejected",
                "evidence": ["SQL: 0 duplicate (loan_id, amount, paid_at) groups"],
            }),
        ]),
        _resp(text=(
            "Investigation complete (scripted offline mode against real sandbox tools): "
            "two causes explain the full +66,900 discrepancy — reversed payments are counted "
            "(WHERE p.status != 'failed') and day boundaries use UTC midnight instead of IST midnight. "
            "Failed payments and duplicate rows were ruled out."
        )),
    ]


def _scenario3_script(user_actor: str) -> list[LLMResponse]:
    return [
        _resp(calls=[_tc("ask_user", {
            "question": "What exactly happens when an agent calls after 7 PM, and which teams are affected?",
            "fact_key": "actual_behavior",
        })]),
        _resp(calls=[
            _tc("record_fact", {"key": "affected_area", "value": "dialer", "source": user_actor, "confidence": 1.0, "status": "confirmed"}),
            _tc("record_fact", {"key": "actual_behavior", "value": "after 7 PM: 'Call blocked: outside call window'", "source": user_actor, "confidence": 1.0, "status": "confirmed"}),
            _tc("record_fact", {"key": "expected_behavior", "value": "agents can call until 9 PM", "source": user_actor, "confidence": 1.0, "status": "confirmed"}),
            _tc("record_fact", {"key": "scope", "value": "all teams", "source": user_actor, "confidence": 1.0, "status": "confirmed"}),
        ]),
        _resp(calls=[_tc("propose_classification", {
            "label": "bug",
            "confidence": 0.55,
            "reasoning": "User reports calls are blocked after 7 PM and asks for a fix.",
        })]),
        _resp(calls=[_tc("classify", {"label": "bug", "confidence": 0.55, "reasoning": "Reported as broken behaviour."})], model="scripted-classifier"),
        _resp(calls=[_tc("set_request_state", {"target_state": "CLASSIFIED", "reason": "bug checklist met"})]),
        _resp(calls=[_tc("set_request_state", {"target_state": "BUG_INVESTIGATING", "reason": "check dialer code and policy"})]),
        _resp(calls=[
            _tc("search_knowledge", {"query": "calling hours call window after 7 PM"}),
            _tc("search_repo", {"pattern": "call_window_end"}),
            _tc("read_repo_file", {"path": "config/call_policy.yaml"}),
            _tc("call_api", {"path": "/api/dialer/can-call?team=north&at=2026-11-10T13:45:00Z"}),
        ]),
        _resp(calls=[
            _tc("record_hypothesis", {
                "hypothesis": "A code defect in the dialer blocks valid calls.",
                "status": "rejected",
                "evidence": ["dialer returns window 08:00-19:00 from config as designed"],
            }),
            _tc("record_hypothesis", {
                "hypothesis": "Calls stop at 19:00 because compliance policy CP-7 sets call_window_end to 19:00.",
                "status": "supported",
                "evidence": ["config/call_policy.yaml: call_window_end: \"19:00\"", "doc: Compliance policy CP-7"],
            }),
            _tc("record_fact", {"key": "affected_behavior", "value": "calls after 19:00 IST are blocked", "source": user_actor, "confidence": 1.0, "status": "confirmed"}),
            _tc("record_fact", {"key": "governing_setting", "value": "call_window_end: 19:00 in config/call_policy.yaml (policy CP-7)", "source": "tool:read_repo_file", "confidence": 1.0, "status": "confirmed"}),
        ]),
        _resp(calls=[_tc("propose_classification", {
            "label": "configuration",
            "confidence": 0.9,
            "reasoning": "First guess (bug) was wrong: config/call_policy.yaml sets call_window_end 19:00 under compliance policy CP-7 (TRAI calling hours).",
            "evidence": ["config/call_policy.yaml", "doc: Compliance policy CP-7"],
        })]),
        _resp(calls=[_tc("classify", {"label": "configuration", "confidence": 0.9, "reasoning": "Policy-driven call window working as configured."})], model="scripted-classifier"),
        _resp(calls=[_tc("set_request_state", {"target_state": "CLASSIFIED", "reason": "reclassified to configuration"})]),
        _resp(calls=[_tc("set_request_state", {"target_state": "CONFIG_RESOLVED", "reason": "explained: compliance policy, no code change"})]),
        _resp(text=(
            "This is not a bug (scripted offline mode). Calls stop at 7 PM because compliance policy CP-7 "
            "(TRAI calling hours) sets call_window_end to 19:00 in config/call_policy.yaml. "
            "Extending it requires Head of Compliance approval; no code change is proposed."
        )),
    ]


def _guess_label(text: str) -> tuple[str, float, str]:
    low = text.lower()
    if any(w in low for w in ("duplicate", "same as", "already reported")):
        return "duplicate", 0.75, "Requester describes a duplicate of an existing report."
    if any(w in low for w in ("policy", "setting", "config", "permission", "after 7", "compliance")):
        return "configuration", 0.8, "Request relates to a policy or configuration setting."
    if any(w in low for w in ("error", "wrong", "broken", "bug", "incorrect", "fail", "crash", "mismatch")):
        return "bug", 0.8, "Describes existing functionality producing an unexpected or incorrect result."
    if any(w in low for w in ("improve", "add filter", "faster", "enhance", "existing")):
        return "enhancement", 0.75, "Requests a change or improvement to an existing capability."
    return "new_feature", 0.75, "Describes a new capability or business need."


class FallbackOfflineProvider:
    """Deterministic offline provider for arbitrary user messages (zero network calls)."""

    name = "scripted"

    def __init__(self, session: Session, request: Request, user_actor: str):
        self.session = session
        self.request = request
        self.user_actor = user_actor

    def complete(self, system, messages, tools, model, max_tokens, tool_choice=None) -> LLMResponse:
        if tool_choice == "classify":
            m = re.search(r"<reasoner_proposal[^>]*>\s*(\{.*?\})\s*</reasoner_proposal>", messages[-1]["content"], re.S)
            proposal = json.loads(m.group(1)) if m else {"label": "new_feature", "confidence": 0.7, "reasoning": "Offline scripted classification."}
            return _resp(calls=[_tc("classify", {
                "label": proposal["label"],
                "confidence": proposal["confidence"],
                "reasoning": proposal["reasoning"],
            })], model="scripted-classifier")

        last = messages[-1]
        user_msgs = self.session.scalars(
            select(ConversationMessage).where(ConversationMessage.request_id == self.request.id, ConversationMessage.role == "user")
        ).all()
        all_user_text = " ".join(m.content for m in user_msgs)

        if last["role"] == "tool":
            if 'name="propose_classification"' in last["content"] and self.request.status == "GATHERING":
                return _resp(calls=[_tc("set_request_state", {"target_state": "CLASSIFIED", "reason": "offline scripted classification recorded"})])
            if 'name="set_request_state"' in last["content"]:
                return _resp(text=(
                    f"Classified as **{self.request.classification}** "
                    f"(confidence {int((self.request.classification_confidence or 0) * 100)}%) "
                    f"in state `{self.request.status}` (offline scripted mode)."
                ))
            return _resp(text=f"Recorded your update. Current state is `{self.request.status}`.")

        if len(user_msgs) <= 1 and self.request.classification is None:
            return _resp(calls=[
                _tc("record_fact", {"key": "business_problem", "value": user_msgs[-1].content[:300] if user_msgs else self.request.raw_text[:300], "source": self.user_actor, "confidence": 0.6, "status": "open"}),
                _tc("ask_user", {
                    "question": "Who is affected, what happens today (baseline/actual behaviour), and what exact outcome do you expect?",
                    "fact_key": "affected_users",
                }),
            ])

        if self.request.classification is None:
            label, conf, reasoning = _guess_label(all_user_text)
            summary = (user_msgs[-1].content if user_msgs else self.request.raw_text)[:300]
            calls = [
                _tc("record_fact", {"key": "affected_area", "value": summary, "source": self.user_actor, "confidence": 0.9, "status": "confirmed"}),
                _tc("record_fact", {"key": "affected_users", "value": summary, "source": self.user_actor, "confidence": 0.9, "status": "confirmed"}),
                _tc("propose_classification", {"label": label, "confidence": conf, "reasoning": f"{reasoning} (offline scripted demo)"}),
            ]
            return _resp(calls=calls)

        return _resp(text=(
            f"Message recorded on request #{self.request.id}. Current state: `{self.request.status}`, "
            f"classification: `{self.request.classification}`."
        ))


def build_offline_provider(
    session: Session, request: Request, user_id: int, base_settings: Settings
) -> tuple[LLMProvider, Settings, str]:
    """Return (provider, settings, mode) using only offline replay/scripted providers."""
    offset = session.scalar(
        select(func.count()).select_from(AuditEvent).where(
            AuditEvent.entity_type == "request",
            AuditEvent.entity_id == request.id,
            AuditEvent.action == "llm_call",
        )
    ) or 0
    opening = request.raw_text.strip().lower()
    user_actor = f"user:{user_id}"

    if opening == PROMPT_SCENARIO_2:
        fixture = json.loads((FIXTURES_DIR / "scenario2_vague_requirement.json").read_text(encoding="utf-8"))
        if offset < len(fixture["calls"]):
            provider = ReplayProvider(fixture)
            provider.position = offset
            return provider, settings_for_replay(fixture, base_settings), "replay"

    if opening == PROMPT_SCENARIO_1:
        script = _scenario1_script(user_actor)
        if offset < len(script):
            return ScriptedProvider(script[offset:]), replace(base_settings, model_classifier="scripted-classifier", model_reasoner="scripted-offline"), "scripted"

    if opening == PROMPT_SCENARIO_3:
        script = _scenario3_script(user_actor)
        if offset < len(script):
            return ScriptedProvider(script[offset:]), replace(base_settings, model_classifier="scripted-classifier", model_reasoner="scripted-offline"), "scripted"

    return (
        FallbackOfflineProvider(session, request, user_actor),
        replace(base_settings, model_classifier="scripted-classifier", model_reasoner="scripted-offline"),
        "scripted",
    )

