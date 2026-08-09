"""The filter chain, end to end, with a counted funnel.

Every stage here removes findings, and every removal is recorded. That is the whole point:
when a review posts two comments on a fifty-file PR, the only useful question is *which
stage ate the rest*, and a reviewer that cannot answer it is untunable. The funnel is
attached to every run as an artifact and summarised in the PR comment.

Order matters and is not arbitrary:

1. **anchor** first — a finding that cannot be posted is not worth calibrating.
2. **suggestions** next, because whether a patch survived validation is an input to
   confidence, not an output of it.
3. **dedupe** before thresholding, so that agreement between passes can raise a finding
   over the line rather than three copies being independently cut.
4. **lint subtraction** before ranking: restating a linter is never worth a comment slot.
5. **threshold**, then **suppressions**, then **budget** last — the budget must cut the
   least important of what actually survived, not compete with quality filters.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from patchpilot.logging import get_logger
from patchpilot.pipeline.confidence import CalibrationContext, CalibrationResult, calibrate_all
from patchpilot.pipeline.dedup import dedupe
from patchpilot.pipeline.linters import LintRun, subtract_lint_findings
from patchpilot.pipeline.schema import Finding
from patchpilot.pipeline.suggestions import apply_suggestion_policy

log = get_logger(__name__)


class SuppressionStore(Protocol):
    """Learned mute-list. Supplied in Phase 5; absent means nothing is suppressed."""

    def is_suppressed(self, finding: Finding) -> str | None: ...


@dataclass
class FunnelReport:
    """Counts at every stage, plus the reasons behind each drop."""

    counts: dict[str, int] = field(default_factory=dict)
    suggestions_rejected: list[str] = field(default_factory=list)
    lint_subtracted: list[str] = field(default_factory=list)
    below_threshold: list[str] = field(default_factory=list)
    suppressed: list[str] = field(default_factory=list)
    over_budget: list[str] = field(default_factory=list)
    calibrations: list[str] = field(default_factory=list)

    def record(self, stage: str, count: int) -> None:
        self.counts[stage] = count

    def to_dict(self) -> dict[str, object]:
        return {
            "counts": self.counts,
            "suggestions_rejected": self.suggestions_rejected,
            "lint_subtracted": self.lint_subtracted,
            "below_threshold": self.below_threshold,
            "suppressed": self.suppressed,
            "over_budget": self.over_budget,
            "calibrations": self.calibrations[:40],
        }


@dataclass
class PipelineResult:
    posted: list[Finding]
    #: Survived every quality gate but lost to the comment budget. Disclosed in the
    #: summary comment so a capped review never reads as a complete one.
    withheld: list[Finding]
    report: FunnelReport


def run_pipeline(
    findings: list[Finding],
    *,
    sources: dict[str, str],
    lint: LintRun | None = None,
    calibration: CalibrationContext | None = None,
    suppressions: SuppressionStore | None = None,
    min_confidence: float = 0.6,
    max_comments: int = 10,
) -> PipelineResult:
    report = FunnelReport()
    report.record("validated", len(findings))

    findings, rejected = apply_suggestion_policy(findings, sources)
    report.suggestions_rejected = rejected
    report.record("after_suggestion_check", len(findings))

    calibration = calibration or CalibrationContext()
    results: list[CalibrationResult] = calibrate_all(findings, calibration)
    report.calibrations = [
        f"{r.finding.file}:{r.finding.start_line} {r.explain()}" for r in results if r.adjustments
    ]

    deduped = dedupe(findings)
    report.record("after_dedup", len(deduped.findings))
    findings = deduped.findings

    if lint is not None:
        findings, subtracted = subtract_lint_findings(findings, lint)
        report.lint_subtracted = subtracted
    report.record("after_lint_subtraction", len(findings))

    above: list[Finding] = []
    for finding in findings:
        if finding.score >= min_confidence:
            above.append(finding)
        else:
            report.below_threshold.append(
                f"{finding.file}:{finding.start_line} {finding.score:.2f} < {min_confidence:.2f}"
            )
    findings = above
    report.record("above_threshold", len(findings))

    if suppressions is not None:
        surviving: list[Finding] = []
        for finding in findings:
            reason = suppressions.is_suppressed(finding)
            if reason is None:
                surviving.append(finding)
            else:
                finding.suppressed_by = reason
                report.suppressed.append(f"{finding.file}:{finding.start_line} muted by {reason}")
        findings = surviving
    report.record("after_suppressions", len(findings))

    ranked = sorted(findings, key=lambda f: f.rank_key(), reverse=True)
    posted, withheld = ranked[:max_comments], ranked[max_comments:]
    report.over_budget = [f"{f.file}:{f.start_line} {f.category} {f.score:.2f}" for f in withheld]
    report.record("posted", len(posted))

    log.info("pipeline.complete", **{k: v for k, v in report.counts.items()})
    return PipelineResult(posted=posted, withheld=withheld, report=report)
