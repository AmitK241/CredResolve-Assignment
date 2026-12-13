"""Provider-neutral LLM interface.

Message format used everywhere outside the provider implementations ("neutral" format):

    {"role": "user", "content": str}
    {"role": "assistant", "content": str | None, "tool_calls": [{"id", "name", "arguments_raw"}]}
    {"role": "tool", "tool_call_id": str, "name": str, "content": str}

Tool schemas are neutral too: ToolSpec(name, description, parameters=<JSON schema>).
Each provider converts both to its own wire format.
"""

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

from app.config import ConfigError, Settings, get_settings


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] | None
    arguments_raw: str
    parse_error: str | None = None  # set when arguments_raw is not a JSON object


@dataclass
class LLMResponse:
    text: str | None
    tool_calls: list[ToolCall]
    input_tokens: int
    output_tokens: int
    provider: str
    model: str
    latency_ms: int
    finish_reason: str | None = None
    # Provider-reported generation error the model can recover from (e.g. Groq "tool_use_failed").
    recoverable_error: str | None = None
    attempts: int = 1
    raw: dict[str, Any] = field(default_factory=dict)


class LLMProvider(Protocol):
    name: str

    def complete(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec] | None,
        model: str,
        max_tokens: int,
        tool_choice: str | None = None,
    ) -> LLMResponse: ...


class LLMError(RuntimeError):
    """Non-recoverable provider failure (auth, bad request, retries exhausted)."""


class LLMRetriesExhausted(LLMError):
    def __init__(self, attempts: int, last_error: BaseException):
        self.attempts = attempts
        self.last_error = last_error
        super().__init__(f"gave up after {attempts} attempts: {type(last_error).__name__}: {last_error}")


T = TypeVar("T")


def call_with_retries(
    fn: Callable[[], T],
    *,
    is_transient: Callable[[BaseException], bool],
    max_attempts: int = 4,
    base_delay: float = 0.5,
    max_delay: float = 8.0,
    sleep: Callable[[float], None] = time.sleep,
    jitter: Callable[[], float] = lambda: random.uniform(0, 0.1),
    on_retry: Callable[[int, BaseException, float], None] | None = None,
    retry_after: Callable[[BaseException], float | None] | None = None,
    max_retry_after: float = 65.0,
) -> tuple[T, int]:
    """Run fn, retrying transient errors with exponential backoff. Returns (result, attempts).

    If the provider says how long to wait (retry_after) and it is <= max_retry_after (per-minute limits), wait
    that long; a longer hint (e.g. a daily quota) fails immediately instead of blocking the caller.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            return fn(), attempt
        except Exception as exc:
            if not is_transient(exc):
                raise
            if attempt == max_attempts:
                raise LLMRetriesExhausted(attempt, exc) from exc
            delay = min(max_delay, base_delay * (2 ** (attempt - 1))) + jitter()
            hinted = retry_after(exc) if retry_after else None
            if hinted and hinted > max_retry_after:
                # e.g. a daily quota: waiting would block the user for minutes; fail now, clearly.
                raise LLMRetriesExhausted(attempt, exc) from exc
            if hinted:
                delay = max(delay, hinted)
            if on_retry:
                on_retry(attempt, exc, delay)
            sleep(delay)
    raise AssertionError("unreachable")


def get_provider(settings: Settings | None = None, mode: str = "live", fixture=None) -> LLMProvider:
    """mode='live' talks to the configured provider; mode='replay' plays back a recorded fixture."""
    settings = settings or get_settings()
    if mode == "replay":
        from app.llm.replay import ReplayProvider

        if fixture is None:
            raise ConfigError("replay mode needs a fixture file")
        return ReplayProvider(fixture)
    if mode != "live":
        raise ConfigError(f"unknown mode {mode!r} (use replay or live)")
    from app.llm.replay import assert_not_under_pytest

    assert_not_under_pytest()
    if settings.llm_provider == "groq":
        from app.llm.groq_provider import GroqProvider

        return GroqProvider()
    raise ConfigError(f"LLM_PROVIDER={settings.llm_provider!r} is not implemented (only 'groq')")
