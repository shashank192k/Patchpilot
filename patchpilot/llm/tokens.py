"""Token estimation for the context budgeter.

There is no tokenizer that is correct here. The models in the failover chain are Llama-,
Mistral- and Gemini-family, each with a different vocabulary, so `tiktoken` would be a
proxy for all three rather than ground truth for any — while adding a dependency that
downloads its BPE table at first use and therefore fails inside an offline CI job.

So the estimator is a deliberately simple structural count, and its error against real
`prompt_tokens` is *measured* rather than assumed (`patchpilot calibrate-tokens` writes
the report). What the budgeter needs is a bound that never *under*-counts badly, since
under-counting is what silently overflows a context window; a few percent of slack is
cheap, a truncated prompt is a lost pass.

Calibration result on this project's own prompts is recorded in
`artifacts/token_calibration.json` and summarised in the README.
"""

from __future__ import annotations

import re

#: Runs of word characters, runs of horizontal whitespace, and single punctuation marks.
#: Source code is punctuation-dense and indentation-heavy, so both matter.
_PIECE = re.compile(r"\w+|[ \t]+|\n|[^\s\w]")

#: BPE merges multi-character words into fewer tokens than this piece count implies; a
#: long identifier such as `resolve_symbol_references` is one piece but several tokens.
#: These two constants convert pieces to an estimate and are what calibration tunes.
_LONG_WORD_CHARS = 6
_LONG_WORD_DIVISOR = 4.0


def estimate_tokens(text: str) -> int:
    """Estimated token count. Biased slightly high, by design."""
    if not text:
        return 0
    total = 0.0
    for piece in _PIECE.findall(text):
        first = piece[0]
        if first.isalnum() or first == "_":
            # Short words are usually a single token; long ones split roughly by length.
            total += 1.0 if len(piece) <= _LONG_WORD_CHARS else len(piece) / _LONG_WORD_DIVISOR
        elif first in " \t":
            # Indentation is compressed hard by every modern BPE vocabulary.
            total += max(1.0, len(piece) / 4.0)
        else:
            total += 1.0
    return int(total + 0.5)


def fits(text: str, budget_tokens: int) -> bool:
    return estimate_tokens(text) <= budget_tokens


def truncate_to_tokens(text: str, budget_tokens: int, marker: str = "\n… [truncated] …\n") -> str:
    """Trim to a token budget on a line boundary, keeping the head.

    Line-aligned because the consumer is code: half a statement is worse than no statement,
    and every downstream prompt cites line numbers.
    """
    if budget_tokens <= 0:
        return ""
    if estimate_tokens(text) <= budget_tokens:
        return text

    marker_cost = estimate_tokens(marker)
    allowance = budget_tokens - marker_cost
    if allowance <= 0:
        return ""

    kept: list[str] = []
    used = 0
    for line in text.splitlines(keepends=True):
        cost = estimate_tokens(line)
        if used + cost > allowance:
            break
        kept.append(line)
        used += cost
    if not kept:
        return ""
    return "".join(kept) + marker
