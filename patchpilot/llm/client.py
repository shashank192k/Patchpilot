"""Provider-agnostic chat client with failover, built directly on httpx.

Deliberately not a routing library. On free tiers the rate-limit *headers* are the single
most useful thing the API returns, and every abstraction layer hides them. The rule for a
429 is to honour the server's own `retry-after` rather than backing off exponentially:
exponential backoff against a per-minute quota either sleeps far longer than necessary or
walks straight back into the wall.

PatchPilot runs its review passes concurrently, so pacing and usage accounting are
lock-guarded at the client level rather than assumed single-threaded.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from patchpilot.llm.prices import cost_usd
from patchpilot.logging import get_logger

log = get_logger(__name__)

#: provider prefix -> (base url, env var holding the key)
PROVIDERS: dict[str, tuple[str, str]] = {
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "mistral": ("https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
}


class LLMError(RuntimeError):
    """Any failure to obtain a usable generation."""


class LLMPermanentError(LLMError):
    """Failing over to another model will not help (bad request, bad key, payload too big)."""


class LLMBudgetError(LLMError):
    """The run's cost cap has been reached."""


@dataclass
class Usage:
    """Token and cost accounting. Thread-safe: passes run concurrently."""

    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    #: Sum of priced calls only. `unpriced_calls` keeps the gap visible instead of
    #: letting an unknown model quietly read as free.
    cost_usd: float = 0.0
    unpriced_calls: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, model: str, prompt: int, completion: int) -> None:
        cost = cost_usd(model, prompt, completion)
        with self._lock:
            self.calls += 1
            self.prompt_tokens += prompt
            self.completion_tokens += completion
            if cost is None:
                self.unpriced_calls += 1
            else:
                self.cost_usd += cost

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "calls": self.calls,
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "cost_usd": round(self.cost_usd, 6),
                "unpriced_calls": self.unpriced_calls,
            }


class SupportsJSON(Protocol):
    """What a review pass needs from a model. Lets tests inject `ScriptedLLM`."""

    def complete_json(
        self, system: str, user: str, max_tokens: int = ..., temperature: float = ...
    ) -> dict[str, Any]: ...


@dataclass
class LLMClient:
    """One provider/model. `model` is prefixed, e.g. `groq:openai/gpt-oss-120b`."""

    model: str
    timeout: float = 120.0
    max_retries: int = 4
    min_interval_s: float = 0.0
    usage: Usage = field(default_factory=Usage)
    _last_call: float = field(default=0.0, repr=False)
    _pace_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        if ":" not in self.model:
            raise ValueError(f"model must be 'provider:name', got {self.model!r}")
        self.provider, self.model_name = self.model.split(":", 1)
        if self.provider not in PROVIDERS:
            raise ValueError(f"unknown provider {self.provider!r}; known: {sorted(PROVIDERS)}")
        self.base_url, self.key_env = PROVIDERS[self.provider]

    @property
    def api_key(self) -> str:
        key = os.environ.get(self.key_env)
        if not key:
            raise LLMPermanentError(f"{self.key_env} is not set — needed for model {self.model!r}")
        return key

    def _provider_defaults(self) -> dict[str, Any]:
        extra: dict[str, Any] = {}
        # gpt-oss spends its entire output budget on reasoning before emitting content
        # unless effort is capped, then returns an empty generation with no error at all.
        if "gpt-oss" in self.model_name:
            extra["reasoning_effort"] = "low"
        return extra

    def complete_json(
        self, system: str, user: str, max_tokens: int = 4096, temperature: float = 0.0
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model_name,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            **self._provider_defaults(),
        }
        return _parse_json_object(self._post(payload), self.model)

    def _post(self, payload: dict[str, Any]) -> str:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        url = f"{self.base_url}/chat/completions"

        for attempt in range(self.max_retries):
            self._pace()
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    response = client.post(url, headers=headers, json=payload)
            except httpx.RequestError as exc:  # transport-level: worth retrying
                log.warning("llm.transport_error", model=self.model, attempt=attempt, error=str(exc))
                time.sleep(min(2**attempt, 30))
                continue

            if response.status_code == 200:
                body = response.json()
                usage = body.get("usage") or {}
                self.usage.add(
                    self.model,
                    int(usage.get("prompt_tokens", 0)),
                    int(usage.get("completion_tokens", 0)),
                )
                choice = (body.get("choices") or [{}])[0]
                content = (choice.get("message") or {}).get("content") or ""
                if not content.strip():
                    raise LLMError(
                        f"{self.model} returned an empty generation "
                        f"(finish_reason={choice.get('finish_reason')!r}) — usually the output "
                        "budget was spent on reasoning tokens; raise max_tokens or lower effort"
                    )
                return str(content)

            if response.status_code == 429:
                wait = self._retry_after(response)
                log.warning("llm.rate_limited", model=self.model, attempt=attempt, sleep_s=round(wait, 1))
                time.sleep(wait)
                continue

            # 413 (payload too large) is not retryable — the same body will fail identically.
            if response.status_code in (400, 401, 403, 404, 413):
                raise LLMPermanentError(f"{self.model} HTTP {response.status_code}: {response.text[:300]}")

            log.warning("llm.http_error", model=self.model, status=response.status_code, attempt=attempt)
            time.sleep(min(2**attempt, 30))

        raise LLMError(f"{self.model}: giving up after {self.max_retries} attempts")

    @staticmethod
    def _retry_after(response: httpx.Response) -> float:
        """Trust the server's own reset hint over a guessed backoff."""
        for header in (
            "retry-after",
            "x-ratelimit-reset-tokens",
            "x-ratelimit-reset-requests",
        ):
            raw = response.headers.get(header)
            if not raw:
                continue
            parsed = _parse_duration(raw)
            if parsed is not None:
                return max(0.5, min(parsed, 120.0))
        return 5.0

    def _pace(self) -> None:
        if self.min_interval_s <= 0:
            return
        with self._pace_lock:
            elapsed = time.monotonic() - self._last_call
            if elapsed < self.min_interval_s:
                time.sleep(self.min_interval_s - elapsed)
            self._last_call = time.monotonic()


_DURATION = re.compile(r"(?:(\d+(?:\.\d+)?)m)?(\d+(?:\.\d+)?)s?$")


def _parse_duration(raw: str) -> float | None:
    """Providers spell the reset hint differently: `12`, `12.5s`, `1m30s`."""
    raw = raw.strip()
    match = _DURATION.fullmatch(raw)
    if match:
        minutes = float(match.group(1)) if match.group(1) else 0.0
        return minutes * 60 + float(match.group(2))
    try:
        return float(raw)
    except ValueError:
        return None


def _parse_json_object(text: str, model: str) -> dict[str, Any]:
    """Parse a JSON object, tolerating the fenced-code wrapper models keep adding.

    `response_format=json_object` is honoured unevenly across providers, and a pass whose
    findings are dropped because of three backticks is a silent recall loss.
    """
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = re.sub(r"^```(?:json)?\s*", "", candidate)
        candidate = re.sub(r"\s*```$", "", candidate)
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start == -1 or end <= start:
            raise LLMError(f"{model} returned non-JSON ({len(text)} chars): {text[:200]!r}") from None
        try:
            parsed = json.loads(candidate[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LLMError(f"{model} returned non-JSON ({len(text)} chars): {text[:200]!r}") from exc
    if not isinstance(parsed, dict):
        raise LLMError(f"{model} returned a JSON {type(parsed).__name__}, expected an object")
    return parsed


class LLMRouter:
    """Tries each model in the chain, moving on when one is exhausted or erroring.

    Failover exists because this runs on free tiers inside a CI job with no human present.
    A per-minute quota that trips halfway through a five-pass review would otherwise lose
    the whole run; the passes that already succeeded keep their findings and the rest
    continue on the next provider.
    """

    def __init__(
        self,
        models: list[str],
        *,
        timeout: float = 120.0,
        min_interval_s: float = 0.0,
        max_cost_usd: float | None = None,
    ) -> None:
        if not models:
            raise ValueError("LLMRouter needs at least one model")
        self.usage = Usage()
        self.max_cost_usd = max_cost_usd
        self.clients = [
            LLMClient(model=m, timeout=timeout, min_interval_s=min_interval_s, usage=self.usage)
            for m in models
        ]

    @property
    def models(self) -> list[str]:
        return [c.model for c in self.clients]

    def complete_json(
        self, system: str, user: str, max_tokens: int = 4096, temperature: float = 0.0
    ) -> dict[str, Any]:
        if self.max_cost_usd is not None and self.usage.cost_usd >= self.max_cost_usd:
            raise LLMBudgetError(
                f"cost cap reached: ${self.usage.cost_usd:.4f} >= ${self.max_cost_usd:.4f}"
            )

        errors: list[str] = []
        for client in self.clients:
            try:
                return client.complete_json(system, user, max_tokens=max_tokens, temperature=temperature)
            except LLMPermanentError as exc:
                # A missing key or an over-long payload for THIS model may still work on the
                # next one (different key, different context window), so keep failing over.
                errors.append(str(exc))
                log.warning("llm.failover", model=client.model, reason="permanent", error=str(exc)[:160])
            except LLMError as exc:
                errors.append(str(exc))
                log.warning("llm.failover", model=client.model, reason="transient", error=str(exc)[:160])
        raise LLMError("all models failed: " + " | ".join(errors))


class ScriptedLLM:
    """Offline stand-in: maps a predicate over the user prompt to a canned response.

    Lets the entire pipeline — prompting, parsing, validation, dedup, budgeting, posting —
    be tested with zero quota and zero network, which is what makes the CI gate runnable
    without a secret. A gate that requires a secret is a gate that gets bypassed.
    """

    def __init__(self, responses: list[tuple[Any, Any]]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str]] = []
        self.usage = Usage()

    def complete_json(
        self, system: str, user: str, max_tokens: int = 4096, temperature: float = 0.0
    ) -> dict[str, Any]:
        del max_tokens, temperature
        self.calls.append((system, user))
        for predicate, response in self.responses:
            matched = predicate(user) if callable(predicate) else (predicate in user)
            if matched:
                self.usage.add("scripted:test", 0, 0)
                result = response(user) if callable(response) else response
                if isinstance(result, BaseException):
                    raise result
                return dict(result)
        raise LLMError(f"ScriptedLLM has no response matching: {user[:160]!r}")
