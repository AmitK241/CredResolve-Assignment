"""Groq implementation of LLMProvider. The only module that imports the groq SDK."""

import json
import os
import re
import time
from collections.abc import Callable
from typing import Any

import groq

from app.config import ConfigError
from app.llm.provider import LLMError, LLMResponse, ToolCall, ToolSpec, call_with_retries


def to_groq_tool(spec: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {"name": spec.name, "description": spec.description, "parameters": spec.parameters},
    }


def to_groq_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in messages:
        role = m["role"]
        if role == "assistant" and m.get("tool_calls"):
            out.append({
                "role": "assistant",
                "content": m.get("content") or None,
                "tool_calls": [
                    {"id": tc["id"], "type": "function",
                     "function": {"name": tc["name"], "arguments": tc["arguments_raw"]}}
                    for tc in m["tool_calls"]
                ],
            })
        elif role == "tool":
            out.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
        else:
            out.append({"role": role, "content": m.get("content") or ""})
    return out


def parse_tool_call(tc: Any) -> ToolCall:
    """Parse one SDK tool call. Malformed JSON is recorded on the ToolCall, never raised."""
    raw = tc.function.arguments or ""
    try:
        parsed = json.loads(raw) if raw.strip() else {}
        if not isinstance(parsed, dict):
            return ToolCall(tc.id, tc.function.name, None, raw, "arguments must be a JSON object")
        return ToolCall(tc.id, tc.function.name, parsed, raw)
    except json.JSONDecodeError as exc:
        return ToolCall(tc.id, tc.function.name, None, raw, f"malformed JSON arguments: {exc.msg} at pos {exc.pos}")


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, (groq.RateLimitError, groq.APITimeoutError, groq.APIConnectionError,
                        groq.InternalServerError)):
        return True
    return isinstance(exc, groq.APIStatusError) and exc.status_code >= 500


_TRY_AGAIN = re.compile(r"try again in (?:(\d+)m)?([\d.]+)s", re.I)


def retry_after_seconds(exc: BaseException) -> float | None:
    """Groq's wait hint for 429s: the retry-after header, else 'Please try again in 11.52s' in the message."""
    response = getattr(exc, "response", None)
    header = response.headers.get("retry-after") if response is not None else None
    if header:
        try:
            return float(header)
        except ValueError:
            pass
    m = _TRY_AGAIN.search(f"{exc} {getattr(exc, 'body', '')}")
    if m:
        return float(m.group(1) or 0) * 60 + float(m.group(2))
    return None


def _tool_use_failed(exc: groq.BadRequestError) -> str | None:
    """Groq returns 400 'tool_use_failed' when the model emits an unparseable tool call."""
    body = exc.body if isinstance(exc.body, dict) else {}
    err = body.get("error", body) if isinstance(body, dict) else {}
    if isinstance(err, dict) and err.get("code") == "tool_use_failed":
        return f"tool_use_failed: {err.get('message', '')} | failed_generation: {err.get('failed_generation', '')}"[:2000]
    return None


class GroqProvider:
    name = "groq"

    def __init__(
        self,
        api_key: str | None = None,
        client: Any = None,
        max_attempts: int = 4,
        base_delay: float = 0.5,
        timeout_s: float = 60.0,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if client is None:
            key = api_key or os.environ.get("GROQ_API_KEY")
            if not key:
                raise ConfigError("GROQ_API_KEY is not set (put it in .env)")
            # SDK retries disabled: retry policy lives in one place (call_with_retries).
            client = groq.Groq(api_key=key, timeout=timeout_s, max_retries=0)
        self._client = client
        self._max_attempts = max_attempts
        self._base_delay = base_delay
        self._sleep = sleep
        self.retry_log: list[dict[str, Any]] = []

    def complete(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None,
        model: str,
        max_tokens: int,
        tool_choice: str | None = None,
    ) -> LLMResponse:
        if not model:
            raise ConfigError("model is required; set MODEL_CLASSIFIER / MODEL_REASONER in .env")
        payload: dict[str, Any] = {
            "model": model,
            "messages": to_groq_messages(system, messages),
            "max_tokens": max_tokens,
            "temperature": 0,
        }
        if tools:
            payload["tools"] = [to_groq_tool(t) for t in tools]
            payload["tool_choice"] = (
                {"type": "function", "function": {"name": tool_choice}} if tool_choice else "auto"
            )

        def on_retry(attempt: int, exc: BaseException, delay: float) -> None:
            self.retry_log.append({"attempt": attempt, "error": type(exc).__name__, "delay_s": round(delay, 3)})

        start = time.monotonic()
        try:
            resp, attempts = call_with_retries(
                lambda: self._client.chat.completions.create(**payload),
                is_transient=is_transient,
                max_attempts=self._max_attempts,
                base_delay=self._base_delay,
                sleep=self._sleep,
                on_retry=on_retry,
                retry_after=retry_after_seconds,
            )
        except groq.BadRequestError as exc:
            failed = _tool_use_failed(exc)
            if failed is None:
                raise LLMError(f"Groq rejected the request: {exc}") from exc
            return LLMResponse(
                text=None, tool_calls=[], input_tokens=0, output_tokens=0, provider=self.name, model=model,
                latency_ms=int((time.monotonic() - start) * 1000), finish_reason="tool_use_failed",
                recoverable_error=failed,
            )
        except groq.APIStatusError as exc:  # auth, not found, etc.: not retryable
            raise LLMError(f"Groq error {exc.status_code}: {exc}") from exc

        latency_ms = int((time.monotonic() - start) * 1000)
        choice = resp.choices[0]
        msg = choice.message
        usage = getattr(resp, "usage", None)
        return LLMResponse(
            text=msg.content,
            tool_calls=[parse_tool_call(tc) for tc in (msg.tool_calls or [])],
            input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            output_tokens=getattr(usage, "completion_tokens", 0) or 0,
            provider=self.name,
            model=getattr(resp, "model", model) or model,
            latency_ms=latency_ms,
            finish_reason=getattr(choice, "finish_reason", None),
            attempts=attempts,
        )

    def list_models(self) -> list[str]:
        return sorted(m.id for m in self._client.models.list().data)
