"""Confidence calibration.

A model's self-reported confidence is a number it generated, not a probability. It is
useful as a *relative* ordering and close to meaningless as an absolute, so it is treated
as a prior and adjusted by signals the model could not fake — properties of the finding's
relationship to the repository rather than of its prose.

Every adjustment below is small and bounded. The point is to reorder the middle of the
distribution, not to overrule the model: a mechanism that could turn 0.3 into 0.9 would
just be a second, worse model. The threshold that decides what actually gets posted is
tuned on the benchmark in Phase 4, not guessed here.

Each adjustment is recorded by name so that a suppressed finding can be explained, which
is what makes the threshold tunable rather than mystical.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from patchpilot.pipeline.schema import Category, Finding

#: Bounds on the total adjustment, so calibration can never fabricate certainty.
MAX_BOOST = 0.20
MAX_PENALTY = 0.35


@dataclass
class Adjustment:
    name: str
    delta: float
    detail: str = ""


@dataclass
class CalibrationResult:
    finding: Finding
    prior: float
    adjustments: list[Adjustment] = field(default_factory=list)

    @property
    def total_delta(self) -> float:
        return sum(a.delta for a in self.adjustments)

    def explain(self) -> str:
        if not self.adjustments:
            return f"{self.prior:.2f} (unadjusted)"
        parts = ", ".join(f"{a.name} {a.delta:+.2f}" for a in self.adjustments)
        return f"{self.prior:.2f} -> {self.finding.score:.2f} ({parts})"


@dataclass
class CalibrationContext:
    """Repository facts the calibrator can check a finding against."""

    #: Fan-in of the symbol the finding sits in, if resolvable.
    fan_in: dict[str, int] = field(default_factory=dict)
    #: Symbol names that resolve ambiguously — citations about them are less trustworthy.
    ambiguous_symbols: set[str] = field(default_factory=set)
    #: `file:line` locations the symbol index actually knows about.
    known_locations: set[str] = field(default_factory=set)
    #: Files this diff touches, for judging whether a citation is inside the change.
    changed_files: set[str] = field(default_factory=set)


def calibrate(finding: Finding, context: CalibrationContext) -> CalibrationResult:
    result = CalibrationResult(finding=finding, prior=finding.confidence)
    adjustments: list[Adjustment] = []

    # --- citations ------------------------------------------------------------
    if finding.category is Category.API_CONTRACT:
        if not finding.citations:
            # This pass exists to name call sites. One that names none did not use the
            # context it was given, and its claim is unverifiable by construction.
            adjustments.append(
                Adjustment("api_contract_without_citations", -0.30, "no call site named")
            )
        else:
            verified = [c for c in finding.citations if _normalise(c) in context.known_locations]
            if verified:
                adjustments.append(
                    Adjustment(
                        "citations_verified",
                        min(0.10, 0.04 * len(verified)),
                        f"{len(verified)}/{len(finding.citations)} resolve in the index",
                    )
                )
            unverified = len(finding.citations) - len(verified)
            if unverified:
                # A cited location the index has never seen was invented. That is the
                # single most damaging failure mode for this pass, because a fabricated
                # `file:line` looks exactly like a real one.
                adjustments.append(
                    Adjustment(
                        "citations_unresolvable",
                        -min(0.25, 0.12 * unverified),
                        f"{unverified} citation(s) not found in the index",
                    )
                )

    # --- symbol ambiguity -----------------------------------------------------
    if any(symbol in finding.claim for symbol in context.ambiguous_symbols):
        adjustments.append(
            Adjustment("ambiguous_symbol", -0.10, "name-based resolution may have mismatched")
        )

    # --- blast radius ---------------------------------------------------------
    fan_in = context.fan_in.get(finding.file, 0)
    if fan_in >= 10:
        adjustments.append(Adjustment("high_fan_in", 0.05, f"{fan_in} references"))

    # --- shape of the claim ---------------------------------------------------
    if _is_hedged(finding):
        # "consider", "might want to", "it may be worth" is how a model says it has
        # nothing. Reviewers learn to skip these faster than they learn anything else.
        adjustments.append(Adjustment("hedged_claim", -0.15, "speculative phrasing"))

    if finding.suggested_patch is not None:
        # A mechanical fix that survived syntax validation means the model knew concretely
        # what was wrong, not just that something felt off.
        adjustments.append(Adjustment("has_validated_patch", 0.05, "concrete fix offered"))

    if len(finding.rationale) < 40:
        adjustments.append(Adjustment("thin_rationale", -0.10, "no reasoning given"))

    # --- apply, bounded -------------------------------------------------------
    delta = sum(a.delta for a in adjustments)
    delta = max(-MAX_PENALTY, min(MAX_BOOST, delta))
    finding.adjusted_confidence = max(0.0, min(1.0, finding.confidence + delta))
    result.adjustments = adjustments
    return result


_HEDGES = (
    "consider ",
    "you may want",
    "you might want",
    "it may be worth",
    "it might be worth",
    "could potentially",
    "possibly ",
    "perhaps ",
    "it is recommended",
    "best practice",
)


def _is_hedged(finding: Finding) -> bool:
    text = f"{finding.claim} {finding.rationale}".lower()
    return any(hedge in text for hedge in _HEDGES)


def _normalise(citation: str) -> str:
    """`svc/checkout.py:5` and `./svc/checkout.py:5 ` compare equal."""
    return citation.strip().lstrip("./").replace("\\", "/")


def calibrate_all(
    findings: list[Finding], context: CalibrationContext
) -> list[CalibrationResult]:
    return [calibrate(f, context) for f in findings]
