"""Append-only audit trail.

This module deliberately exposes only functions that INSERT or READ. There is no
update or delete path for audit events anywhere in the code base; the database
triggers and the ORM flush hook in app/db/base.py reject any attempt.
"""

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import AuditEvent


def _to_json(payload: Any) -> str:
    return json.dumps(payload if payload is not None else {}, default=str, ensure_ascii=False)


def record(
    session: Session,
    *,
    entity_type: str,
    entity_id: int | None,
    actor: str,
    action: str,
    payload: Any = None,
    provider: str | None = None,
    model: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    latency_ms: int | None = None,
) -> AuditEvent:
    """Add one audit event to the session. The caller's transaction commits it."""
    event = AuditEvent(
        entity_type=entity_type,
        entity_id=entity_id,
        actor=actor,
        action=action,
        payload_json=_to_json(payload),
        provider=provider,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        latency_ms=latency_ms,
    )
    session.add(event)
    session.flush()
    return event


def events_for(session: Session, entity_type: str, entity_id: int) -> list[AuditEvent]:
    stmt = (
        select(AuditEvent)
        .where(AuditEvent.entity_type == entity_type, AuditEvent.entity_id == entity_id)
        .order_by(AuditEvent.id)
    )
    return list(session.scalars(stmt))
