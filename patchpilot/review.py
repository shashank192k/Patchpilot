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
from pathlib import Path
from typing import Any, Protocol

from patchpilot.context.bundle import ContextBundle
from patchpilot.llm.client import SupportsJSON
from patchpilot.llm.tokens import estimate_tokens
from patchpilot.logging import get_logger
from patchpilot.passes.base import PassRunner, PassSpec
from patchpilot.pipeline.anchor import AnchorReport, anchor
from patchpilot.pipeline.confidence import CalibrationContext
from patchpilot.pipeline.funnel import SuppressionStore, run_pipeline
from patchpilot.pipeline.linters import LintRun, run_linters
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
    #: Survived every quality gate but lost to the comment budget. Disclosed, not deleted.
    withheld: list[Finding] = field(default_factory=list)
    pass_results: list[PassResult] = field(default_factory=list)
    groups: list[FileGroup] = field(default_factory=list)
    context_debug: list[dict[str, Any]] = field(default_factory=list)
    #: raw -> validated -> anchored -> ... Every stage, so a thin review is explainable.
    funnel: dict[str, int] = field(default_factory=dict)
    pipeline_report: dict[str, Any] = field(default_factory=dict)
    lint_tools: list[str] = field(default_factory=list)
    lint_skipped: dict[str, str] = field(default_factory=dict)
    timings: dict[str, float] = field(default_factory=dict)
    anchor_counts: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    @property
    def context_aware(self) -> bool:
        return bool(self.context_debug)

    @property
    def suppressed_count(self) -> int:
        return len(self.withheld)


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
        root: Path | None = None,
        suppressions: SuppressionStore | None = None,
        max_context_tokens: int = 20_000,
        max_files: int = 40,
        max_workers: int = 5,
        min_confidence: float = 0.6,
        max_comments: int = 10,
        run_lint: bool = True,
    ) -> None:
        if not specs:
            raise ValueError("Reviewer needs at least one pass")
        self.llm = llm
        self.specs = specs
        self.context_builder = context_builder
        #: The checkout. Needed to read file contents for suggestion validation and to
        #: run the repository's own linters; absent in fixture-only tests.
        self.root = root
        self.suppressions = suppressions
        self.max_context_tokens = max_context_tokens
        self.max_files = max_files
        self.max_workers = max_workers
        self.min_confidence = min_confidence
        self.max_comments = max_comments
        self.run_lint = run_lint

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

        pipeline_started = time.monotonic()
        sources = self._read_sources(report.kept)
        lint = self._run_lint(diff)
        if lint is not None:
            outcome.lint_tools = lint.tools_run
            outcome.lint_skipped = lint.skipped

        filtered = run_pipeline(
            report.kept,
            sources=sources,
            lint=lint,
            calibration=self._calibration_context(diff),
            suppressions=self.suppressions,
            min_confidence=self.min_confidence,
            max_comments=self.max_comments,
        )
        outcome.findings = filtered.posted
        outcome.withheld = filtered.withheld
        outcome.pipeline_report = filtered.report.to_dict()
        outcome.timings["pipeline_s"] = round(time.monotonic() - pipeline_started, 3)

        outcome.funnel = {
            "raw": raw_and_dropped(outcome.pass_results),
            "validated": len(raw),
            "anchored": len(report.kept),
            **{k: v for k, v in filtered.report.counts.items() if k != "validated"},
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


    # --- pipeline inputs -----------------------------------------------------

    def _read_sources(self, findings: list[Finding]) -> dict[str, str]:
        """Head-revision contents of the files findings landed in.

        Only the files that actually carry a finding are read — suggestion validation is
        the only consumer, and reading a whole PR's worth of files to validate two patches
        would be wasteful on a large diff.
        """
        if self.root is None:
            return {}
        sources: dict[str, str] = {}
        for path in {f.file for f in findings}:
            try:
                sources[path] = (self.root / path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
        return sources

    def _run_lint(self, diff: PullRequestDiff) -> LintRun | None:
        if self.root is None or not self.run_lint:
            return None
        paths = [f.path for f in diff.reviewable]
        if not paths:
            return None
        try:
            return run_linters(self.root, paths)
        except Exception as exc:  # a linter must never take the review down with it
            log.warning("review.lint_failed", error=str(exc)[:200])
            return None

    def _calibration_context(self, diff: PullRequestDiff) -> CalibrationContext:
        """Facts from the index that a finding's confidence can be checked against."""
        context = CalibrationContext(changed_files={f.path for f in diff.reviewable})
        builder = self.context_builder
        index = getattr(builder, "index", None)
        if builder is None or index is None:
            return context

        for file_diff in diff.reviewable:
            try:
                changed = builder.changed_symbols([file_diff])  # type: ignore[attr-defined]
            except Exception:  # pragma: no cover — degrade rather than fail the review
                continue
            if changed:
                context.fan_in[file_diff.path] = max(c.fan_in for c in changed)
            for item in changed:
                if item.ambiguous:
                    context.ambiguous_symbols.add(item.symbol.name)
                result = index.references_to(
                    item.symbol.name, defining_path=item.file_path, language=item.language
                )
                for reference in result.references:
                    context.known_locations.add(f"{reference.path}:{reference.line}")
        return context


def raw_and_dropped(results: list[PassResult]) -> int:
    """Everything the models emitted, including what failed validation."""
    return sum(len(r.findings) + r.dropped for r in results)
