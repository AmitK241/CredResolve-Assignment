"""Demo users: one per role, ids 1..5 in ROLES order."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import ROLES, User

DEMO_NAMES = {
    "requester": "Ravi (ops lead)",
    "product_manager": "Priya (product manager)",
    "engineer": "Esha (engineer)",
    "approver": "Arun (head of operations, approver)",
    "admin": "Admin",
}


def ensure_demo_users(session: Session) -> dict[str, User]:
    if session.scalar(select(User).limit(1)) is None:
        for role in ROLES:
            session.add(User(name=DEMO_NAMES[role], role=role))
        session.commit()
    users: dict[str, User] = {}
    for u in session.scalars(select(User).order_by(User.id)):
        users.setdefault(u.role, u)
    return users
