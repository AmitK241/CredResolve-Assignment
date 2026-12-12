"""Phase 2: persistence, state machine, audit trail, roles."""

import ast
import json
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.db import audit
from app.db.base import AppendOnlyViolation
from app.db.models import PRD, Approval, AuditEvent, ClassificationHistory, Patch, PRDVersion
from app.workflow import state_machine as sm
from app.workflow.classification import record_classification

APP_DIR = Path(__file__).resolve().parent.parent / "app"


def _audit_count(session, action="state_change"):
    return session.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.action == action))


def test_illegal_transition_rejected(session, make_request):
    req = make_request(status="NEW")
    before = _audit_count(session)

    with pytest.raises(sm.IllegalTransition) as exc:
        sm.transition(req, "PR_READY", actor="agent", reason="skip ahead")
    assert "not an allowed transition" in exc.value.why
    assert req.status == "NEW"

    with pytest.raises(sm.IllegalTransition):
        sm.transition(req, "NOT_A_STATE", actor="agent", reason="made up")

    # Guarded moves are refused without the approval record, even though the edge exists.
    req2 = make_request(status="AWAITING_APPROVAL")
    with pytest.raises(sm.IllegalTransition) as exc:
        sm.transition(req2, "APPROVED", actor="agent", reason="looks good to me")
    assert "PRD" in exc.value.why
    req3 = make_request(status="PR_READY")
    with pytest.raises(sm.IllegalTransition) as exc:
        sm.transition(req3, "MONITORING", actor="agent", reason="merge it")
    assert "patch" in exc.value.why

    assert _audit_count(session) == before


def _satisfy_guard(session, users, req, edge):
    """Create the human approval record a guarded edge requires."""
    if edge == (sm.State.AWAITING_APPROVAL, sm.State.APPROVED):
        prd = PRD(request_id=req.id, title="t", status="awaiting_approval", current_version=1)
        session.add(prd)
        session.flush()
        v = PRDVersion(prd_id=prd.id, version=1, content_md="# PRD")
        session.add(v)
        session.flush()
        session.add(Approval(entity_type="prd_version", entity_id=v.id,
                             approver_id=users["approver"].id, decision="approved"))
    elif edge == (sm.State.PR_READY, sm.State.MONITORING):
        p = Patch(request_id=req.id, branch=f"fix/req-{req.id}", tests_passed=True)
        session.add(p)
        session.flush()
        session.add(Approval(entity_type="patch", entity_id=p.id,
                             approver_id=users["engineer"].id, decision="approved"))
    session.flush()


def test_every_transition_writes_audit(session, users, make_request):
    edges = [(src, dst) for src, targets in sm.TRANSITIONS.items() for dst in sorted(targets)]
    assert len(edges) > 30
    for src, dst in edges:
        req = make_request(status=src.value)
        if (src, dst) in sm.GUARDS:
            _satisfy_guard(session, users, req, (src, dst))
        before = audit.events_for(session, "request", req.id)

        sm.transition(req, dst.value, actor="agent", reason=f"test {src}->{dst}")
        session.commit()

        after = audit.events_for(session, "request", req.id)
        new = after[len(before):]
        assert len(new) == 1, f"{src}->{dst} wrote {len(new)} audit events"
        assert new[0].action == "state_change"
        assert json.loads(new[0].payload_json) == {"from": src.value, "to": dst.value,
                                                   "reason": f"test {src}->{dst}"}
        assert new[0].actor == "agent"
        assert req.status == dst.value


def test_audit_has_no_update_or_delete(session, make_request):
    # 1. No function in the audit module (or anywhere in app/) updates or deletes audit rows.
    audit_tree = ast.parse((APP_DIR / "db" / "audit.py").read_text(encoding="utf-8"))
    names = [n.name for n in ast.walk(audit_tree) if isinstance(n, ast.FunctionDef)]
    assert names, "audit module should define functions"
    for name in names:
        assert not any(w in name.lower() for w in ("update", "delete", "remove", "edit", "purge")), name
    for py in APP_DIR.rglob("*.py"):
        src = py.read_text(encoding="utf-8")
        for forbidden in ("update(AuditEvent", "delete(AuditEvent", "UPDATE audit_events", "DELETE FROM audit_events"):
            assert forbidden not in src, f"{py} contains {forbidden!r}"

    # 2. The ORM refuses to flush a modified or deleted audit row.
    req = make_request()
    ev = audit.record(session, entity_type="request", entity_id=req.id, actor="agent", action="probe")
    session.commit()
    ev.action = "tampered"
    with pytest.raises(AppendOnlyViolation):
        session.flush()
    session.rollback()
    session.delete(session.get(AuditEvent, ev.id))
    with pytest.raises(AppendOnlyViolation):
        session.flush()
    session.rollback()

    # 3. The database itself refuses raw SQL changes.
    with pytest.raises(IntegrityError, match="append-only"):
        session.execute(text("UPDATE audit_events SET action='x' WHERE id=:i"), {"i": ev.id})
    session.rollback()
    with pytest.raises(IntegrityError, match="append-only"):
        session.execute(text("DELETE FROM audit_events WHERE id=:i"), {"i": ev.id})
    session.rollback()
    assert session.get(AuditEvent, ev.id).action == "probe"


def test_reopen_keeps_classification_history(session, users, make_request):
    req = make_request(status="NEW")
    sm.transition(req, "GATHERING", "agent", "need details")
    record_classification(session, req, "bug", 0.6, "User says the system blocks calls after 7 PM.")
    sm.transition(req, "CLASSIFIED", "agent", "enough info")
    record_classification(session, req, "configuration", 0.85,
                          "call_policy.yaml sets call_window_end=19:00; this is policy, not a defect.")
    sm.transition(req, "CONFIG_RESOLVED", "agent", "explained policy")
    sm.transition(req, "MONITORING", "agent", "await confirmation")
    sm.transition(req, "CLOSED", "agent", "requester confirmed")
    session.commit()

    sm.transition(req, "REOPENED", "user:1", "still cannot call at 7:30 PM in team north")
    session.commit()

    history = session.scalars(
        select(ClassificationHistory).where(ClassificationHistory.request_id == req.id)
        .order_by(ClassificationHistory.id)
    ).all()
    assert [h.label for h in history] == ["bug", "configuration"]
    assert history[0].reasoning.startswith("User says")
    assert req.classification == "configuration"
    assert req.status == "REOPENED"
    # Reopened requests can be re-routed; the history stays.
    sm.transition(req, "CLASSIFIED", "agent", "re-examine")
    record_classification(session, req, "bug", 0.7, "Override flag for team north is ignored.")
    session.commit()
    assert session.scalar(
        select(func.count()).select_from(ClassificationHistory).where(ClassificationHistory.request_id == req.id)
    ) == 3


def test_role_check_denies_wrong_role(api_client, session, users):
    requester, engineer, admin = users["requester"], users["engineer"], users["admin"]

    # Engineers cannot file requests; requesters can.
    denied = api_client.post("/api/requests", json={"raw_text": "x"}, headers={"X-User-Id": str(engineer.id)})
    assert denied.status_code == 403
    ok = api_client.post("/api/requests", json={"raw_text": "Dialer is slow"},
                         headers={"X-User-Id": str(requester.id)})
    assert ok.status_code == 201
    rid = ok.json()["id"]

    # Only admins may force a transition; requesters may not.
    r = api_client.post(f"/api/requests/{rid}/transition", json={"to_state": "GATHERING", "reason": "start gathering"},
                        headers={"X-User-Id": str(requester.id)})
    assert r.status_code == 403
    r = api_client.post(f"/api/requests/{rid}/transition", json={"to_state": "GATHERING", "reason": "start gathering"},
                        headers={"X-User-Id": str(admin.id)})
    assert r.status_code == 200 and r.json()["status"] == "GATHERING"

    # Missing identity is 401, not 403.
    assert api_client.post("/api/requests", json={"raw_text": "x"}).status_code == 401

    # Denials are audited.
    session.expire_all()
    assert _audit_count(session, "access_denied") == 2
