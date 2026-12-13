"""Record / replay of LLM responses.

RecordingProvider wraps a live provider and stores every response, in call order, together with a
digest of the request that produced it. ReplayProvider returns the stored responses in the same
order without any network access.

Replay is sequential, not keyed by digest: the agent's own code is deterministic given the same
responses, so the same calls happen in the same order. Digest differences (e.g. after a prompt edit)
are counted in `mismatches` so a test or report can tell the fixture is stale; they do not fail
replay unless strict=True.
"""

import hashlib
import json
import os
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.llm.provider import LLMError, LLMProvider, LLMResponse, ToolCall, ToolSpec


def request_digest(system: str, messages: list[dict], tools: list[ToolSpec] | None, model: str) -> str:
    blob = json.dumps({"system": system, "messages": messages, "tools": [t.name for t in tools or []],
                       "model": model}, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _response_to_dict(r: LLMResponse) -> dict[str, Any]:
    d = asdict(r)
    d.pop("raw", None)
    return d


def _response_from_dict(d: dict[str, Any]) -> LLMResponse:
    calls = [ToolCall(**c) for c in d.get("tool_calls", [])]
    fields = {k: v for k, v in d.items() if k not in ("tool_calls", "raw")}
    return LLMResponse(tool_calls=calls, **fields)


class RecordingProvider:
    def __init__(self, inner: LLMProvider):
        self.inner = inner
        self.name = inner.name
        self.calls: list[dict[str, Any]] = []

    def complete(self, system, messages, tools, model, max_tokens, tool_choice=None) -> LLMResponse:
        try:
            resp = self.inner.complete(system, messages, tools, model, max_tokens, tool_choice=tool_choice)
        except LLMError as exc:
            self.calls.append({"digest": request_digest(system, messages, tools, model), "model": model,
                               "tools": [t.name for t in tools or []], "tool_choice": tool_choice,
                               "error": {"type": type(exc).__name__, "message": str(exc)[:1000]}})
            raise
        self.calls.append({
            "digest": request_digest(system, messages, tools, model),
            "model": model,
            "tools": [t.name for t in tools or []],
            "tool_choice": tool_choice,
            "response": _response_to_dict(resp),
        })
        return resp

    def save(self, path: Path, **meta: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        doc = {"recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "provider": self.name, **meta, "calls": self.calls}
        path.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")


class ReplayExhausted(RuntimeError):
    pass


class ReplayProvider:
    name = "replay"

    def __init__(self, fixture: Path | dict, strict: bool = False):
        self.fixture = fixture if isinstance(fixture, dict) else json.loads(Path(fixture).read_text(encoding="utf-8"))
        self.calls = list(self.fixture["calls"])
        self.position = 0
        self.strict = strict
        self.mismatches: list[dict[str, Any]] = []

    def complete(self, system, messages, tools, model, max_tokens, tool_choice=None) -> LLMResponse:
        if self.position >= len(self.calls):
            raise ReplayExhausted(f"fixture has {len(self.calls)} recorded calls; call #{self.position + 1} requested")
        rec = self.calls[self.position]
        self.position += 1
        digest = request_digest(system, messages, tools, model)
        if digest != rec["digest"] or model != rec["model"]:
            self.mismatches.append({"call": self.position, "expected": rec["digest"], "got": digest,
                                    "expected_model": rec["model"], "got_model": model})
            if self.strict:
                raise ReplayExhausted(f"request #{self.position} differs from the recording (stale fixture)")
        if "error" in rec:
            raise LLMError(f"[replayed] {rec['error']['type']}: {rec['error']['message']}")
        return _response_from_dict(rec["response"])

    @property
    def remaining(self) -> int:
        return len(self.calls) - self.position


class ResumeProvider:
    """Replay a recorded prefix, then continue live; everything is re-recorded into one fixture."""

    def __init__(self, fixture: Path | dict, live: LLMProvider):
        self.replay = ReplayProvider(fixture)
        self.fixture = self.replay.fixture
        self.recorder = RecordingProvider(live)
        self.name = live.name
        self.calls = self.recorder.calls

    def complete(self, system, messages, tools, model, max_tokens, tool_choice=None) -> LLMResponse:
        if self.replay.remaining > 0:
            rec = self.replay.calls[self.replay.position]
            self.recorder.calls.append(rec)
            return self.replay.complete(system, messages, tools, model, max_tokens, tool_choice)
        return self.recorder.complete(system, messages, tools, model, max_tokens, tool_choice)

    def save(self, path: Path, **meta) -> None:
        self.recorder.save(path, **meta)


def settings_for_replay(fixture: dict, base=None):
    """Settings whose model names match the recording, so replay needs no .env."""
    from dataclasses import replace

    from app.config import get_settings

    base = base or get_settings()
    models = fixture.get("models", {})
    return replace(base, model_classifier=models.get("classifier") or base.model_classifier,
                   model_reasoner=models.get("reasoner") or base.model_reasoner)


def assert_not_under_pytest() -> None:
    if "PYTEST_CURRENT_TEST" in os.environ:
        raise RuntimeError("live LLM mode is disabled under pytest; tests must use replay fixtures")
