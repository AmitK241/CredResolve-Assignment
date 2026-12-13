"""A provider that returns pre-written responses in order: for demos and offline evals (no network).

It implements the same LLMProvider interface as GroqProvider, so the agent loop, tools, state machine and
audit run exactly as they do live; only the model's decisions are fixed in advance.
"""

from app.llm.provider import LLMError, LLMResponse


class ScriptedProvider:
    name = "scripted"

    def __init__(self, responses: list[LLMResponse]):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def complete(self, system, messages, tools, model, max_tokens, tool_choice=None) -> LLMResponse:
        self.calls.append({"tools": [t.name for t in tools or []], "model": model, "messages": messages})
        if not self.responses:
            raise LLMError("scripted provider has no more responses")
        return self.responses.pop(0)
