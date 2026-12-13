"""The agent loop: context -> LLM (reasoner) with tools -> execute tool calls -> repeat.

Stops when:
- a terminal tool runs (e.g. ask_user: we now wait for a human),
- the model replies with text and no tool calls,
- MAX_STEPS LLM calls have been made this turn,
- the request's token budget (TOKEN_BUDGET_PER_REQUEST, summed over all turns) is exhausted,
- the provider fails after retries (recorded, safe stop).

Every step is committed, so a crash mid-turn loses at most the step in progress.
"""

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agent import tools as toolreg
from app.agent.context import build_messages
from app.agent.prompts import load_prompt
from app.config import Settings, get_settings
from app.db import audit
from app.db.models import AuditEvent, ConversationMessage, Request
from app.llm.provider import LLMError, LLMProvider
from app.workflow import state_machine as sm

MAX_STEPS = 8
MAX_OUTPUT_TOKENS = 1024
MIN_USEFUL_TOKENS = 64


@dataclass
class TurnResult:
    stop_reason: str  # question | reply | step_limit | token_budget | llm_error
    message: str
    steps: int
    tokens_used: int
    outbound: list[dict[str, Any]] = field(default_factory=list)


def tokens_used(session: Session, request_id: int) -> int:
    total = session.scalar(
        select(func.coalesce(func.sum(func.coalesce(AuditEvent.input_tokens, 0)
                                      + func.coalesce(AuditEvent.output_tokens, 0)), 0))
        .where(AuditEvent.entity_type == "request", AuditEvent.entity_id == request_id,
               AuditEvent.action == "llm_call")
    )
    return int(total or 0)


class AgentLoop:
    def __init__(
        self,
        session: Session,
        provider: LLMProvider,
        settings: Settings | None = None,
        max_steps: int = MAX_STEPS,
        tool_names: list[str] | None = None,
    ):
        self.session = session
        self.provider = provider
        self.settings = settings or get_settings()
        self.max_steps = max_steps
        self.tool_names = tool_names

    def _audit(self, request: Request, action: str, payload: Any, actor: str = "agent", **kw) -> None:
        audit.record(self.session, entity_type="request", entity_id=request.id, actor=actor,
                     action=action, payload=payload, **kw)

    def _stop(self, request: Request, reason: str, message: str, steps: int, outbound=None) -> TurnResult:
        if reason not in ("question", "reply"):
            self.session.add(ConversationMessage(request_id=request.id, role="assistant", content=message,
                                                 author="agent:system"))
        self._audit(request, "loop_stopped", {"stop_reason": reason, "steps": steps, "message": message})
        self.session.commit()
        return TurnResult(reason, message, steps, tokens_used(self.session, request.id), outbound or [])

    def handle_user_message(self, request: Request, text: str, author: str, principal_role: str) -> TurnResult:
        self.session.add(ConversationMessage(request_id=request.id, role="user", content=text, author=author))
        self._audit(request, "user_message", {"text": text}, actor=author)
        if request.status == sm.State.NEW:
            sm.transition(request, sm.State.GATHERING, actor="system", reason="first message received")
        self.session.commit()
        return self.run(request, principal_role)

    def continue_work(self, request: Request, principal_role: str, note: str) -> TurnResult:
        """Autonomous continuation (no human message): used while the agent works through an investigation."""
        self.session.add(ConversationMessage(request_id=request.id, role="user", content=note,
                                             author="system:continue"))
        self._audit(request, "autonomous_continue", {"note": note}, actor="system")
        self.session.commit()
        return self.run(request, principal_role)

    def run(self, request: Request, principal_role: str = "requester") -> TurnResult:
        _, reasoner = self.settings.require_models()
        system = load_prompt("system")
        budget = self.settings.token_budget_per_request
        working: list[dict[str, Any]] = []  # this turn's assistant tool calls and tool results
        outbound: list[dict[str, Any]] = []

        for step in range(1, self.max_steps + 1):
            used = tokens_used(self.session, request.id)
            remaining = budget - used
            if remaining < MIN_USEFUL_TOKENS:
                return self._stop(request, "token_budget",
                                  f"Stopped: this request has used {used} of its {budget}-token budget. "
                                  "A human needs to review before more work is done.", step - 1, outbound)

            messages = build_messages(self.session, request) + working
            tool_specs = toolreg.specs(self.tool_names or toolreg.tools_for(request))
            try:
                resp = self.provider.complete(system, messages, tool_specs, reasoner,
                                              max_tokens=min(MAX_OUTPUT_TOKENS, remaining))
            except LLMError as exc:
                self._audit(request, "llm_error", {"step": step, "error": str(exc)})
                return self._stop(request, "llm_error",
                                  "The language model is unavailable right now; nothing was changed. "
                                  "Your message is saved and the request will continue when it recovers.",
                                  step - 1, outbound)

            self._audit(
                request, "llm_call",
                {"step": step, "purpose": "reasoning", "system": system, "messages": messages,
                 "tools": [t.name for t in tool_specs], "text": resp.text,
                 "tool_calls": [tc.__dict__ for tc in resp.tool_calls], "finish_reason": resp.finish_reason,
                 "attempts": resp.attempts, "recoverable_error": resp.recoverable_error},
                provider=resp.provider, model=resp.model, input_tokens=resp.input_tokens,
                output_tokens=resp.output_tokens, latency_ms=resp.latency_ms,
            )
            self.session.commit()

            if resp.recoverable_error:
                self._audit(request, "tool_error", {"step": step, "kind": "provider_tool_use_failed",
                                                    "error": resp.recoverable_error})
                working.append({"role": "user", "content": (
                    "<tool_output name=\"system\" trust=\"data\">Your last tool call could not be parsed: "
                    f"{resp.recoverable_error[:500]}. Call the tool again with valid JSON arguments.</tool_output>")})
                self.session.commit()
                continue

            if not resp.tool_calls:
                reply = (resp.text or "").strip() or "(no response)"
                self.session.add(ConversationMessage(request_id=request.id, role="assistant", content=reply,
                                                     author="agent:reply"))
                outbound.append({"type": "reply", "audience": "requester", "text": reply})
                return self._stop(request, "reply", reply, step, outbound)

            working.append({
                "role": "assistant", "content": resp.text,
                "tool_calls": [{"id": tc.id, "name": tc.name, "arguments_raw": tc.arguments_raw}
                               for tc in resp.tool_calls],
            })
            ctx = toolreg.ToolContext(session=self.session, request=request, settings=self.settings,
                                      provider=self.provider, principal_role=principal_role)
            terminal = False
            for call in resp.tool_calls:
                if terminal:
                    # One terminal action per turn; later calls are reported, not executed.
                    result = toolreg.ToolResult(call.id, call.name, False,
                                                error="not executed: a terminal tool already ended this turn")
                else:
                    result = toolreg.execute(ctx, call)
                    terminal = terminal or (result.ok and result.terminal)
                working.append(result.to_message())
            outbound.extend(ctx.outbound)
            self.session.commit()

            if terminal:
                questions = [o["text"] for o in ctx.outbound if o["type"] == "question"]
                if questions:
                    return self._stop(request, "question", questions[-1], step, outbound)
                if request.status == "ESCALATED":
                    return self._stop(request, "escalated", "Escalated to a human engineer after repeated failed "
                                      "fix attempts; see the escalation package.", step, outbound)
                return self._stop(request, "terminal", resp.text or "", step, outbound)

        return self._stop(request, "step_limit",
                          f"Stopped after {self.max_steps} steps without reaching a decision. "
                          "The work so far is saved; a human should review the audit trail.",
                          self.max_steps, outbound)
