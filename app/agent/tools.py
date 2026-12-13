"""Tool registry: what the LLM may call, with validation, role allowlists and auditing.

Each Tool has:
- a Pydantic argument model (its JSON schema is the neutral tool schema sent to the LLM, and it
  validates every call before the handler runs),
- a handler (ctx, args) -> dict,
- a timeout in seconds (DB-only tools finish in milliseconds and rely on the SQLite busy timeout;
  tools that run subprocesses or HTTP calls pass ctx-provided timeouts to those calls),
- a role allowlist: the roles of the human principal on whose behalf the agent is acting,
- a terminal flag: a terminal tool ends the agent's turn (e.g. it asked the user something).

execute() never raises for a bad call: unknown tools, malformed JSON, invalid arguments, refusals
and handler exceptions all come back as an error result the model can read and correct, and each
is written to the audit log.
"""

import difflib
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent import checklists
from app.config import Settings
from app.db import audit
from app.db.models import Conflict, ConversationMessage, KnowledgeFact, Request
from app.knowledge import search as knowledge
from app.llm.provider import LLMError, LLMProvider, ToolCall, ToolSpec
from app.workflow import readiness
from app.workflow import state_machine as sm
from app.workflow.classification import LABELS, InvalidClassification, record_classification

ALL_ROLES = frozenset({"requester", "product_manager", "engineer", "approver", "admin"})
HUMAN_SOURCES = re.compile(r"^(user|requester|stakeholder|approver|engineer|product_manager|admin)(:.*)?$")
EVIDENCE_SOURCES = re.compile(r"^(tool|doc|log|sql|api|repo|test):.+$")
QUESTION_SIMILARITY_THRESHOLD = 0.6


class ToolRefused(Exception):
    """A valid call the tool declines (e.g. duplicate question). Returned to the model as an error.

    audit_action/audit_payload are recorded by execute() *after* the tool's savepoint is rolled back.
    """

    def __init__(self, message: str, audit_action: str | None = None, audit_payload: dict | None = None):
        super().__init__(message)
        self.audit_action = audit_action
        self.audit_payload = audit_payload or {}


@dataclass
class ToolContext:
    session: Session
    request: Request
    settings: Settings
    provider: LLMProvider | None = None
    principal_role: str = "requester"
    actor: str = "agent"
    terminal: bool = False
    outbound: list[dict[str, Any]] = field(default_factory=list)  # questions/messages for humans

    def audit(self, action: str, payload: Any, **kw) -> None:
        audit.record(self.session, entity_type="request", entity_id=self.request.id,
                     actor=self.actor, action=action, payload=payload, **kw)


@dataclass
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Callable[[ToolContext, Any], dict[str, Any]]
    timeout_s: float = 10.0
    allowed_roles: frozenset[str] = ALL_ROLES
    terminal: bool = False

    def spec(self) -> ToolSpec:
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        return ToolSpec(self.name, self.description, schema)


@dataclass
class ToolResult:
    tool_call_id: str
    name: str
    ok: bool
    data: dict[str, Any] | None = None
    error: str | None = None
    terminal: bool = False

    def to_message(self) -> dict[str, Any]:
        body = {"ok": self.ok, "data": self.data} if self.ok else {"ok": False, "error": self.error}
        content = (
            f'<tool_output name="{self.name}" trust="data">\n'
            f"{json.dumps(body, ensure_ascii=False, default=str)}\n</tool_output>"
        )
        return {"role": "tool", "tool_call_id": self.tool_call_id, "name": self.name, "content": content}


REGISTRY: dict[str, Tool] = {}


def register(tool: Tool) -> Tool:
    if tool.name in REGISTRY:
        raise ValueError(f"duplicate tool {tool.name}")
    REGISTRY[tool.name] = tool
    return tool


def specs(names: list[str] | None = None) -> list[ToolSpec]:
    return [t.spec() for n, t in REGISTRY.items() if names is None or n in names]


CORE_TOOLS = ("ask_user", "record_fact", "flag_conflict", "propose_classification", "set_request_state",
              "search_knowledge")
INVESTIGATION_TOOLS = ("query_logs", "call_api", "run_readonly_sql", "read_repo_file", "search_repo",
                       "reproduce_issue", "record_hypothesis")
INVESTIGATION_STATES = ("CLASSIFIED", "BUG_INVESTIGATING", "FIX_PROPOSED", "TESTING", "PR_READY", "ESCALATED",
                        "CONFIG_RESOLVED", "REOPENED", "MONITORING")


def tools_for(request: Request) -> list[str]:
    """Which tools the model is offered (and may execute) in the request's current state."""
    names = list(CORE_TOOLS)
    if request.classification is not None or request.status in INVESTIGATION_STATES:
        names += INVESTIGATION_TOOLS
    if request.classification == "bug" and request.status in FIX_STATES:
        names += FIX_TOOLS
    return [n for n in names if n in REGISTRY]


# Code-writing tools: offered only for a bug, only after the agent has moved to FIX_PROPOSED (which
# readiness.py allows only with a supported hypothesis), and only while testing that fix.
FIX_TOOLS = ("apply_patch", "run_tests", "create_pull_request")
FIX_STATES = ("FIX_PROPOSED", "TESTING")


# ------------------------------------------------------------------ helpers

def _norm(text: str) -> str:
    return " ".join(knowledge.tokenize(text))


def question_similarity(a: str, b: str) -> float:
    ta, tb = set(knowledge.tokenize(a)), set(knowledge.tokenize(b))
    jaccard = len(ta & tb) / len(ta | tb) if ta | tb else 0.0
    seq = difflib.SequenceMatcher(None, _norm(a), _norm(b)).ratio()
    return max(jaccard, seq)


def _facts(session: Session, request_id: int, statuses: tuple[str, ...] | None = None) -> list[KnowledgeFact]:
    stmt = select(KnowledgeFact).where(KnowledgeFact.request_id == request_id)
    if statuses:
        stmt = stmt.where(KnowledgeFact.status.in_(statuses))
    return list(session.scalars(stmt.order_by(KnowledgeFact.id)))


def question_fact_key(m: ConversationMessage) -> str | None:
    """author format: agent:question:<audience>:<purpose>[:<fact_key>]"""
    parts = (m.author or "").split(":")
    return parts[4] if len(parts) > 4 and parts[3] != "conflict" else None


def answered_questions(session: Session, request_id: int) -> list[tuple[ConversationMessage, ConversationMessage]]:
    """(question, first human reply after it) pairs."""
    msgs = list(session.scalars(select(ConversationMessage).where(ConversationMessage.request_id == request_id)
                                .order_by(ConversationMessage.id)))
    pairs = []
    for i, m in enumerate(msgs):
        if (m.author or "").startswith("agent:question"):
            reply = next((r for r in msgs[i + 1:] if r.role == "user"), None)
            if reply is not None:
                pairs.append((m, reply))
    return pairs


def asked_questions(session: Session, request_id: int) -> list[ConversationMessage]:
    return list(session.scalars(
        select(ConversationMessage)
        .where(ConversationMessage.request_id == request_id, ConversationMessage.author.like("agent:question%"))
        .order_by(ConversationMessage.id)
    ))


# ------------------------------------------------------------------ ask_user

class AskUserArgs(BaseModel):
    question: str = Field(min_length=5, max_length=600, description="One clear question.")
    fact_key: str | None = Field(
        default=None, description="The checklist/fact key this question is meant to fill, if any."
    )
    purpose: Literal["clarify", "confirm", "challenge"] = Field(
        default="clarify",
        description="clarify = get missing info; confirm = verify an open fact; challenge = question an unsupported claim.",
    )
    audience: Literal["requester", "approver", "product_manager", "engineer"] = Field(
        default="requester", description="Who must answer."
    )


def _ask_user(ctx: ToolContext, a: AskUserArgs) -> dict:
    rid = ctx.request.id
    if a.fact_key:
        for f in _facts(ctx.session, rid, ("confirmed",)):
            if f.key == a.fact_key:
                raise ToolRefused(f"already known (confirmed fact #{f.id}): {f.key} = {f.value!r}. Do not ask again.")
        if a.purpose != "confirm":
            for f in _facts(ctx.session, rid, ("open",)):
                if f.key == a.fact_key:
                    raise ToolRefused(
                        f"an open fact #{f.id} already records {f.key} = {f.value!r}. "
                        "Ask to confirm it (purpose='confirm') instead of asking from scratch."
                    )
    if a.fact_key:
        for q, reply in answered_questions(ctx.session, rid):
            if question_fact_key(q) == a.fact_key:
                recorded = any(f.key == a.fact_key for f in _facts(ctx.session, rid))
                if not recorded or a.purpose != "confirm":
                    raise ToolRefused(
                        f"you already asked about {a.fact_key} (message #{q.id}) and got the answer "
                        f"{reply.content[:300]!r}. Record that answer with record_fact (use value 'unknown' and "
                        "status 'open' if they did not know) and move on; do not ask the same thing again.")
    for f in _facts(ctx.session, rid, ("confirmed",)):
        if question_similarity(a.question, f"{f.key.replace('_', ' ')} {f.value}") >= 0.75:
            raise ToolRefused(f"the answer is already a confirmed fact #{f.id}: {f.key} = {f.value!r}")
    if a.audience != "approver":
        for c in ctx.session.scalars(select(Conflict).where(Conflict.request_id == rid, Conflict.status == "open")):
            conflict_text = f"{c.topic} {c.position_a} {c.position_b}"
            conflict_keys = {f.key for f in _facts(ctx.session, rid, ("conflicting",))}
            if (a.fact_key and a.fact_key in conflict_keys) or question_similarity(a.question, conflict_text) >= 0.35:
                raise ToolRefused(
                    f"this question concerns open conflict #{c.id} ({c.topic!r}). Conflicts are decided by an "
                    "approver; the approver has already been asked. Do not ask the "
                    f"{a.audience} to settle it.",
                    audit_action="conflict_question_misrouted",
                    audit_payload={"conflict_id": c.id, "audience": a.audience, "question": a.question})
    for prev in asked_questions(ctx.session, rid):
        score = question_similarity(a.question, prev.content)
        if score >= QUESTION_SIMILARITY_THRESHOLD:
            raise ToolRefused(
                f"a similar question was already asked (message #{prev.id}, similarity {score:.2f}): "
                f"{prev.content!r}. Use the answer already given, or ask something different."
            )

    msg = ConversationMessage(
        request_id=rid, role="assistant", content=a.question,
        author=f"agent:question:{a.audience}:{a.purpose}" + (f":{a.fact_key}" if a.fact_key else ""),
    )
    ctx.session.add(msg)
    ctx.session.flush()
    ctx.outbound.append({"type": "question", "audience": a.audience, "text": a.question, "message_id": msg.id})
    ctx.terminal = True
    return {"asked": True, "message_id": msg.id, "audience": a.audience}


register(Tool(
    name="ask_user",
    description=(
        "Ask a human one question and end your turn until they answer. Refused if the answer is already a "
        "known fact or a similar question was already asked."
    ),
    args_model=AskUserArgs, handler=_ask_user, timeout_s=5, terminal=True,
))


# ------------------------------------------------------------------ record_fact

class RecordFactArgs(BaseModel):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{1,60}$", description="snake_case key; use checklist keys where they fit.")
    value: str = Field(min_length=1, max_length=2000)
    source: str = Field(
        min_length=2, max_length=120,
        description="Who/what said it: 'requester', 'stakeholder:<name>', 'tool:<tool_name>', or 'agent' for your own inference.",
    )
    confidence: float = Field(ge=0.0, le=1.0)
    status: Literal["open", "confirmed"] = Field(
        default="open", description="confirmed only if a human stated it directly or tool evidence shows it."
    )


INVESTIGATION_ONLY_STATES = ("BUG_INVESTIGATING", "FIX_PROPOSED", "TESTING")


def _record_fact(ctx: ToolContext, a: RecordFactArgs) -> dict:
    status, notes = a.status, []
    checklist_keys = {i["key"] for spec in checklists.load_checklists().values() for i in spec["items"]}
    if (ctx.request.status in INVESTIGATION_ONLY_STATES and not HUMAN_SOURCES.match(a.source)
            and a.key not in checklist_keys):
        raise ToolRefused("technical findings during an investigation are hypotheses, not requirement facts: "
                          "call record_hypothesis with the finding and its evidence (file:line, query result, "
                          "script output). record_fact is for what people state and for checklist items.")
    if status == "confirmed" and not (HUMAN_SOURCES.match(a.source) or EVIDENCE_SOURCES.match(a.source)):
        status = "open"
        notes.append("downgraded to open: your own inference cannot confirm a fact")

    existing = [f for f in _facts(ctx.session, ctx.request.id) if f.key == a.key and f.status != "retracted"]
    same = next((f for f in existing if _norm(f.value) == _norm(a.value)), None)
    if same:
        if status == "confirmed" and same.status == "open":
            same.status = "confirmed"
            same.source = a.source
        same.confidence = max(same.confidence, a.confidence)
        ctx.session.flush()
        return {"fact_id": same.id, "status": same.status, "action": "reinforced", "notes": notes}

    fact = KnowledgeFact(request_id=ctx.request.id, key=a.key, value=a.value, source=a.source,
                         confidence=a.confidence, status=status)
    conflict_with = []
    for old in existing:
        if old.source == "agent" and old.source != a.source:
            # Evidence or a human statement replaces the agent's own inference; that is not a disagreement.
            old.status = "retracted"
            notes.append(f"your inference #{old.id} superseded by {a.source} (row kept)")
        elif old.source == a.source:
            # The same person changed their answer: keep the old row, mark it retracted.
            old.status = "retracted"
            notes.append(f"fact #{old.id} from the same source retracted (row kept)")
        else:
            old.status = "conflicting"
            fact.status = "conflicting"
            conflict_with.append(old.id)
    ctx.session.add(fact)
    ctx.session.flush()
    result = {"fact_id": fact.id, "status": fact.status, "action": "recorded", "notes": notes}
    if conflict_with:
        result["conflicts_with_fact_ids"] = conflict_with
        result["next_step"] = "Different sources disagree. Call flag_conflict; do not pick a winner yourself."
    return result


register(Tool(
    name="record_fact",
    description=(
        "Record one piece of knowledge about the request. Facts are never overwritten: a different value from "
        "another source marks both as conflicting."
    ),
    args_model=RecordFactArgs, handler=_record_fact, timeout_s=5,
))


# ------------------------------------------------------------------ flag_conflict

class FlagConflictArgs(BaseModel):
    topic: str = Field(min_length=3, max_length=200)
    position_a: str = Field(min_length=1, max_length=2000)
    position_b: str = Field(min_length=1, max_length=2000)
    source_a: str | None = Field(default=None, max_length=120)
    source_b: str | None = Field(default=None, max_length=120)
    fact_key: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{1,60}$",
                                 description="The fact key both positions are about (defaults to the topic).")


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return (s if s and s[0].isalpha() else f"k_{s}")[:60] or "conflict"


def _flag_conflict(ctx: ToolContext, a: FlagConflictArgs) -> dict:
    existing = ctx.session.scalars(
        select(Conflict).where(Conflict.request_id == ctx.request.id, Conflict.status == "open")
    ).all()
    for c in existing:
        if question_similarity(c.topic, a.topic) >= 0.7:
            return {"conflict_id": c.id, "action": "already_flagged", "routed_to": c.routed_to_role}
    conflict = Conflict(request_id=ctx.request.id, topic=a.topic, position_a=a.position_a, source_a=a.source_a,
                        position_b=a.position_b, source_b=a.source_b, routed_to_role="approver")
    ctx.session.add(conflict)
    ctx.session.flush()
    # Preserve both positions as facts under one key, deterministically. Existing values are never edited;
    # a position missing from the facts table is added as its own row with its source.
    key = a.fact_key or _slug(a.topic)
    on_key = [f for f in _facts(ctx.session, ctx.request.id) if f.key == key and f.status != "retracted"]
    for position, source in ((a.position_a, a.source_a), (a.position_b, a.source_b)):
        src = source or "unknown"
        if not any(f.source == src and (_norm(position) in _norm(f.value) or _norm(f.value) in _norm(position))
                   for f in on_key):
            fact = KnowledgeFact(request_id=ctx.request.id, key=key, value=position, source=src,
                                 confidence=0.5, status="conflicting")
            ctx.session.add(fact)
            on_key.append(fact)
    for f in on_key:
        f.status = "conflicting"
    ctx.session.flush()
    # Routing is code, not model judgement: the decision question goes to the approver role.
    question = (f"Conflict #{conflict.id} on '{a.topic}': {a.source_a or 'source A'} says {a.position_a!r}; "
                f"{a.source_b or 'source B'} says {a.position_b!r}. Which applies? Both are kept until you decide.")
    msg = ConversationMessage(request_id=ctx.request.id, role="assistant", content=question,
                              author=f"agent:question:approver:conflict:{conflict.id}")
    ctx.session.add(msg)
    ctx.session.flush()
    ctx.outbound.append({"type": "question", "audience": "approver", "text": question, "message_id": msg.id,
                         "conflict_id": conflict.id})
    return {
        "conflict_id": conflict.id, "action": "flagged", "routed_to": "approver", "approver_question_id": msg.id,
        "next_step": ("Both positions are kept and the approver has been asked. Do not ask the requester to "
                      "settle it. Tell the requester it is waiting on an approver decision, or continue with "
                      "other open questions."),
    }


register(Tool(
    name="flag_conflict",
    description="Record that two sources disagree. Keeps both positions; resolution is routed to an approver.",
    args_model=FlagConflictArgs, handler=_flag_conflict, timeout_s=5,
))


# ------------------------------------------------------------------ propose_classification

class ProposeClassificationArgs(BaseModel):
    label: Literal["bug", "new_feature", "enhancement", "configuration", "duplicate"]
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str = Field(min_length=10, max_length=3000, description="Why, citing evidence (fact ids, docs, logs).")
    evidence: list[str] = Field(default_factory=list, max_length=20)


CLASSIFY_SPEC = ToolSpec(
    name="classify",
    description="Return the final classification.",
    parameters={
        "type": "object",
        "properties": {
            "label": {"type": "string", "enum": list(LABELS)},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "reasoning": {"type": "string"},
        },
        "required": ["label", "confidence", "reasoning"],
    },
)


def _run_classifier(ctx: ToolContext, a: ProposeClassificationArgs) -> tuple[dict | None, str | None]:
    """Ask MODEL_CLASSIFIER to make the classification decision. Returns (decision, error)."""
    from app.agent.context import build_context_block
    from app.agent.prompts import load_prompt

    if ctx.provider is None or not ctx.settings.model_classifier:
        return None, "classifier model unavailable"
    content = (
        build_context_block(ctx.session, ctx.request)
        + "\n\n<reasoner_proposal trust=\"model\">\n"
        + json.dumps(a.model_dump(), ensure_ascii=False)
        + "\n</reasoner_proposal>"
    )
    messages = [{"role": "user", "content": content}]
    system = load_prompt("classifier")
    try:
        resp = ctx.provider.complete(system, messages, [CLASSIFY_SPEC], ctx.settings.model_classifier,
                                     max_tokens=400, tool_choice="classify")
    except LLMError as exc:
        ctx.audit("llm_error", {"purpose": "classification", "error": str(exc)})
        return None, f"classifier call failed: {exc}"
    ctx.audit("llm_call", {"purpose": "classification", "system": system, "messages": messages,
                           "tools": ["classify"], "text": resp.text,
                           "tool_calls": [tc.__dict__ for tc in resp.tool_calls]},
              provider=resp.provider, model=resp.model, input_tokens=resp.input_tokens,
              output_tokens=resp.output_tokens, latency_ms=resp.latency_ms)
    call = next((tc for tc in resp.tool_calls if tc.name == "classify" and tc.arguments), None)
    if call is None:
        return None, "classifier returned no valid decision"
    args = call.arguments
    if args.get("label") not in LABELS or not isinstance(args.get("confidence"), (int, float)):
        return None, f"classifier returned invalid decision {args}"
    return {"label": args["label"], "confidence": float(args["confidence"]),
            "reasoning": str(args.get("reasoning", ""))}, None


def _propose_classification(ctx: ToolContext, a: ProposeClassificationArgs) -> dict:
    if a.label == ctx.request.classification:
        raise ToolRefused(f"the request is already classified as {a.label}; nothing to record. Reclassify only "
                          f"when evidence points to a different label.")
    decision, error = _run_classifier(ctx, a)
    if decision is None:
        decision = {"label": a.label, "confidence": a.confidence, "reasoning": a.reasoning}
        decided_by = "reasoner (classifier unavailable)"
    else:
        decided_by = "classifier"
    agreed = decision["label"] == a.label
    if decided_by == "classifier":
        # Keep both voices: the classifier's verdict and the reasoner's explanation (which, on a
        # reclassification, says why the earlier label was wrong).
        reasoning = (f"Classifier: {decision['reasoning'].strip()}\n"
                     f"Reasoner ({a.label}, {a.confidence:.2f}{'' if agreed else ', overruled'}): {a.reasoning}")
    else:
        reasoning = a.reasoning
    if a.evidence:
        reasoning += f"\nEvidence: {', '.join(a.evidence)}"
    try:
        entry = record_classification(ctx.session, ctx.request, decision["label"],
                                      min(max(decision["confidence"], 0.0), 1.0), reasoning,
                                      actor=f"agent:{decided_by.split()[0]}")
    except InvalidClassification as exc:
        raise ToolRefused(str(exc))
    return {
        "history_id": entry.id, "label": entry.label, "confidence": entry.confidence,
        "decided_by": decided_by, "agreed_with_reasoner": agreed, "classifier_error": error,
        "checklist": checklists.status(ctx.session, ctx.request),
    }


register(Tool(
    name="propose_classification",
    description=(
        "Propose a classification with confidence and evidence. The classifier model makes the final call; every "
        "classification is appended to history (never overwritten). Call again if new facts change the picture."
    ),
    args_model=ProposeClassificationArgs, handler=_propose_classification, timeout_s=60,
))


# ------------------------------------------------------------------ set_request_state

class SetRequestStateArgs(BaseModel):
    target_state: str = Field(description="One of the allowed next states listed in the context.")
    reason: str = Field(min_length=5, max_length=1000)


def _set_request_state(ctx: ToolContext, a: SetRequestStateArgs) -> dict:
    current = ctx.request.status
    refusal = readiness.readiness_refusal(ctx.session, ctx.request, a.target_state) or sm.check(
        ctx.session, ctx.request, a.target_state
    )
    if refusal:
        raise ToolRefused(f"transition {current} -> {a.target_state} refused: {refusal}",
                          audit_action="transition_rejected",
                          audit_payload={"from": current, "to": a.target_state, "reason": a.reason,
                                         "refusal": refusal})
    sm.transition(ctx.request, a.target_state, actor=ctx.actor, reason=a.reason)
    return {"from": current, "to": ctx.request.status,
            "allowed_next": sorted(sm.allowed_targets(ctx.request.status))}


register(Tool(
    name="set_request_state",
    description="Propose moving the request to another state. Validated by the state machine; may be refused.",
    args_model=SetRequestStateArgs, handler=_set_request_state, timeout_s=5,
    allowed_roles=ALL_ROLES,
))


# ------------------------------------------------------------------ search_knowledge

class SearchKnowledgeArgs(BaseModel):
    query: str = Field(min_length=2, max_length=300)
    k: int = Field(default=5, ge=1, le=10)


def _search_knowledge(ctx: ToolContext, a: SearchKnowledgeArgs) -> dict:
    return {"query": a.query, "results": knowledge.search(ctx.session, a.query, a.k)}


register(Tool(
    name="search_knowledge",
    description="Keyword (BM25) search over product docs, business rules, policies and past PRDs.",
    args_model=SearchKnowledgeArgs, handler=_search_knowledge, timeout_s=10,
))


# ------------------------------------------------------------------ execution

def execute(ctx: ToolContext, call: ToolCall) -> ToolResult:
    """Validate and run one tool call. Never raises for a bad call."""
    tool = REGISTRY.get(call.name)
    base = {"tool": call.name, "tool_call_id": call.id, "arguments_raw": call.arguments_raw[:4000]}
    if tool is None:
        err = f"unknown tool {call.name!r}. Available tools: {sorted(REGISTRY)}"
        ctx.audit("tool_rejected", {**base, "error": err})
        return ToolResult(call.id, call.name, False, error=err)
    offered = tools_for(ctx.request)
    if call.name not in offered:
        err = f"tool {call.name} is not available in state {ctx.request.status}"
        ctx.audit("tool_rejected", {**base, "error": err})
        return ToolResult(call.id, call.name, False, error=err)
    if ctx.principal_role not in tool.allowed_roles:
        err = f"tool {call.name} is not allowed when acting for role {ctx.principal_role!r}"
        ctx.audit("tool_rejected", {**base, "error": err})
        return ToolResult(call.id, call.name, False, error=err)
    if call.parse_error is not None or call.arguments is None:
        err = f"{call.parse_error or 'missing arguments'}. Resend the call with a valid JSON object."
        ctx.audit("tool_error", {**base, "error": err, "kind": "malformed_arguments"})
        return ToolResult(call.id, call.name, False, error=err)
    try:
        args = tool.args_model.model_validate(call.arguments)
    except ValidationError as exc:
        details = "; ".join(f"{'.'.join(map(str, e['loc'])) or '(root)'}: {e['msg']}" for e in exc.errors())
        err = f"invalid arguments: {details}"
        ctx.audit("tool_error", {**base, "error": err, "kind": "validation"})
        return ToolResult(call.id, call.name, False, error=err)

    start = time.monotonic()
    ctx.terminal = False
    savepoint = ctx.session.begin_nested()
    try:
        data = tool.handler(ctx, args)
        savepoint.commit()
    except ToolRefused as exc:
        savepoint.rollback()
        ctx.terminal = False
        if exc.audit_action:
            ctx.audit(exc.audit_action, {**base, **exc.audit_payload})
        ctx.audit("tool_error", {**base, "error": str(exc), "kind": "refused"},
                  latency_ms=int((time.monotonic() - start) * 1000))
        return ToolResult(call.id, call.name, False, error=str(exc))
    except Exception as exc:  # handler bug or infrastructure failure: report, don't crash the loop
        savepoint.rollback()
        err = f"{type(exc).__name__}: {exc}"
        ctx.audit("tool_error", {**base, "error": err, "kind": "exception"},
                  latency_ms=int((time.monotonic() - start) * 1000))
        return ToolResult(call.id, call.name, False, error=f"tool failed: {err}")
    elapsed_ms = int((time.monotonic() - start) * 1000)
    if elapsed_ms > tool.timeout_s * 1000:
        ctx.audit("tool_slow", {**base, "elapsed_ms": elapsed_ms, "timeout_s": tool.timeout_s})
    ctx.audit("tool_call", {**base, "arguments": args.model_dump(), "result": data}, latency_ms=elapsed_ms)
    return ToolResult(call.id, call.name, True, data=data, terminal=tool.terminal or ctx.terminal)


# Read-only investigation tools register themselves on import (kept in their own module for clarity).
from app.agent import tools_fix, tools_investigation  # noqa: E402,F401
