"""HTTP API. Every route depends on require_role(...)."""

from typing import Literal

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth.roles import ALL_ROLES, Role, require_role
from app.config import Settings, get_settings
from app.db import audit
from app.db.models import Patch, Request, User
from app.db.session import get_session
from app.workflow import fix
from app.workflow import state_machine as sm

R = Role


class CreateRequestIn(BaseModel):
    raw_text: str = Field(min_length=1, max_length=10_000)


class TransitionIn(BaseModel):
    to_state: str
    reason: str = Field(min_length=3, max_length=2_000)


class PatchDecisionIn(BaseModel):
    decision: Literal["approved", "rejected"]
    note: str | None = Field(default=None, max_length=2_000)
    merge: bool = Field(default=True, description="Merge into sandbox main right after approving.")


def get_app_settings() -> Settings:
    return get_settings()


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

    @app.post("/api/requests/{request_id}/patches/{patch_id}/decision")
    def decide_patch(
        request_id: int,
        patch_id: int,
        body: PatchDecisionIn,
        user: User = Depends(require_role(R.ENGINEER)),
        session: Session = Depends(get_session),
        settings: Settings = Depends(get_app_settings),
    ) -> dict:
        """Human gate. Writes an approval row; an approved fix may then be merged into sandbox main."""
        req = _load_visible(session, request_id, user)
        patch = session.get(Patch, patch_id)
        if patch is None or patch.request_id != req.id:
            raise HTTPException(status_code=404, detail="patch not found")
        try:
            approval = fix.record_patch_decision(session, req, patch, user, body.decision, body.note)
            session.commit()
            commit = None
            if body.decision == "approved" and body.merge:
                commit = fix.merge_approved_fix(session, req, settings, user)
                session.commit()
        except fix.MergeRefused as exc:
            session.commit()  # keep the audit of the refusal
            raise HTTPException(status_code=409, detail=str(exc))
        return {"approval_id": approval.id, "decision": approval.decision, "merged_commit": commit,
                "request": _request_out(req)}

    @app.post("/api/requests/{request_id}/merge")
    def merge_fix(
        request_id: int,
        user: User = Depends(require_role(R.ENGINEER)),
        session: Session = Depends(get_session),
        settings: Settings = Depends(get_app_settings),
    ) -> dict:
        """Merge an already-approved fix. Refused (409) without an approval row."""
        req = _load_visible(session, request_id, user)
        try:
            commit = fix.merge_approved_fix(session, req, settings, user)
        except fix.MergeRefused as exc:
            session.commit()
            raise HTTPException(status_code=409, detail=str(exc))
        session.commit()
        return {"merged_commit": commit, "request": _request_out(req)}

    return app


app = create_app()
