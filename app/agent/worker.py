"""When the agent should keep working without a human message (bounded by the caller)."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent import checklists
from app.db.models import Investigation, Request

AUTONOMOUS_STATES = {"BUG_INVESTIGATING"}


def investigation_concluded(session: Session, req: Request) -> bool:
    """Supported/confirmed cause(s) recorded and at least one alternative ruled out."""
    statuses = [i.status for i in session.scalars(select(Investigation).where(Investigation.request_id == req.id))]
    return any(s in ("supported", "confirmed") for s in statuses) and "rejected" in statuses


def should_continue(session: Session, req: Request, stop_reason: str) -> bool:
    if stop_reason not in ("step_limit", "reply"):
        return False  # waiting on a human, out of budget, or provider down
    if req.status in AUTONOMOUS_STATES:
        return not investigation_concluded(session, req)
    if req.status == "CLASSIFIED" and req.classification == "bug":
        return checklists.status(session, req)["minimum_met"]
    return False
