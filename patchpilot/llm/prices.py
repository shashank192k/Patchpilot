"""Token prices, in USD per million tokens.

A cost cap that silently reads $0 is not a cap. An earlier project in this portfolio had
exactly that failure: the pricing library had no entry for the model in use, cost
accumulated as zero, and the per-run cap never fired. So an unknown model here is a
*loud* condition — `price_for` returns `None` and the caller is required to decide,
rather than defaulting to free.

Rates below are list prices for the paid tier of each model as of 2026-08. Every one of
them is currently reachable on a free tier, so real spend on this project is ₹0; the
numbers exist so that "cost per PR" is a meaningful figure to quote and so the cap has
something to count.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Price:
    input_per_mtok: float
    output_per_mtok: float


PRICES: dict[str, Price] = {
    "groq:openai/gpt-oss-120b": Price(0.15, 0.75),
    "groq:openai/gpt-oss-20b": Price(0.10, 0.50),
    "groq:llama-3.3-70b-versatile": Price(0.59, 0.79),
    "mistral:mistral-small-latest": Price(0.10, 0.30),
    "mistral:open-mistral-nemo": Price(0.15, 0.15),
    "gemini:gemini-3.5-flash": Price(0.30, 2.50),
    "gemini:gemini-3.5-flash-lite": Price(0.10, 0.40),
}


def price_for(model: str) -> Price | None:
    """`None` means "no price data" — never silently zero."""
    return PRICES.get(model)


def cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float | None:
    price = price_for(model)
    if price is None:
        return None
    return (prompt_tokens * price.input_per_mtok + completion_tokens * price.output_per_mtok) / 1_000_000
