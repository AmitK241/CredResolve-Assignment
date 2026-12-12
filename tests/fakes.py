"""Test doubles: a scripted LLM provider and a fake Groq SDK client. No network."""

import copy
import json
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.config import Settings, get_settings
from app.llm.provider import LLMResponse, ToolCall


def make_settings(**overrides) -> Settings:
    base = get_settings()
    values = {"model_classifier": "fake-classifier", "model_reasoner": "fake-reasoner",
              "token_budget_per_request": 200_000, **overrides}
    return replace(base, **values)


def call(name: str, args: dict | str, call_id: str | None = None) -> ToolCall:
    raw = args if isinstance(args, str) else json.dumps(args)
    cid = call_id or f"call_{uuid.uuid4().hex[:8]}"
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return ToolCall(cid, name, None, raw, "arguments must be a JSON object")
        return ToolCall(cid, name, parsed, raw)
    except json.JSONDecodeError as exc:
        return ToolCall(cid, name, None, raw, f"malformed JSON arguments: {exc.msg}")


def resp(text: str | None = None, calls: list[ToolCall] | None = None, tin: int = 100, tout: int = 20,
         model: str = "fake-reasoner") -> LLMResponse:
    return LLMResponse(text=text, tool_calls=list(calls or []), input_tokens=tin, output_tokens=tout,
                       provider="fake", model=model, latency_ms=1)


class FakeProvider:
    """Returns scripted responses in order. Items may be LLMResponse, Exception, or callable(**kw)."""

    name = "fake"

    def __init__(self, script: list[Any]):
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    def complete(self, system, messages, tools, model, max_tokens, tool_choice=None):
        self.calls.append({"system": system, "messages": copy.deepcopy(messages),
                           "tools": [t.name for t in tools or []], "model": model,
                           "max_tokens": max_tokens, "tool_choice": tool_choice})
        if not self.script:
            raise AssertionError(f"FakeProvider script exhausted (call #{len(self.calls)})")
        item = self.script.pop(0)
        if callable(item) and not isinstance(item, LLMResponse):
            item = item(system=system, messages=messages, tools=tools, model=model)
        if isinstance(item, BaseException):
            raise item
        return item


# ---------------------------------------------------------------- fake groq SDK client

def groq_completion(content=None, tool_calls=(), prompt_tokens=50, completion_tokens=10, model="m"):
    tcs = [SimpleNamespace(id=tc[0], type="function", function=SimpleNamespace(name=tc[1], arguments=tc[2]))
           for tc in tool_calls]
    msg = SimpleNamespace(content=content, tool_calls=tcs or None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="tool_calls" if tcs else "stop")],
                           usage=SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens),
                           model=model)


class FakeGroqClient:
    """Mimics groq.Groq().chat.completions.create with scripted results or exceptions."""

    def __init__(self, script: list[Any]):
        self.script = list(script)
        self.requests: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **payload):
        self.requests.append(payload)
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def groq_status_error(cls, status: int, body: dict | None = None):
    import httpx

    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    response = httpx.Response(status, request=request, json=body or {})
    return cls(f"HTTP {status}", response=response, body=body)


REPO_ROOT = Path(__file__).resolve().parent.parent
