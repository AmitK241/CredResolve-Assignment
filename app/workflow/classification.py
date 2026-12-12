"""Classification records. History is append-only: a new label never overwrites an old one."""

from sqlalchemy.orm import Session

from app.db import audit
from app.db.models import ClassificationHistory, Request

LABELS = ("bug", "new_feature", "enhancement", "configuration", "duplicate")


class InvalidClassification(ValueError):
    pass


def record_classification(
    session: Session, request: Request, label: str, confidence: float, reasoning: str, actor: str = "agent"
) -> ClassificationHistory:
    if label not in LABELS:
        raise InvalidClassification(f"label must be one of {LABELS}, got {label!r}")
    if not 0.0 <= confidence <= 1.0:
        raise InvalidClassification("confidence must be between 0 and 1")
    if not reasoning.strip():
        raise InvalidClassification("reasoning is required")

    previous = request.classification
    entry = ClassificationHistory(
        request_id=request.id, label=label, confidence=confidence, reasoning=reasoning, actor=actor
    )
    session.add(entry)
    request.classification = label
    request.classification_confidence = confidence
    session.flush()
    audit.record(
        session,
        entity_type="request",
        entity_id=request.id,
        actor=actor,
        action="classification" if previous is None else "reclassification",
        payload={"previous": previous, "label": label, "confidence": confidence, "reasoning": reasoning},
    )
    return entry
