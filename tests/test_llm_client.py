"""Unit tests for the provider-agnostic client, router and token estimator."""

from __future__ import annotations

import json

import httpx
import pytest

from patchpilot.llm.client import (
    LLMClient,
    LLMError,
    LLMPermanentError,
    LLMRouter,
    ScriptedLLM,
    Usage,
    _parse_duration,
    _parse_json_object,
)
from patchpilot.llm.prices import cost_usd, price_for
from patchpilot.llm.tokens import estimate_tokens, truncate_to_tokens


class TestModelParsing:
    def test_requires_provider_prefix(self) -> None:
        with pytest.raises(ValueError, match="provider:name"):
            LLMClient(model="gpt-oss-120b")

    def test_rejects_unknown_provider(self) -> None:
        with pytest.raises(ValueError, match="unknown provider"):
            LLMClient(model="acme:whatever")

    def test_splits_model_names_containing_slashes(self) -> None:
        client = LLMClient(model="groq:openai/gpt-oss-120b")
        assert client.provider == "groq"
        assert client.model_name == "openai/gpt-oss-120b"

    def test_gpt_oss_gets_low_reasoning_effort(self) -> None:
        # Without this the model spends its whole output budget on reasoning and
        # returns an EMPTY generation with a 200 status and no error.
        assert LLMClient(model="groq:openai/gpt-oss-120b")._provider_defaults() == {
            "reasoning_effort": "low"
        }
        assert LLMClient(model="mistral:mistral-small-latest")._provider_defaults() == {}

    def test_missing_key_is_permanent_not_transient(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GROQ_API_KEY", raising=False)
        with pytest.raises(LLMPermanentError, match="GROQ_API_KEY"):
            _ = LLMClient(model="groq:openai/gpt-oss-120b").api_key


class TestJSONParsing:
    def test_plain_object(self) -> None:
        assert _parse_json_object('{"findings": []}', "m") == {"findings": []}

    def test_strips_code_fence(self) -> None:
        # response_format=json_object is honoured unevenly; a pass whose findings are
        # dropped over three backticks is a silent recall loss.
        assert _parse_json_object('```json\n{"a": 1}\n```', "m") == {"a": 1}
        assert _parse_json_object('```\n{"a": 1}\n```', "m") == {"a": 1}

    def test_recovers_object_from_surrounding_prose(self) -> None:
        assert _parse_json_object('Sure! {"a": 1} hope that helps', "m") == {"a": 1}

    def test_rejects_non_object_json(self) -> None:
        with pytest.raises(LLMError, match="expected an object"):
            _parse_json_object("[1, 2, 3]", "m")

    def test_rejects_unparseable(self) -> None:
        with pytest.raises(LLMError, match="non-JSON"):
            _parse_json_object("I cannot help with that.", "m")


class TestRetryAfterParsing:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("12", 12.0), ("12.5s", 12.5), ("1m30s", 90.0), ("2m", None), ("soon", None)],
    )
    def test_duration_forms(self, raw: str, expected: float | None) -> None:
        assert _parse_duration(raw) == expected

    def test_header_precedence_and_clamping(self) -> None:
        response = httpx.Response(429, headers={"retry-after": "7"})
        assert LLMClient._retry_after(response) == 7.0

        # An absurd reset hint must not park a CI job for an hour.
        response = httpx.Response(429, headers={"retry-after": "9999"})
        assert LLMClient._retry_after(response) == 120.0

    def test_falls_back_when_no_header(self) -> None:
        assert LLMClient._retry_after(httpx.Response(429)) == 5.0


class TestUsageAndCost:
    def test_priced_model_accumulates_cost(self) -> None:
        usage = Usage()
        usage.add("groq:openai/gpt-oss-120b", 1_000_000, 1_000_000)
        assert usage.cost_usd == pytest.approx(0.15 + 0.75)
        assert usage.unpriced_calls == 0

    def test_unknown_model_is_flagged_not_silently_free(self) -> None:
        # The failure this guards against: an unpriced model makes cost read $0, so the
        # per-run cap never fires and "cost per PR" is a fiction.
        usage = Usage()
        usage.add("openrouter:some/new-model", 1000, 1000)
        assert usage.cost_usd == 0.0
        assert usage.unpriced_calls == 1
        assert price_for("openrouter:some/new-model") is None
        assert cost_usd("openrouter:some/new-model", 1000, 1000) is None

    def test_snapshot_is_plain_data(self) -> None:
        usage = Usage()
        usage.add("mistral:mistral-small-latest", 100, 50)
        snap = usage.snapshot()
        assert snap["calls"] == 1 and snap["prompt_tokens"] == 100
        json.dumps(snap)  # must be artifact-serialisable


class _StubClient:
    """Stands in for LLMClient inside the router."""

    def __init__(self, model: str, outcome: object) -> None:
        self.model = model
        self.outcome = outcome
        self.calls = 0

    def complete_json(self, system: str, user: str, max_tokens: int = 4096, temperature: float = 0.0):
        del system, user, max_tokens, temperature
        self.calls += 1
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class TestRouterFailover:
    def _router(self, *outcomes: object) -> tuple[LLMRouter, list[_StubClient]]:
        router = LLMRouter(["groq:openai/gpt-oss-120b"])
        stubs = [_StubClient(f"m{i}", o) for i, o in enumerate(outcomes)]
        router.clients = stubs  # type: ignore[assignment]
        return router, stubs

    def test_first_success_short_circuits(self) -> None:
        router, stubs = self._router({"ok": True}, {"ok": False})
        assert router.complete_json("s", "u") == {"ok": True}
        assert stubs[1].calls == 0

    def test_transient_failure_falls_through(self) -> None:
        router, stubs = self._router(LLMError("429 storm"), {"ok": True})
        assert router.complete_json("s", "u") == {"ok": True}
        assert stubs[0].calls == 1 and stubs[1].calls == 1

    def test_permanent_failure_still_tries_next_model(self) -> None:
        # A missing key or an over-long payload is permanent for THIS model but the next
        # one has a different key and a different context window.
        router, stubs = self._router(LLMPermanentError("no key"), {"ok": True})
        assert router.complete_json("s", "u") == {"ok": True}
        assert stubs[1].calls == 1

    def test_all_failing_reports_every_reason(self) -> None:
        router, _ = self._router(LLMError("boom-a"), LLMError("boom-b"))
        with pytest.raises(LLMError) as exc:
            router.complete_json("s", "u")
        assert "boom-a" in str(exc.value) and "boom-b" in str(exc.value)

    def test_chain_shares_one_usage_accumulator(self) -> None:
        router = LLMRouter(["groq:openai/gpt-oss-120b", "mistral:mistral-small-latest"])
        assert all(c.usage is router.usage for c in router.clients)

    def test_empty_chain_rejected(self) -> None:
        with pytest.raises(ValueError, match="at least one model"):
            LLMRouter([])


class TestScriptedLLM:
    def test_matches_substring_and_callable_predicates(self) -> None:
        llm = ScriptedLLM(
            [
                ("security", {"findings": ["sec"]}),
                (lambda u: u.startswith("CORRECT"), {"findings": ["corr"]}),
            ]
        )
        assert llm.complete_json("s", "run the security pass")["findings"] == ["sec"]
        assert llm.complete_json("s", "CORRECTNESS pass")["findings"] == ["corr"]
        assert len(llm.calls) == 2

    def test_unmatched_prompt_is_a_loud_test_failure(self) -> None:
        with pytest.raises(LLMError, match="no response matching"):
            ScriptedLLM([]).complete_json("s", "anything")

    def test_can_script_an_exception(self) -> None:
        llm = ScriptedLLM([("boom", LLMError("scripted failure"))])
        with pytest.raises(LLMError, match="scripted failure"):
            llm.complete_json("s", "boom")


class TestTokenEstimator:
    def test_empty_and_monotonic(self) -> None:
        assert estimate_tokens("") == 0
        short = estimate_tokens("def f(): pass")
        long = estimate_tokens("def f(): pass\n" * 10)
        assert 0 < short < long

    def test_biases_high_on_code(self) -> None:
        # Under-counting silently overflows a context window; over-counting only wastes
        # a little budget. Real code sits near ~3-4 chars/token, so the estimate must not
        # fall below chars/5.
        code = "def resolve_symbol_references(index: SymbolIndex, name: str) -> list[Reference]:\n"
        assert estimate_tokens(code) >= len(code) / 5

    def test_truncate_keeps_whole_lines(self) -> None:
        text = "".join(f"line_number_{i} = compute(i)\n" for i in range(50))
        out = truncate_to_tokens(text, 60)
        assert out.endswith("… [truncated] …\n")
        body = out[: -len("\n… [truncated] …\n")]
        # every retained line must be complete — downstream prompts cite line numbers
        assert all(line.startswith("line_number_") for line in body.splitlines() if line)
        assert estimate_tokens(out) <= 60

    def test_truncate_is_a_noop_when_it_fits(self) -> None:
        assert truncate_to_tokens("small", 1000) == "small"

    def test_zero_budget_yields_nothing(self) -> None:
        assert truncate_to_tokens("anything at all", 0) == ""
