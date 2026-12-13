"""Scenario runner: plays the human side of a demo scenario against the agent (live or replay)."""

from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy.orm import Session

from app.agent.loop import AgentLoop
from app.agent.worker import should_continue
from app.config import Settings, get_settings
from app.db import audit
from app.db.demo import ensure_demo_users
from app.db.models import Request
from app.llm.provider import LLMProvider

SCENARIOS_PATH = Path(__file__).resolve().parent / "scenarios.yaml"


@lru_cache(maxsize=1)
def load_scenarios() -> dict[str, Any]:
    return yaml.safe_load(SCENARIOS_PATH.read_text(encoding="utf-8"))


class SimulatedUser:
    """Answers with the best keyword match from a fixed bank; each answer is used at most once."""

    def __init__(self, spec: dict[str, Any]):
        self.role = spec["role"]
        self.fallback = spec["fallback"]
        self.answers = [dict(a) for a in spec["answers"]]
        self.used: set[int] = set()

    def answer(self, question: str) -> str:
        q = question.lower()
        scored = []
        for i, a in enumerate(self.answers):
            if i in self.used:
                continue
            score = sum(1 for k in a["keywords"] if k in q)
            if score:
                scored.append((score, -i, i))
        if not scored:
            return self.fallback
        scored.sort(reverse=True)
        picked = [scored[0][2]] + ([scored[1][2]] if len(scored) > 1 and scored[1][0] >= 2 else [])
        self.used.update(picked)
        return " ".join(self.answers[i]["text"] for i in picked)


@dataclass
class ScenarioRun:
    name: str
    request_id: int
    transcript: list[dict[str, Any]] = field(default_factory=list)

    @property
    def questions(self) -> list[dict[str, Any]]:
        return [t for t in self.transcript if t["kind"] == "question"]


def run_scenario(name: str, session: Session, provider: LLMProvider, settings: Settings | None = None,
                 echo=None) -> ScenarioRun:
    sc = load_scenarios()[name]
    settings = settings or get_settings()
    users = ensure_demo_users(session)
    loop = AgentLoop(session, provider, settings=settings)
    echo = echo or (lambda *_: None)

    first = sc.get("opening") or sc["turns"][0]
    opener = users[first["role"]]
    req = Request(requester_id=opener.id, raw_text=first["text"])
    session.add(req)
    session.flush()
    audit.record(session, entity_type="request", entity_id=req.id, actor=f"user:{opener.id}",
                 action="request_created", payload={"raw_text": first["text"], "scenario": name})
    session.commit()
    run = ScenarioRun(name, req.id)

    def send(role: str, text: str):
        user = users[role]
        run.transcript.append({"kind": "human", "role": role, "user_id": user.id, "text": text})
        echo(f"{role}> {text}")
        result = loop.handle_user_message(req, text, author=f"user:{user.id}", principal_role=role)
        for o in result.outbound:
            if o["type"] == "question":
                run.transcript.append({"kind": "question", "audience": o["audience"], "text": o["text"]})
                echo(f"agent -> {o['audience']}? {o['text']}")
            elif o["type"] == "reply":
                run.transcript.append({"kind": "reply", "text": o["text"]})
                echo(f"agent> {o['text']}")
        if result.stop_reason not in ("question", "reply"):
            run.transcript.append({"kind": "stop", "reason": result.stop_reason, "text": result.message})
            echo(f"[stopped: {result.stop_reason}] {result.message}")
        echo(f"   [state={req.status} classification={req.classification} tokens={result.tokens_used}]")
        return _continue(result, role)

    def _continue(result, role):
        """Let the agent keep working on its own while it is mid-investigation (bounded)."""
        n = 0
        while n < sc.get("autonomous_continuations", 0) and should_continue(session, req, result.stop_reason):
            n += 1
            result = loop.continue_work(req, role, "Continue working on this request from the current context "
                                                   "(propose the next state if it is earned). Do not repeat steps "
                                                   "already done.")
            for o in result.outbound:
                if o["type"] == "question":
                    run.transcript.append({"kind": "question", "audience": o["audience"], "text": o["text"]})
                    echo(f"agent -> {o['audience']}? {o['text']}")
                elif o["type"] == "reply":
                    run.transcript.append({"kind": "reply", "text": o["text"]})
                    echo(f"agent> {o['text']}")
            echo(f"   [continued #{n}: stop={result.stop_reason} state={req.status} tokens={result.tokens_used}]")
        return result

    if "turns" in sc:
        for t in sc["turns"]:
            send(t["role"], t["text"])
    else:
        sim = SimulatedUser(sc["simulated_user"])
        result = send(first["role"], first["text"])
        for _ in range(sc.get("max_turns", 6)):
            questions = [o for o in result.outbound if o["type"] == "question" and o["audience"] == sim.role]
            if result.stop_reason != "question" or not questions:
                break
            result = send(sim.role, sim.answer(questions[-1]["text"]))
    return run
