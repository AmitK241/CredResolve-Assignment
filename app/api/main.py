"""HTTP API. Every route depends on require_role(...)."""

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth.roles import ALL_ROLES, Role, require_role
from app.db import audit
from app.db.models import Request, User
from app.db.session import get_session
from app.workflow import state_machine as sm

R = Role


class CreateRequestIn(BaseModel):
    raw_text: str = Field(min_length=1, max_length=10_000)


class TransitionIn(BaseModel):
    to_state: str
    reason: str = Field(min_length=3, max_length=2_000)


def _request_out(r: Request) -> dict:
    return {
        "id": r.id,
        "requester_id": r.requester_id,
        "raw_text": r.raw_text,
        "status": r.status,
        "classification": r.classification,
        "classification_confidence": r.classification_confidence,
        "version": r.version,
    }


def _load_visible(session: Session, request_id: int, user: User) -> Request:
    req = session.get(Request, request_id)
    if req is None or (user.role == R.REQUESTER and req.requester_id != user.id):
        raise HTTPException(status_code=404, detail="request not found")
    return req


def create_app() -> FastAPI:
    app = FastAPI(title="Autonomous Product Agent")

    @app.post("/api/requests", status_code=201)
    def create_request(
        body: CreateRequestIn,
        user: User = Depends(require_role(R.REQUESTER, R.PRODUCT_MANAGER, R.ADMIN)),
        session: Session = Depends(get_session),
    ) -> dict:
        req = Request(requester_id=user.id, raw_text=body.raw_text)
        session.add(req)
        session.flush()
        audit.record(session, entity_type="request", entity_id=req.id, actor=f"user:{user.id}",
                     action="request_created", payload={"raw_text": body.raw_text})
        session.commit()
        return _request_out(req)

    @app.get("/api/requests/{request_id}")
    def get_request(
        request_id: int,
        user: User = Depends(require_role(*ALL_ROLES)),
        session: Session = Depends(get_session),
    ) -> dict:
        return _request_out(_load_visible(session, request_id, user))

    @app.post("/api/requests/{request_id}/transition")
    def manual_transition(
        request_id: int,
        body: TransitionIn,
        user: User = Depends(require_role(R.ADMIN)),
        session: Session = Depends(get_session),
    ) -> dict:
        """Admin override. Still validated by the state machine and its guards."""
        req = _load_visible(session, request_id, user)
        try:
            sm.transition(req, body.to_state, actor=f"user:{user.id}", reason=body.reason)
        except sm.IllegalTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        session.commit()
        return _request_out(req)

    return app


app = create_app()
