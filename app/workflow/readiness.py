"""Extra preconditions for transitions the *agent* proposes.

The state machine says which moves exist. These rules say when the agent has earned them:
it must have classified the request, the classification must match the path, and the
checklist minimum for that classification must be met with confirmed facts.
Admins overriding through the API are not subject to these (but are still audited and
still bound by the state machine's guards).
"""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agent import checklists
from app.db.models import Conflict, Investigation, Patch, Request
from app.workflow.state_machine import State

PATH_LABELS: dict[State, tuple[str, ...]] = {
    State.BUG_INVESTIGATING: ("bug",),
    State.PRD_DRAFTING: ("new_feature", "enhancement"),
    State.CONFIG_RESOLVED: ("configuration",),
    State.DUPLICATE_LINKED: ("duplicate",),
}


def readiness_refusal(session: Session, request: Request, target: str) -> str | None:
    try:
        to = State(target)
    except ValueError:
        return None  # the state machine reports unknown states
    if to == State.CLASSIFIED and request.classification is None:
        return "call propose_classification before moving to CLASSIFIED"
    if (to == State.CLASSIFIED and request.status == State.BUG_INVESTIGATING
            and request.classification == "bug"):
        return ("the request is already classified as bug and under investigation; keep investigating. Move back "
                "to CLASSIFIED only after propose_classification records a different label")
    if to in PATH_LABELS:
        if request.classification not in PATH_LABELS[to]:
            return (f"{to} requires classification in {PATH_LABELS[to]}, "
                    f"current classification is {request.classification!r}")
        cl = checklists.status(session, request)
        if not cl["minimum_met"]:
            return f"checklist minimum not met; missing confirmed facts: {cl['missing_required']}"
    if to == State.FIX_PROPOSED:
        failed = session.scalar(select(func.count()).select_from(Patch).where(
            Patch.request_id == request.id, Patch.tests_passed.is_(False))) or 0
        attempt = failed + 1
        supported = session.scalars(select(Investigation).where(
            Investigation.request_id == request.id, Investigation.attempt == attempt,
            Investigation.status.in_(("supported", "confirmed")))).first()
        if supported is None:
            return (f"attempt {attempt} needs a supported hypothesis recorded for this attempt (record_hypothesis "
                    "with evidence)" + (" that explains why the previous fix failed" if failed else ""))
    if to == State.AWAITING_APPROVAL:
        open_conflicts = session.scalars(
            select(Conflict).where(Conflict.request_id == request.id, Conflict.status == "open")
        ).all()
        if open_conflicts:
            return f"unresolved conflicts must be decided by an approver first: {[c.topic for c in open_conflicts]}"
    return None
