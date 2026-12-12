"""Deterministic request lifecycle.

The LLM may *propose* a transition (via the set_request_state tool); only this module
decides whether it happens. Every successful move writes exactly one audit event.

Some transitions also have a guard: a condition on stored data that must hold, no matter
who asks. The guards encode the human-in-the-loop rules (approval records), so neither
the agent nor a misbehaving API client can skip them.
"""

from collections.abc import Callable
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from app.db import audit
from app.db.models import PRD, Approval, Patch, Request


class State(StrEnum):
    NEW = "NEW"
    GATHERING = "GATHERING"
    CLASSIFIED = "CLASSIFIED"
    BUG_INVESTIGATING = "BUG_INVESTIGATING"
    FIX_PROPOSED = "FIX_PROPOSED"
    TESTING = "TESTING"
    PR_READY = "PR_READY"
    ESCALATED = "ESCALATED"
    PRD_DRAFTING = "PRD_DRAFTING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPROVED = "APPROVED"
    TICKETS_CREATED = "TICKETS_CREATED"
    CONFIG_RESOLVED = "CONFIG_RESOLVED"
    DUPLICATE_LINKED = "DUPLICATE_LINKED"
    MONITORING = "MONITORING"
    CLOSED = "CLOSED"
    REOPENED = "REOPENED"


S = State

TRANSITIONS: dict[State, frozenset[State]] = {
    S.NEW: frozenset({S.GATHERING}),
    S.GATHERING: frozenset({S.CLASSIFIED}),
    # From CLASSIFIED the request takes one resolution path, or goes back to gathering.
    S.CLASSIFIED: frozenset({
        S.GATHERING, S.BUG_INVESTIGATING, S.PRD_DRAFTING, S.CONFIG_RESOLVED, S.DUPLICATE_LINKED,
    }),
    # Investigation can conclude "not a bug" (back to CLASSIFIED to re-route) or need user input.
    S.BUG_INVESTIGATING: frozenset({S.FIX_PROPOSED, S.ESCALATED, S.CLASSIFIED, S.GATHERING}),
    S.FIX_PROPOSED: frozenset({S.TESTING}),
    # Failing tests send the agent back to investigate with a new hypothesis.
    S.TESTING: frozenset({S.PR_READY, S.BUG_INVESTIGATING, S.ESCALATED}),
    # Leaving PR_READY for MONITORING means "merged"; guarded by an engineer approval.
    S.PR_READY: frozenset({S.MONITORING, S.BUG_INVESTIGATING, S.ESCALATED}),
    S.ESCALATED: frozenset({S.BUG_INVESTIGATING, S.GATHERING, S.CLOSED}),
    S.PRD_DRAFTING: frozenset({S.AWAITING_APPROVAL, S.GATHERING}),
    # Approve is guarded; reject / request changes go back to drafting.
    S.AWAITING_APPROVAL: frozenset({S.APPROVED, S.PRD_DRAFTING}),
    S.APPROVED: frozenset({S.TICKETS_CREATED}),
    S.TICKETS_CREATED: frozenset({S.MONITORING}),
    S.CONFIG_RESOLVED: frozenset({S.MONITORING, S.CLOSED}),
    # The requester may reject a suggested duplicate link.
    S.DUPLICATE_LINKED: frozenset({S.CLOSED, S.GATHERING}),
    S.MONITORING: frozenset({S.CLOSED, S.REOPENED}),
    S.CLOSED: frozenset({S.REOPENED}),
    # A reopened request is re-examined; its history is kept.
    S.REOPENED: frozenset({S.GATHERING, S.CLASSIFIED, S.BUG_INVESTIGATING, S.PRD_DRAFTING}),
}

TERMINAL_STATES = frozenset({S.CLOSED})


class IllegalTransition(Exception):
    def __init__(self, request_id: int | None, from_state: str, to_state: str, why: str):
        self.request_id = request_id
        self.from_state = from_state
        self.to_state = to_state
        self.why = why
        super().__init__(f"request {request_id}: {from_state} -> {to_state} refused: {why}")


# ---------------------------------------------------------------- guards

def _latest_approval(session: Session, entity_type: str, entity_id: int) -> Approval | None:
    stmt = (
        select(Approval)
        .where(Approval.entity_type == entity_type, Approval.entity_id == entity_id)
        .order_by(Approval.id.desc())
        .limit(1)
    )
    return session.scalars(stmt).first()


def _prd_version_approved(session: Session, request: Request) -> str | None:
    prd = session.scalars(select(PRD).where(PRD.request_id == request.id).order_by(PRD.id.desc())).first()
    if prd is None or not prd.versions:
        return "no PRD version exists"
    latest = prd.versions[-1]
    approval = _latest_approval(session, "prd_version", latest.id)
    if approval is None or approval.decision != "approved":
        return f"PRD version {latest.version} has no approval record"
    return None


def _patch_approved(session: Session, request: Request) -> str | None:
    patch = session.scalars(
        select(Patch).where(Patch.request_id == request.id, Patch.tests_passed.is_(True)).order_by(Patch.id.desc())
    ).first()
    if patch is None:
        return "no passing patch exists"
    approval = _latest_approval(session, "patch", patch.id)
    if approval is None or approval.decision != "approved":
        return f"patch {patch.id} has no engineer approval record"
    return None


Guard = Callable[[Session, Request], str | None]  # returns a reason to refuse, or None

GUARDS: dict[tuple[State, State], Guard] = {
    (S.AWAITING_APPROVAL, S.APPROVED): _prd_version_approved,
    (S.PR_READY, S.MONITORING): _patch_approved,
}


# ---------------------------------------------------------------- API

def allowed_targets(state: str) -> frozenset[State]:
    return TRANSITIONS.get(State(state), frozenset())


def check(session: Session, request: Request, to_state: str) -> str | None:
    """Return None if the move is allowed, else the reason it is not. Has no side effects."""
    try:
        target = State(to_state)
        current = State(request.status)
    except ValueError:
        return f"unknown state {to_state!r}"
    if target not in TRANSITIONS.get(current, frozenset()):
        allowed = ", ".join(sorted(TRANSITIONS.get(current, frozenset()))) or "none"
        return f"not an allowed transition (allowed from {current}: {allowed})"
    guard = GUARDS.get((current, target))
    if guard is not None:
        return guard(session, request)
    return None


def transition(request: Request, to_state: str, actor: str, reason: str) -> Request:
    """Move `request` to `to_state` or raise IllegalTransition. Writes one audit event on success."""
    session = object_session(request)
    if session is None:
        raise RuntimeError("request must be attached to a session")
    from_state = request.status
    refusal = check(session, request, to_state)
    if refusal is not None:
        raise IllegalTransition(request.id, from_state, to_state, refusal)

    request.status = State(to_state).value
    session.flush()
    audit.record(
        session,
        entity_type="request",
        entity_id=request.id,
        actor=actor,
        action="state_change",
        payload={"from": from_state, "to": request.status, "reason": reason},
    )
    return request
