"""The orchestrator: diff in, findings out.

Two structural choices worth naming.

**Files are grouped, not reviewed one at a time.** A per-file request would anchor
perfectly but costs one LLM call per file per pass — 40 files times 5 passes is 200 calls
on a PR that a human reads in fifteen minutes. Files are packed into groups that fit a
token budget, largest-risk first, so a big PR degrades by reviewing its riskiest files
thoroughly rather than reviewing everything badly.

**Passes run concurrently and fail independently.** One pass hitting a rate limit must not
cost the findings of the other four, so each returns a `PassResult` carrying its own error
rather than raising. The funnel counts every stage, which is what makes a thin review
explainable after the fact instead of mysterious.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Protocol

from patchpilot.context.bundle import ContextBundle
from patchpilot.llm.client import SupportsJSON
from patchpilot.llm.tokens import estimate_tokens
from patchpilot.logging import get_logger
from patchpilot.passes.base import PassRunner, PassSpec
from patchpilot.pipeline.anchor import AnchorReport, anchor
from patchpilot.pipeline.schema import Finding, PassResult
from patchpilot.vcs.diff import FileDiff, PullRequestDiff

log = get_logger(__name__)


class ContextBuilder(Protocol):
    """Supplied by Phase 2. Absent in the diff-only ablation arm."""

    def build(self, files: list[FileDiff], budget_tokens: int) -> ContextBundle: ...


@dataclass
class FileGroup:
    files: list[FileDiff]
    diff_text: str
    tokens: int

    @property
    def paths(self) -> list[str]:
        return [f.path for f in self.files]


@dataclass
class ReviewOutcome:
    findings: list[Finding] = field(default_factory=list)
    pass_results: list[PassResult] = field(default_factory=list)
    groups: list[FileGroup] = field(default_factory=list)
    context_debug: list[dict[str, Any]] = field(default_factory=list)
    #: raw -> validated -> anchored -> ... Every stage, so a thin review is explainable.
    funnel: dict[str, int] = field(default_factory=dict)
    timings: dict[str, float] = field(default_factory=dict)
    anchor_counts: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    @property
    def context_aware(self) -> bool:
        return bool(self.context_debug)


def risk_score(file_diff: FileDiff) -> float:
    """How much attention this file deserves.

    Currently the change size alone. Phase 2 multiplies in symbol fan-in, which is the
    part that matters: a three-line change to a function called from forty places is a
    bigger risk than a hundred-line change to a leaf.
    """
    return float(file_diff.change_size)


def render_file_diff(file_diff: FileDiff) -> str:
    """A file's hunks as the model sees them, with new-file line numbers in the margin."""
    header = f"--- {file_diff.old_path}\n+++ {file_diff.path}"
    body = "\n".join(hunk.render() for hunk in file_diff.hunks)
    return f"{header}\n{body}"


def group_files(diff: PullRequestDiff, *, budget_tokens: int, max_files: int) -> list[FileGroup]:
    """Pack files into request-sized groups, riskiest first.

    Riskiest-first matters under truncation: when a PR is too large to review whole, the
    files that get reviewed should be the ones most likely to contain the problem, not the
    ones that happen to sort first alphabetically.
    """
    candidates = sorted(diff.reviewable, key=lambda f: (-risk_score(f), f.path))[:max_files]

    groups: list[FileGroup] = []
    current: list[FileDiff] = []
    current_text: list[str] = []
    current_tokens = 0

    for file_diff in candidates:
        text = render_file_diff(file_diff)
        cost = estimate_tokens(text)

        if current and current_tokens + cost > budget_tokens:
            groups.append(
                FileGroup(files=current, diff_text="\n\n".join(current_text), tokens=current_tokens)
            )
            current, current_text, current_tokens = [], [], 0

        # A single file larger than the whole budget still gets its own group. Truncating
        # it here would silently review half a file; the budgeter handles it downstream
        # where the loss is recorded.
        current.append(file_diff)
        current_text.append(text)
        current_tokens += cost

    if current:
        groups.append(FileGroup(files=current, diff_text="\n\n".join(current_text), tokens=current_tokens))
    return groups


class Reviewer:
    def __init__(
        self,
        llm: SupportsJSON,
        specs: list[PassSpec],
        *,
        context_builder: ContextBuilder | None = None,
        max_context_tokens: int = 20_000,
        max_files: int = 40,
        max_workers: int = 5,
    ) -> None:
        if not specs:
            raise ValueError("Reviewer needs at least one pass")
        self.llm = llm
        self.specs = specs
        self.context_builder = context_builder
        self.max_context_tokens = max_context_tokens
        self.max_files = max_files
        self.max_workers = max_workers

    def review(self, diff: PullRequestDiff) -> ReviewOutcome:
        outcome = ReviewOutcome()
        started = time.monotonic()

        # Half the budget for the diff itself, half for repository context. In the
        # diff-only arm the whole budget goes to the diff, which is the right control:
        # both arms get the same total, so the ablation measures what context *adds*,
        # not what a bigger prompt adds.
        diff_budget = (
            self.max_context_tokens // 2 if self.context_builder is not None else self.max_context_tokens
        )
        outcome.groups = group_files(diff, budget_tokens=diff_budget, max_files=self.max_files)
        outcome.timings["grouping_s"] = round(time.monotonic() - started, 3)

        reviewable = len(diff.reviewable)
        grouped = sum(len(g.files) for g in outcome.groups)
        if grouped < reviewable:
            # Never a silent cap: a truncated review that looks complete is a lie about
            # coverage, and coverage is what the reader assumes.
            message = f"{reviewable - grouped} of {reviewable} changed files exceeded the file cap"
            outcome.errors.append(message)
            log.warning("review.files_capped", capped=reviewable - grouped, total=reviewable)

        jobs: list[tuple[PassSpec, FileGroup, ContextBundle | None]] = []
        context_started = time.monotonic()
        for group in outcome.groups:
            bundle: ContextBundle | None = None
            if self.context_builder is not None:
                bundle = self.context_builder.build(group.files, self.max_context_tokens - group.tokens)
                outcome.context_debug.append({"paths": group.paths, **bundle.to_debug_dict()})
            for spec in self.specs:
                jobs.append((spec, group, bundle))
        outcome.timings["context_s"] = round(time.monotonic() - context_started, 3)

        passes_started = time.monotonic()
        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            outcome.pass_results = list(
                pool.map(lambda job: PassRunner(self.llm, job[0]).run(job[1].diff_text, job[2]), jobs)
            )
        outcome.timings["passes_s"] = round(time.monotonic() - passes_started, 3)

        raw: list[Finding] = []
        for result in outcome.pass_results:
            raw.extend(result.findings)
            if result.error:
                outcome.errors.append(f"{result.pass_name}: {result.error}")

        report: AnchorReport = anchor(raw, diff)
        outcome.anchor_counts = report.counts()
        outcome.findings = report.kept

        outcome.funnel = {
            "raw": raw_and_dropped(outcome.pass_results),
            "validated": len(raw),
            "anchored": len(report.kept),
        }
        outcome.timings["total_s"] = round(time.monotonic() - started, 3)
        log.info(
            "review.complete",
            groups=len(outcome.groups),
            passes=len(outcome.pass_results),
            findings=len(outcome.findings),
            seconds=outcome.timings["total_s"],
        )
        return outcome


def raw_and_dropped(results: list[PassResult]) -> int:
    """Everything the models emitted, including what failed validation."""
    return sum(len(r.findings) + r.dropped for r in results)
