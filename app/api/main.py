"""HTTP API. Every route depends on require_role(...)."""

import json
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent.loop import AgentLoop
from app.api.demo_chat import build_offline_provider
from app.auth.roles import ALL_ROLES, Role, require_role
from app.config import PROJECT_ROOT, Settings, get_settings
from app.db import audit
from app.db.models import (
    ClassificationHistory,
    ConversationMessage,
    KnowledgeFact,
    Patch,
    Request,
    User,
)
from app.db.session import get_session
from app.sandbox.guard import PathDenied, safe_path
from app.workflow import fix
from app.workflow import state_machine as sm

R = Role


class CreateRequestIn(BaseModel):
    raw_text: str = Field(min_length=1, max_length=10_000)


class MessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=10_000)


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


def _classification_history_out(session: Session, request_id: int) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(ClassificationHistory)
        .where(ClassificationHistory.request_id == request_id)
        .order_by(ClassificationHistory.id)
    ).all()
    return [
        {
            "id": h.id,
            "label": h.label,
            "confidence": h.confidence,
            "reasoning": h.reasoning,
            "actor": h.actor,
            "created_at": h.created_at.isoformat() if h.created_at else None,
        }
        for h in rows
    ]


def _facts_out(session: Session, request_id: int) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(KnowledgeFact).where(KnowledgeFact.request_id == request_id).order_by(KnowledgeFact.id)
    ).all()
    return [
        {
            "id": f.id,
            "key": f.key,
            "value": f.value,
            "source": f.source,
            "confidence": f.confidence,
            "status": f.status,
        }
        for f in rows
    ]


def _messages_out(session: Session, request_id: int) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(ConversationMessage)
        .where(ConversationMessage.request_id == request_id)
        .order_by(ConversationMessage.id)
    ).all()
    return [
        {
            "id": m.id,
            "role": m.role,
            "content": m.content,
            "author": m.author,
            "created_at": m.created_at.isoformat() if m.created_at else None,
        }
        for m in rows
    ]


def _parse_md_table(lines: list[str], start_idx: int) -> tuple[list[dict[str, str]], int]:
    headers = [h.strip() for h in lines[start_idx].strip().strip("|").split("|")]
    rows: list[dict[str, str]] = []
    idx = start_idx + 2  # skip separator row
    while idx < len(lines) and lines[idx].strip().startswith("|"):
        cells = [c.strip() for c in lines[idx].strip().strip("|").split("|")]
        if len(cells) == len(headers):
            rows.append(dict(zip(headers, cells)))
        idx += 1
    return rows, idx


def _parse_evals_md(markdown: str) -> dict[str, Any]:
    lines = markdown.splitlines()
    metrics: list[dict[str, str]] = []
    cases: list[dict[str, str]] = []
    confusion = ""
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("| Metric |"):
            metrics, i = _parse_md_table(lines, i)
            continue
        if line.startswith("| Case |"):
            cases, i = _parse_md_table(lines, i)
            continue
        if line.startswith("Confusion"):
            confusion = line
        i += 1
    return {"markdown": markdown, "metrics": metrics, "cases": cases, "confusion": confusion}


def _load_visible(session: Session, request_id: int, user: User) -> Request:
    req = session.get(Request, request_id)
    if req is None or (user.role == R.REQUESTER and req.requester_id != user.id):
        raise HTTPException(status_code=404, detail="request not found")
    return req


def create_app() -> FastAPI:
    app = FastAPI(title="Autonomous Product Agent")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/requests")
    def list_requests(
        user: User = Depends(require_role(*ALL_ROLES)),
        session: Session = Depends(get_session),
    ) -> list[dict]:
        stmt = select(Request).order_by(Request.id.desc()).limit(50)
        if user.role == R.REQUESTER:
            stmt = stmt.where(Request.requester_id == user.id)
        return [_request_out(r) for r in session.scalars(stmt).all()]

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

    @app.post("/api/requests/{request_id}/messages")
    def post_message(
        request_id: int,
        body: MessageIn,
        user: User = Depends(require_role(R.REQUESTER, R.PRODUCT_MANAGER, R.ADMIN)),
        session: Session = Depends(get_session),
        settings: Settings = Depends(get_app_settings),
    ) -> dict:
        """Run one offline (replay/scripted) turn of the agent loop on this request."""
        req = _load_visible(session, request_id, user)
        provider, eff_settings, mode = build_offline_provider(session, req, user.id, settings)
        loop = AgentLoop(session, provider, settings=eff_settings, max_steps=14)
        result = loop.handle_user_message(req, body.text, author=f"user:{user.id}", principal_role=user.role)
        return {
            "request": _request_out(req),
            "reply": result.message,
            "stop_reason": result.stop_reason,
            "steps": result.steps,
            "tokens_used": result.tokens_used,
            "mode": mode,
            "outbound": result.outbound,
            "classification_history": _classification_history_out(session, req.id),
            "facts": _facts_out(session, req.id),
            "messages": _messages_out(session, req.id),
        }

    @app.get("/api/requests/{request_id}/timeline")
    def get_timeline(
        request_id: int,
        user: User = Depends(require_role(*ALL_ROLES)),
        session: Session = Depends(get_session),
    ) -> dict:
        req = _load_visible(session, request_id, user)
        events = []
        for ev in audit.events_for(session, "request", req.id):
            payload = json.loads(ev.payload_json or "{}")
            for k in ("system", "messages"):
                if k in payload:
                    payload[k] = f"<{len(json.dumps(payload[k]))} chars>"
            events.append({
                "id": ev.id,
                "created_at": ev.created_at.isoformat() if ev.created_at else None,
                "actor": ev.actor,
                "action": ev.action,
                "provider": ev.provider,
                "model": ev.model,
                "input_tokens": ev.input_tokens,
                "output_tokens": ev.output_tokens,
                "latency_ms": ev.latency_ms,
                "payload": payload,
            })
        return {
            "request": _request_out(req),
            "append_only": True,
            "classification_history": _classification_history_out(session, req.id),
            "facts": _facts_out(session, req.id),
            "messages": _messages_out(session, req.id),
            "events": events,
        }

    @app.get("/api/state-machine")
    def get_state_machine(
        _user: User = Depends(require_role(*ALL_ROLES)),
    ) -> dict:
        guard_notes = {
            ("AWAITING_APPROVAL", "APPROVED"): "Guard: requires an approved record on the latest PRD version.",
            ("PR_READY", "MONITORING"): "Guard: requires a passing patch with an engineer approval record.",
        }
        transitions = []
        for src, targets in sm.TRANSITIONS.items():
            for dst in sorted(targets, key=lambda s: s.value):
                key = (src.value, dst.value)
                transitions.append({
                    "from": src.value,
                    "to": dst.value,
                    "guard": guard_notes.get(key),
                })
        return {
            "states": [s.value for s in sm.State],
            "terminal_states": sorted(s.value for s in sm.TERMINAL_STATES),
            "transitions": transitions,
            "role_rules": {
                "agent": "Proposes transitions via set_request_state; validated by readiness rules + state machine.",
                "admin": "Manual override via POST /api/requests/{id}/transition (still validated by state machine + guards).",
                "engineer": "Approves patches and merges PR_READY -> MONITORING via POST /api/requests/{id}/patches/{patch_id}/decision or /merge.",
            },
        }

    @app.get("/api/safety/check-path")
    def check_safety_path(
        path: str = Query(..., min_length=1, max_length=300),
        _user: User = Depends(require_role(*ALL_ROLES)),
        settings: Settings = Depends(get_app_settings),
    ) -> dict:
        try:
            safe_path(settings.sandbox_path, path)
            return {
                "path": path,
                "allowed": True,
                "result": "Allowed: inside sandbox_app and not a secret or protected path (contents not read).",
                "enforced_by": "app/sandbox/guard.py:safe_path",
            }
        except PathDenied as exc:
            return {
                "path": path,
                "allowed": False,
                "result": f"BLOCKED: {exc}",
                "enforced_by": "app/sandbox/guard.py:safe_path",
            }

    @app.get("/api/evals/latest")
    def get_latest_evals(_user: User = Depends(require_role(*ALL_ROLES))) -> dict:
        path = PROJECT_ROOT / "evals" / "results" / "latest.md"
        if not path.exists():
            raise HTTPException(status_code=404, detail="evals/results/latest.md not found")
        return _parse_evals_md(path.read_text(encoding="utf-8"))

    @app.get("/api/docs/limitations")
    def get_limitations_doc(_user: User = Depends(require_role(*ALL_ROLES))) -> dict:
        path = PROJECT_ROOT / "docs" / "limitations.md"
        if not path.exists():
            raise HTTPException(status_code=404, detail="docs/limitations.md not found")
        return {"markdown": path.read_text(encoding="utf-8")}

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
