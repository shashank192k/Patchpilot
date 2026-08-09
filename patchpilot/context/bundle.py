"""The context bundle — what the builder produces and the passes consume.

Kept in its own module because it is the seam of the whole ablation. The context-aware and
diff-only arms of the benchmark differ by whether a bundle is passed at all; nothing else
about the prompt or the code path changes. If the bundle type knew about the builder, or
the passes constructed one themselves, that clean comparison would not exist.

Sections are ordered by priority and truncated from the bottom, because a context window
is a budget and the cheapest thing to be wrong about is the least important section.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum

from patchpilot.llm.tokens import estimate_tokens, truncate_to_tokens


class Priority(IntEnum):
    """Assembly order. Higher survives truncation.

    The ranking is a claim about what makes a review comment correct, and the benchmark
    tests it: the enclosing symbol is what makes a hunk readable at all, callers are what
    make an API-contract finding possible, conventions only affect phrasing, and similar
    code is a nice-to-have that is dropped first.
    """

    ENCLOSING_SYMBOL = 100
    CALLERS = 80
    CALLEES = 60
    RELATED_TESTS = 50
    CONVENTIONS = 40
    SIMILAR_CODE = 20


@dataclass
class ContextSection:
    label: str
    content: str
    priority: Priority
    #: Where this came from, for the debug artifact. Never shown to the model.
    provenance: str = ""

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.content)


@dataclass
class ContextBundle:
    """Assembled context for one group of hunks."""

    sections: list[ContextSection] = field(default_factory=list)
    #: Sections dropped by the budgeter, with the reason. Surfaced in the run artifact so
    #: a thin review can be explained rather than guessed at.
    dropped: list[tuple[str, str]] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return sum(s.tokens for s in self.sections)

    def add(self, section: ContextSection) -> None:
        self.sections.append(section)

    def labels(self) -> list[str]:
        return [s.label for s in self.sections]

    def to_debug_dict(self) -> dict[str, object]:
        return {
            "total_tokens": self.total_tokens,
            "sections": [
                {
                    "label": s.label,
                    "priority": int(s.priority),
                    "tokens": s.tokens,
                    "provenance": s.provenance,
                }
                for s in self.sections
            ],
            "dropped": [{"label": label, "reason": reason} for label, reason in self.dropped],
        }


def assemble(sections: list[ContextSection], budget_tokens: int) -> ContextBundle:
    """Fit sections into a token budget, highest priority first.

    A section that does not fit whole is truncated rather than dropped when it is the one
    that pushed past the limit, and dropped outright once the budget is exhausted — half an
    enclosing function is still useful, whereas an arbitrary tail of the sixth-ranked
    section is not.
    """
    bundle = ContextBundle()
    if budget_tokens <= 0:
        bundle.dropped = [(s.label, "no context budget") for s in sections]
        return bundle

    remaining = budget_tokens
    for section in sorted(sections, key=lambda s: (-int(s.priority), s.label)):
        cost = section.tokens
        if cost <= remaining:
            bundle.add(section)
            remaining -= cost
            continue

        # Truncation is only worth it if a useful amount survives; below that the section
        # is noise that costs tokens the next one could have used.
        if remaining >= 200:
            trimmed = truncate_to_tokens(section.content, remaining)
            if trimmed.strip():
                bundle.add(
                    ContextSection(
                        label=section.label,
                        content=trimmed,
                        priority=section.priority,
                        provenance=f"{section.provenance} (truncated to {remaining} tokens)",
                    )
                )
                remaining = 0
                continue
        bundle.dropped.append((section.label, f"budget exhausted ({cost} tokens needed)"))
    return bundle
