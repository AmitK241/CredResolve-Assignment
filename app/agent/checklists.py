"""Completeness checks. The LLM fills checklist items via record_fact; this code judges completeness."""

from functools import lru_cache
from pathlib import Path

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import KnowledgeFact, Request

CHECKLIST_PATH = Path(__file__).resolve().parent / "checklists.yaml"


@lru_cache(maxsize=1)
def load_checklists() -> dict:
    with open(CHECKLIST_PATH, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _latest_facts_by_key(session: Session, request_id: int) -> dict[str, KnowledgeFact]:
    facts = session.scalars(
        select(KnowledgeFact).where(KnowledgeFact.request_id == request_id).order_by(KnowledgeFact.id)
    ).all()
    latest: dict[str, KnowledgeFact] = {}
    for f in facts:
        if f.status == "retracted":
            continue
        current = latest.get(f.key)
        # A confirmed fact outranks open ones; a conflicting one is surfaced as such.
        if current is None or f.status == "conflicting" or (f.status == "confirmed" and current.status != "conflicting"):
            latest[f.key] = f
    return latest


def status(session: Session, request: Request, label: str | None = None) -> dict:
    label = label or request.classification
    lists = load_checklists()
    if label not in lists:
        return {"label": label, "items": [], "minimum_met": False, "missing_required": [],
                "note": "no classification yet"}
    facts = _latest_facts_by_key(session, request.id)
    items, missing = [], []
    for item in lists[label]["items"]:
        f = facts.get(item["key"])
        st = f.status if f else "missing"
        items.append({"key": item["key"], "description": item["description"], "required": item["required"],
                      "status": st, "fact_id": f.id if f else None})
        if item["required"] and st != "confirmed":
            missing.append(item["key"])
    return {"label": label, "items": items, "minimum_met": not missing, "missing_required": missing}
