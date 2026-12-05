"""LLM adapters with a small tool-calling loop.

Two providers:
  - "anthropic": Claude via the Messages API
  - "openai":    any OpenAI-compatible Chat Completions API (OpenAI, Groq, OpenRouter,
                 a local Ollama server, ...) - set LLM_BASE_URL for non-OpenAI hosts.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Callable, Optional, Protocol

import httpx

log = logging.getLogger(__name__)

ToolExecutor = Callable[[str, dict], str]


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict  # JSON schema


class LLM(Protocol):
    def run(self, system: str, history: list[dict], tools: list[ToolSpec],
            execute: ToolExecutor, max_steps: int = 6) -> str: ...


class LLMError(Exception):
    pass


class AnthropicLLM:
    def __init__(self, api_key: str, model: str, max_tokens: int = 700,
                 base_url: str = "", client: Optional[httpx.Client] = None):
        self.api_key, self.model, self.max_tokens = api_key, model, max_tokens
        self.url = (base_url.rstrip("/") or "https://api.anthropic.com") + "/v1/messages"
        self.client = client or httpx.Client(timeout=60)

    def run(self, system, history, tools, execute, max_steps=6) -> str:
        messages: list[dict] = [dict(m) for m in history]
        tool_defs = [{"name": t.name, "description": t.description, "input_schema": t.parameters}
                     for t in tools]
        for _ in range(max_steps):
            try:
                r = self.client.post(self.url, json={
                    "model": self.model, "max_tokens": self.max_tokens, "system": system,
                    "messages": messages, "tools": tool_defs,
                }, headers={"x-api-key": self.api_key, "anthropic-version": "2023-06-01",
                            "content-type": "application/json"})
                r.raise_for_status()
            except httpx.HTTPError as exc:
                body = getattr(getattr(exc, "response", None), "text", "")
                raise LLMError(f"Anthropic request failed: {exc} {body[:300]}") from exc
            data = r.json()
            content = data.get("content", [])
            messages.append({"role": "assistant", "content": content})
            tool_uses = [b for b in content if b.get("type") == "tool_use"]
            if not tool_uses:
                return "".join(b.get("text", "") for b in content if b.get("type") == "text").strip()
            results = [{"type": "tool_result", "tool_use_id": b["id"],
                        "content": execute(b["name"], b.get("input") or {})} for b in tool_uses]
            messages.append({"role": "user", "content": results})
        raise LLMError("too many tool steps")


class OpenAICompatibleLLM:
    def __init__(self, api_key: str, model: str, max_tokens: int = 700,
                 base_url: str = "", client: Optional[httpx.Client] = None):
        self.api_key, self.model, self.max_tokens = api_key, model, max_tokens
        self.url = (base_url.rstrip("/") or "https://api.openai.com/v1") + "/chat/completions"
        self.client = client or httpx.Client(timeout=60)

    def run(self, system, history, tools, execute, max_steps=6) -> str:
        messages: list[dict] = [{"role": "system", "content": system}] + [dict(m) for m in history]
        tool_defs = [{"type": "function", "function": {
            "name": t.name, "description": t.description, "parameters": t.parameters}} for t in tools]
        for _ in range(max_steps):
            try:
                r = self.client.post(self.url, json={
                    "model": self.model, "max_tokens": self.max_tokens,
                    "messages": messages, "tools": tool_defs,
                }, headers={"Authorization": f"Bearer {self.api_key}"})
                r.raise_for_status()
            except httpx.HTTPError as exc:
                body = getattr(getattr(exc, "response", None), "text", "")
                raise LLMError(f"LLM request failed: {exc} {body[:300]}") from exc
            msg = r.json()["choices"][0]["message"]
            calls = msg.get("tool_calls") or []
            messages.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls")})
            if not calls:
                return (msg.get("content") or "").strip()
            for call in calls:
                try:
                    args = json.loads(call["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                messages.append({"role": "tool", "tool_call_id": call["id"],
                                 "content": execute(call["function"]["name"], args)})
        raise LLMError("too many tool steps")


def make_llm(provider: str, api_key: str, model: str, max_tokens: int, base_url: str = "") -> LLM:
    if provider == "anthropic":
        return AnthropicLLM(api_key, model, max_tokens, base_url)
    if provider == "openai":
        return OpenAICompatibleLLM(api_key, model, max_tokens, base_url)
    raise ValueError(f"Unknown LLM_PROVIDER '{provider}' (use 'anthropic' or 'openai')")


class ScriptedLLM:
    """Test double: replays a list of steps. Each step is either
    {"tool": name, "args": {...}} or {"text": "final reply"}.
    One run() consumes steps until it reaches a text step."""

    def __init__(self, steps: list[dict]):
        self.steps = list(steps)
        self.calls: list[dict] = []
        self.tool_results: list[tuple[str, dict, str]] = []

    def run(self, system, history, tools, execute, max_steps=6) -> str:
        self.calls.append({"system": system, "history": history})
        while self.steps:
            step = self.steps.pop(0)
            if "text" in step:
                return step["text"]
            out = execute(step["tool"], step.get("args", {}))
            self.tool_results.append((step["tool"], step.get("args", {}), out))
        raise LLMError("script ran out of steps")
