"""Builds the per-turn context the LLM sees.

The context is rebuilt from the database every step, so the model always works from the
current state of knowledge (facts, conflicts, classification history, checklist gaps)
rather than from whatever it remembers of the conversation.

All human-written text is wrapped in <user_data> blocks and labelled as data.
"""

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent import checklists
from app.db.models import (AuditEvent, ClassificationHistory, Conflict, ConversationMessage, Investigation,
                           KnowledgeFact, Request, User)
from app.workflow import state_machine as sm

RECENT_MESSAGES = 12
SUMMARY_ITEM_CHARS = 160


def _data(text: str, **attrs) -> str:
    attr = " ".join(f'{k}="{v}"' for k, v in attrs.items())
    safe = text.replace("</user_data>", "&lt;/user_data&gt;")
    return f"<user_data {attr} trust=\"data\">\n{safe}\n</user_data>"


def _messages(session: Session, request_id: int) -> list[ConversationMessage]:
    return list(session.scalars(
        select(ConversationMessage).where(ConversationMessage.request_id == request_id).order_by(ConversationMessage.id)
    ))


def conversation_summary(msgs: list[ConversationMessage]) -> str:
    """Deterministic summary of messages older than the recent window (no LLM call, no cost)."""
    older = msgs[:-RECENT_MESSAGES] if len(msgs) > RECENT_MESSAGES else []
    if not older:
        return "(none: full conversation is included below)"
    lines = []
    for m in older:
        who = "agent asked" if (m.author or "").startswith("agent:question") else m.role
        text = " ".join(m.content.split())
        lines.append(f"- [{m.id}] {who}: {text[:SUMMARY_ITEM_CHARS]}{'…' if len(text) > SUMMARY_ITEM_CHARS else ''}")
    return "\n".join(lines)


def _audience(m: ConversationMessage) -> str:
    parts = (m.author or "").split(":")
    return parts[2] if len(parts) > 2 else "requester"


def _checklist_section(session: Session, request: Request, cl: dict) -> str:
    if cl["items"]:
        head = (f"Checklist for current classification ({cl['label']}): "
                + ("minimum met" if cl["minimum_met"] else f"missing confirmed: {cl['missing_required']}"))
        lines = [f"- {i['key']} [{i['status']}]{' (required)' if i['required'] else ''}: {i['description']}"
                 for i in cl["items"]]
        return head + "\n" + "\n".join(lines)
    # Not classified yet: show every checklist with its status so facts use canonical keys from the start.
    lists = checklists.load_checklists()
    lines = ["Not classified yet. Checklists per classification (key[status], * = required confirmed fact):"]
    for label in lists:
        st = checklists.status(session, request, label)
        keys = ", ".join(f"{i['key']}{'*' if i['required'] else ''}[{i['status']}]" for i in st["items"])
        verdict = "minimum met" if st["minimum_met"] else f"missing {st['missing_required']}"
        lines.append(f"- {label} ({verdict}): {keys}")
    return "\n".join(lines)


def _repo_map(request: Request) -> str:
    from app.agent.tools import INVESTIGATION_STATES

    if request.status not in INVESTIGATION_STATES:
        return ""
    from app.agent.tools_investigation import _iter_repo_files
    from app.config import get_settings

    root = get_settings().sandbox_path.resolve()
    files = sorted(p.relative_to(root).as_posix() for p in _iter_repo_files(root)) if root.exists() else []
    return "Sandbox repository files (read-only for you):\n" + ("\n".join(f"- {f}" for f in files) or "(none)") + "\n"


DIGEST_CHARS = 500
INVESTIGATION_LOG_ITEMS = 14


def _investigation_section(session: Session, request: Request) -> str:
    """Hypotheses with their evidence, plus a digest of investigation tool calls from earlier turns.

    Raw tool output is only visible inside the turn that produced it; this section is how later turns
    (and autonomous continuations) know what was already checked and found.
    """
    from app.agent.tools import INVESTIGATION_STATES, INVESTIGATION_TOOLS

    hyps = list(session.scalars(select(Investigation).where(Investigation.request_id == request.id)
                                .order_by(Investigation.id)))
    lines = ["Investigation hypotheses (update with record_hypothesis investigation_id=...):"]
    for i in hyps:
        lines.append(f"- #{i.id} attempt {i.attempt} [{i.status}] {i.hypothesis[:300]}")
        lines += [f"    evidence: {e[:240]}" for e in json.loads(i.evidence_json)[:6]]
    if not hyps:
        lines.append("(none)")
    if request.status not in INVESTIGATION_STATES:
        return "\n".join(lines)
    events = list(session.scalars(
        select(AuditEvent).where(AuditEvent.entity_type == "request", AuditEvent.entity_id == request.id,
                                 AuditEvent.action.in_(("tool_call", "tool_error"))).order_by(AuditEvent.id)))
    steps = []
    for e in events:
        p = json.loads(e.payload_json)
        if p.get("tool") not in INVESTIGATION_TOOLS or p.get("tool") == "record_hypothesis":
            continue
        args = json.dumps(p.get("arguments") or p.get("arguments_raw"), ensure_ascii=False)[:200]
        out = p.get("result") if e.action == "tool_call" else {"error": p.get("error")}
        digest = " ".join(json.dumps(out, ensure_ascii=False).split())[:DIGEST_CHARS]
        steps.append(f"- {p['tool']} {args} -> {digest}")
    lines += ["", "Investigation steps already taken in earlier turns (digest; do NOT repeat them, build on them):"]
    lines += steps[-INVESTIGATION_LOG_ITEMS:] or ["(none)"]
    return "\n".join(lines)


def _unrecorded_answers(session: Session, request: Request) -> str:
    from app.agent.tools import answered_questions, question_fact_key

    keys = {f.key for f in session.scalars(select(KnowledgeFact).where(KnowledgeFact.request_id == request.id))}
    lines = []
    for q, reply in answered_questions(session, request.id):
        key = question_fact_key(q)
        if key and key not in keys:
            lines.append(f"- [{q.id}] {key}: asked {q.content!r} -> answer {reply.content[:300]!r}")
    return "\n".join(lines) or "(none)"


def build_context_block(session: Session, request: Request) -> str:
    facts = list(session.scalars(
        select(KnowledgeFact).where(KnowledgeFact.request_id == request.id).order_by(KnowledgeFact.id)
    ))
    conflicts = list(session.scalars(select(Conflict).where(Conflict.request_id == request.id).order_by(Conflict.id)))
    history = list(session.scalars(
        select(ClassificationHistory).where(ClassificationHistory.request_id == request.id)
        .order_by(ClassificationHistory.id)
    ))
    msgs = _messages(session, request.id)
    asked = [m for m in msgs if (m.author or "").startswith("agent:question")]

    def fact_line(f: KnowledgeFact) -> str:
        return f"- #{f.id} {f.key} = {json.dumps(f.value, ensure_ascii=False)} (source: {f.source}, confidence {f.confidence:.2f})"

    by_status = {s: [fact_line(f) for f in facts if f.status == s] for s in ("confirmed", "open", "conflicting", "retracted")}
    cl = checklists.status(session, request)

    parts = [
        "<context>",
        f"Request #{request.id}. Current state: {request.status}. "
        f"Allowed next states: {', '.join(sorted(sm.allowed_targets(request.status))) or 'none'}.",
        "",
        "Original request:",
        _data(request.raw_text, kind="original_request"),
        "",
        "Confirmed facts (do NOT ask about these again):",
        "\n".join(by_status["confirmed"]) or "(none)",
        "",
        "Open facts (stated or inferred but not confirmed):",
        "\n".join(by_status["open"]) or "(none)",
        "",
        "Conflicting facts:",
        "\n".join(by_status["conflicting"]) or "(none)",
        "",
        "Conflicts (only an approver can resolve):",
        "\n".join(f"- conflict #{c.id} [{c.status}] {c.topic}: A={c.position_a!r} ({c.source_a}) vs "
                  f"B={c.position_b!r} ({c.source_b})" + (f" -> resolution: {c.resolution}" if c.resolution else "")
                  for c in conflicts) or "(none)",
        "",
        "Classification history (oldest first; never overwritten):",
        "\n".join(f"- #{h.id} {h.label} ({h.confidence:.2f}) by {h.actor}: {h.reasoning[:300]}" for h in history)
        or "(not classified yet)",
        "",
        _checklist_section(session, request, cl),
        "",
        _repo_map(request),
        _investigation_section(session, request),
        "",
        "Answered but NOT yet recorded as facts (record these first with record_fact):",
        _unrecorded_answers(session, request),
        "",
        "Questions already asked (do not repeat or rephrase these):",
        "\n".join(f"- [{m.id}] (to {_audience(m)}) {m.content}" for m in asked) or "(none)",
        "",
        "Summary of older conversation:",
        conversation_summary(msgs),
        "</context>",
    ]
    return "\n".join(parts)


def recent_conversation(session: Session, request: Request) -> list[dict]:
    """Recent human/agent messages in neutral format. Human text is wrapped as data."""
    out = []
    roles = {f"user:{u.id}": u.role for u in session.scalars(select(User))}
    for m in _messages(session, request.id)[-RECENT_MESSAGES:]:
        if m.role == "user" and (m.author or "").startswith("system:"):
            out.append({"role": "user", "content": f"<system_note>{m.content}</system_note>"})
        elif m.role == "user":
            author = m.author or "user"
            out.append({"role": "user", "content": _data(m.content, kind="message", author=author,
                                                         role=roles.get(author, "unknown"))})
        elif m.role == "assistant":
            out.append({"role": "assistant", "content": m.content})
    return out


def build_messages(session: Session, request: Request) -> list[dict]:
    """Context block first, then the recent conversation. Consecutive user turns are merged."""
    messages: list[dict] = [{"role": "user", "content": build_context_block(session, request)}]
    for m in recent_conversation(session, request):
        if messages[-1]["role"] == m["role"] == "user":
            messages[-1] = {"role": "user", "content": messages[-1]["content"] + "\n\n" + m["content"]}
        else:
            messages.append(m)
    return messages
