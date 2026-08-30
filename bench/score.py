"""Scoring: what counts as a hit, and what counts as a real difference.

Two statistical choices here, both of which change conclusions.

**Wilson intervals, not bare proportions.** At n≈60 the 95% interval on a proportion is
roughly ±12 points. A headline "recall 0.62" with no interval invites a comparison against
0.58 that the data cannot support. Every proportion in the report carries its interval.

**Paired McNemar for the ablation, not overlapping intervals.** The two arms are scored on
the *same* cases, so the comparison is paired and the pairing is information. Judging by
whether intervals overlap throws it away and is far too conservative — an earlier project
in this portfolio had two models whose intervals overlapped comfortably while McNemar put
the difference at p≈1e-5. The discordant pairs are what matter: cases one arm caught and
the other missed.

**Grounding is scored separately from detection**, because an early measurement showed the
two come apart. On a signature change both arms said "this breaks callers"; only the arm
with repository context could say *which* callers. Binary recall scores those identically
and would report no benefit from context at all.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from bench.corpus import Case
from patchpilot.pipeline.schema import Finding

#: A finding counts as detecting a seeded defect if it lands within this many lines of it.
#: Not zero: a reviewer may legitimately anchor a boundary bug on the condition or on the
#: line that uses its result, and both are the same observation to a human reader.
HIT_TOLERANCE = 3


def wilson_interval(successes: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval. Correct near 0 and 1, where normal approximation is not."""
    if total == 0:
        return (0.0, 0.0)
    proportion = successes / total
    denominator = 1 + z**2 / total
    centre = (proportion + z**2 / (2 * total)) / denominator
    margin = (
        z
        * math.sqrt(proportion * (1 - proportion) / total + z**2 / (4 * total**2))
        / denominator
    )
    return (max(0.0, centre - margin), min(1.0, centre + margin))


def mcnemar(only_a: int, only_b: int) -> float:
    """Two-sided exact McNemar p-value from the discordant counts.

    Exact rather than chi-squared: the discordant counts here are small (often under 20),
    which is exactly where the chi-squared approximation misleads.
    """
    n = only_a + only_b
    if n == 0:
        return 1.0
    smaller = min(only_a, only_b)
    tail = sum(math.comb(n, k) for k in range(smaller + 1)) / (2**n)
    return float(min(1.0, 2 * tail))


@dataclass
class CaseOutcome:
    """How one arm did on one case."""

    case_id: str
    detected: bool = False
    #: Findings posted on a clean case. Every one is a candidate false positive.
    findings: int = 0
    #: Findings that landed on the right line but described a different problem. Reported
    #: so the gap between positional and subject-matched scoring stays visible.
    near_misses: int = 0
    #: For seeded cases with callers: did the finding cite a real location?
    citations_total: int = 0
    citations_resolvable: int = 0
    operator: str | None = None
    error: str | None = None


@dataclass
class ArmResult:
    """One arm of the ablation, across the whole corpus."""

    name: str
    outcomes: dict[str, CaseOutcome] = field(default_factory=dict)

    def add(self, outcome: CaseOutcome) -> None:
        self.outcomes[outcome.case_id] = outcome

    def detected_ids(self) -> set[str]:
        return {cid for cid, o in self.outcomes.items() if o.detected}


def finding_is_near(finding: Finding, case: Case) -> bool:
    """Positional match only: does the finding's span reach the seeded line?"""
    mutation = case.mutation
    if mutation is None:
        return False
    if finding.file != mutation.path:
        return False
    return (
        finding.start_line - HIT_TOLERANCE
        <= mutation.line
        <= finding.end_line + HIT_TOLERANCE
    )


def finding_is_about(finding: Finding, case: Case) -> bool:
    """Does the finding actually describe THIS defect?

    Position alone over-credits badly, and assuming otherwise inflated every recall number
    in this project before it was caught. On the added-call corpus the diff-only arm scored
    16/16 while saying "added with unclear purpose", "does not check for None input values"
    and — incorrectly — "calls an undefined function". Not one of those is the seeded
    missing-argument defect, but every one of them landed on the right line.

    So a hit requires the finding to mention something from the operator's own vocabulary.
    Matching is generous within a class (any single keyword suffices, and paraphrase is
    fine) and strict across classes. An operator with no keywords falls back to positional
    matching rather than scoring zero.
    """
    mutation = case.mutation
    if mutation is None:
        return False
    if not mutation.hit_keywords:
        return True
    haystack = f"{finding.claim} {finding.rationale}".lower()
    return any(keyword.lower() in haystack for keyword in mutation.hit_keywords)


def finding_hits(finding: Finding, case: Case) -> bool:
    """Does this finding detect the seeded defect? Position AND subject must both match."""
    return finding_is_near(finding, case) and finding_is_about(finding, case)


def score_case(case: Case, findings: list[Finding], known_locations: set[str]) -> CaseOutcome:
    outcome = CaseOutcome(
        case_id=case.case_id,
        operator=case.mutation.operator if case.mutation else None,
        findings=len(findings),
    )
    if case.is_seeded:
        outcome.detected = any(finding_hits(f, case) for f in findings)
        outcome.near_misses = sum(
            1 for f in findings if finding_is_near(f, case) and not finding_is_about(f, case)
        )
        for finding in findings:
            if not finding_hits(finding, case):
                continue
            for citation in finding.citations:
                outcome.citations_total += 1
                if _normalise(citation) in known_locations:
                    outcome.citations_resolvable += 1
    return outcome


def _normalise(citation: str) -> str:
    return citation.strip().lstrip("./").replace("\\", "/")


@dataclass
class Comparison:
    metric: str
    a_name: str
    b_name: str
    a_successes: int
    b_successes: int
    total: int
    only_a: int
    only_b: int
    p_value: float

    @property
    def a_rate(self) -> float:
        return self.a_successes / self.total if self.total else 0.0

    @property
    def b_rate(self) -> float:
        return self.b_successes / self.total if self.total else 0.0

    @property
    def delta(self) -> float:
        return self.b_rate - self.a_rate

    @property
    def significant(self) -> bool:
        return self.p_value < 0.05

    def to_dict(self) -> dict[str, object]:
        return {
            "metric": self.metric,
            "arms": [self.a_name, self.b_name],
            "n": self.total,
            f"{self.a_name}_rate": round(self.a_rate, 4),
            f"{self.a_name}_ci": [round(v, 4) for v in wilson_interval(self.a_successes, self.total)],
            f"{self.b_name}_rate": round(self.b_rate, 4),
            f"{self.b_name}_ci": [round(v, 4) for v in wilson_interval(self.b_successes, self.total)],
            "delta_pp": round(self.delta * 100, 2),
            "discordant": {f"only_{self.a_name}": self.only_a, f"only_{self.b_name}": self.only_b},
            "mcnemar_p": round(self.p_value, 6),
            "significant_at_0.05": self.significant,
        }


def compare_arms(
    a: ArmResult,
    b: ArmResult,
    metric: str = "recall",
    *,
    case_ids: set[str] | None = None,
) -> Comparison:
    """Paired comparison over the cases both arms actually scored.

    `case_ids` restricts the comparison to a population — in practice the seeded cases.
    Without it the clean controls are folded in, where neither arm can "detect" anything;
    those pairs are concordant so McNemar ignores them and the p-value is unchanged, but
    the reported rates come out diluted (37/74 instead of 37/44) and read as a much worse
    reviewer than the one that was measured.
    """
    shared = sorted(set(a.outcomes) & set(b.outcomes))
    if case_ids is not None:
        shared = [case_id for case_id in shared if case_id in case_ids]
    only_a = only_b = 0
    a_hits = b_hits = 0
    for case_id in shared:
        hit_a = a.outcomes[case_id].detected
        hit_b = b.outcomes[case_id].detected
        a_hits += hit_a
        b_hits += hit_b
        if hit_a and not hit_b:
            only_a += 1
        elif hit_b and not hit_a:
            only_b += 1

    return Comparison(
        metric=metric,
        a_name=a.name,
        b_name=b.name,
        a_successes=a_hits,
        b_successes=b_hits,
        total=len(shared),
        only_a=only_a,
        only_b=only_b,
        p_value=mcnemar(only_a, only_b),
    )


def recall_by_operator(arm: ArmResult) -> dict[str, dict[str, object]]:
    """Per-bug-class recall, with intervals.

    The aggregate answers "how good is it on this mix of bugs", which is only as
    meaningful as the mix. The per-class table is what says anything transferable.
    """
    buckets: dict[str, list[bool]] = {}
    for outcome in arm.outcomes.values():
        if outcome.operator is None:
            continue
        buckets.setdefault(outcome.operator, []).append(outcome.detected)

    table: dict[str, dict[str, object]] = {}
    for operator, hits in sorted(buckets.items()):
        detected = sum(hits)
        low, high = wilson_interval(detected, len(hits))
        table[operator] = {
            "n": len(hits),
            "detected": detected,
            "recall": round(detected / len(hits), 4),
            "ci95": [round(low, 4), round(high, 4)],
        }
    return table


def precision_summary(arm: ArmResult, clean_ids: set[str]) -> dict[str, object]:
    """False-positive behaviour on clean diffs.

    Reported as findings-per-clean-diff and as the share of clean diffs left alone, not as
    a precision percentage. Calling a finding on assumed-clean code a "false positive"
    would assert the code is defect-free, which nobody has established — these are real
    merged commits, not verified-correct ones.
    """
    outcomes = [o for cid, o in arm.outcomes.items() if cid in clean_ids]
    if not outcomes:
        return {"n": 0}
    total_findings = sum(o.findings for o in outcomes)
    silent = sum(1 for o in outcomes if o.findings == 0)
    low, high = wilson_interval(silent, len(outcomes))
    return {
        "n": len(outcomes),
        "total_findings": total_findings,
        "findings_per_diff": round(total_findings / len(outcomes), 3),
        "clean_diffs_with_no_comment": silent,
        "silence_rate": round(silent / len(outcomes), 4),
        "silence_ci95": [round(low, 4), round(high, 4)],
    }


def grounding_summary(arm: ArmResult) -> dict[str, object]:
    """Are cited locations real?

    A fabricated `file:line` is indistinguishable from a real one to a reader, which makes
    it the most damaging thing this reviewer can emit. It is measured directly rather than
    inferred from recall.
    """
    total = sum(o.citations_total for o in arm.outcomes.values())
    resolvable = sum(o.citations_resolvable for o in arm.outcomes.values())
    findings_with_citations = sum(1 for o in arm.outcomes.values() if o.citations_total)
    if total == 0:
        return {"citations": 0, "note": "no detecting finding cited a location"}
    low, high = wilson_interval(resolvable, total)
    return {
        "citations": total,
        "resolvable": resolvable,
        "resolvable_rate": round(resolvable / total, 4),
        "ci95": [round(low, 4), round(high, 4)],
        "cases_citing_anything": findings_with_citations,
    }
