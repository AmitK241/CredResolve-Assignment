"""Human gate for code changes: approval rows and the merge they unlock.

The agent has no tool that reaches this module. Only the engineer-only API routes call it.
merge_approved_fix() re-checks the approval itself (defence in depth) and then the state machine's
PR_READY -> MONITORING guard checks it again.
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import audit
from app.db.models import Approval, Patch, Request, User
from app.sandbox import worktree as wt
from app.workflow import state_machine as sm


class MergeRefused(Exception):
    pass


def latest_passing_patch(session: Session, request: Request) -> Patch | None:
    return session.scalars(select(Patch).where(Patch.request_id == request.id, Patch.tests_passed.is_(True))
                           .order_by(Patch.id.desc())).first()


def record_patch_decision(session: Session, request: Request, patch: Patch, user: User, decision: str,
                          note: str | None) -> Approval:
    if patch.request_id != request.id:
        raise MergeRefused("patch does not belong to this request")
    if patch.tests_passed is not True:
        raise MergeRefused("only a patch with passing tests can be approved")
    approval = Approval(entity_type="patch", entity_id=patch.id, approver_id=user.id, decision=decision, note=note)
    session.add(approval)
    session.flush()
    audit.record(session, entity_type="request", entity_id=request.id, actor=f"user:{user.id}",
                 action="patch_decision", payload={"patch_id": patch.id, "decision": decision, "note": note,
                                                   "approval_id": approval.id})
    return approval


def merge_approved_fix(session: Session, request: Request, settings: Settings, user: User) -> str:
    """Merge the approved fix branch into sandbox main. Refuses without an approval row."""
    patch = latest_passing_patch(session, request)
    if patch is None:
        raise MergeRefused("no passing patch to merge")
    approval = session.scalars(select(Approval).where(Approval.entity_type == "patch", Approval.entity_id == patch.id)
                               .order_by(Approval.id.desc())).first()
    if approval is None or approval.decision != "approved":
        audit.record(session, entity_type="request", entity_id=request.id, actor=f"user:{user.id}",
                     action="merge_refused", payload={"patch_id": patch.id, "reason": "no approval record"})
        raise MergeRefused(f"patch {patch.id} has no engineer approval record")
    if request.status != sm.State.PR_READY:
        raise MergeRefused(f"request must be PR_READY to merge (is {request.status})")
    # The guard on PR_READY -> MONITORING is checked before touching git.
    refusal = sm.check(session, request, sm.State.MONITORING)
    if refusal:
        raise MergeRefused(refusal)
    commit = wt.merge_branch(settings, request.id, merged_by=f"{user.name} (user:{user.id})", approval_id=approval.id)
    sm.transition(request, sm.State.MONITORING, actor=f"user:{user.id}",
                  reason=f"fix merged into sandbox main as {commit[:10]} after approval #{approval.id}")
    audit.record(session, entity_type="request", entity_id=request.id, actor=f"user:{user.id}",
                 action="merged", payload={"patch_id": patch.id, "approval_id": approval.id, "commit": commit,
                                           "branch": wt.branch_name(request.id)})
    return commit
