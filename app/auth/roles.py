"""Roles and their enforcement on API routes.

Identity is a demo mechanism: the caller sends ``X-User-Id`` and we look the user up.
Real deployments would put an identity provider in front (see docs/limitations.md);
the role checks below would stay the same.
"""

from enum import StrEnum

from fastapi import Depends, Header, HTTPException, Request as HttpRequest
from sqlalchemy.orm import Session

from app.db import audit
from app.db.models import User
from app.db.session import get_session


class Role(StrEnum):
    REQUESTER = "requester"
    PRODUCT_MANAGER = "product_manager"
    ENGINEER = "engineer"
    APPROVER = "approver"
    ADMIN = "admin"


ALL_ROLES = tuple(Role)


def get_current_user(
    x_user_id: int | None = Header(default=None),
    session: Session = Depends(get_session),
) -> User:
    if x_user_id is None:
        raise HTTPException(status_code=401, detail="X-User-Id header required")
    user = session.get(User, x_user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="unknown user")
    return user


def require_role(*roles: Role | str):
    """FastAPI dependency factory: allow the call only if the user has one of `roles`.

    Denials are written to the audit log. There is no implicit superuser: if admins may
    call a route, the route lists Role.ADMIN.
    """
    if not roles:
        raise ValueError("require_role needs at least one role")
    allowed = frozenset(Role(r).value for r in roles)

    def dependency(
        http_request: HttpRequest,
        user: User = Depends(get_current_user),
        session: Session = Depends(get_session),
    ) -> User:
        if user.role not in allowed:
            audit.record(
                session,
                entity_type="user",
                entity_id=user.id,
                actor=f"user:{user.id}",
                action="access_denied",
                payload={"path": http_request.url.path, "method": http_request.method,
                         "role": user.role, "allowed": sorted(allowed)},
            )
            session.commit()
            raise HTTPException(status_code=403, detail=f"role {user.role!r} may not call this route")
        return user

    dependency.required_roles = allowed  # read by the route-coverage test
    return dependency
