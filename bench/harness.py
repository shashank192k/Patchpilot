"""Running the benchmark.

One subtlety governs the whole design: **the working tree must match the diff.** The
context builder reads files from disk to resolve enclosing symbols and callers. If a
seeded case leaves the original file in place, the reviewer is shown a diff claiming a
line changed and a file where it did not — so the context arm would be fed context that
contradicts its own diff, and would be measured on an inconsistency rather than on the
value of context. Each case therefore materialises its own state and restores it after.

Cases run sequentially. That is not a limitation to be optimised away: free-tier providers
meter per minute, and the run is rate-limited rather than CPU-limited, so concurrency buys
429s rather than speed.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from bench.corpus import Case, Corpus
from bench.score import ArmResult, CaseOutcome, score_case
from patchpilot.context.builder import RepoContextBuilder
from patchpilot.context.index import SymbolIndex, build_index
from patchpilot.llm.client import LLMError, LLMRouter
from patchpilot.logging import get_logger
from patchpilot.passes.base import PassSpec
from patchpilot.review import Reviewer
from patchpilot.vcs.diff import DiffParseError, parse_diff

log = get_logger(__name__)

#: Below this share of usable cases the run is refused rather than reported.
MIN_USABLE_FRACTION = 0.5


@dataclass
class ArmConfig:
    name: str
    context: bool
    #: Threshold used for scoring. Held identical across arms so the ablation measures
    #: context and not two different filter settings.
    min_confidence: float = 0.5
    max_comments: int = 10


class BenchmarkUnusable(RuntimeError):
    """Too many cases failed for the numbers to mean anything.

    Raised rather than returned. A benchmark that prints "recall 0.000" when the API key
    expired is worse than one that crashes: the number looks like a finding about the
    reviewer, and it is a finding about the credentials. This was not hypothetical — a
    run reported 0/16 in both arms because the provider key had expired four days
    earlier, and every call 401'd.
    """


@dataclass
class RunStats:
    cases: int = 0
    #: Cases that raised out of `_run_case`.
    errors: int = 0
    #: Cases that completed but whose passes ALL failed — an expired key, an exhausted
    #: quota. Counted separately because these do not raise and so were previously
    #: invisible in the run summary.
    failed_cases: int = 0
    llm_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    seconds: float = 0.0
    per_case_seconds: list[float] = field(default_factory=list)

    @property
    def usable_fraction(self) -> float:
        """Share of cases that produced a real answer rather than an error."""
        if self.cases == 0:
            return 0.0
        return (self.cases - self.errors - self.failed_cases) / self.cases

    def to_dict(self) -> dict[str, object]:
        ordered = sorted(self.per_case_seconds)
        median = ordered[len(ordered) // 2] if ordered else 0.0
        return {
            "cases": self.cases,
            "errors": self.errors,
            "failed_cases": self.failed_cases,
            "usable_fraction": round(self.usable_fraction, 4),
            "llm_calls": self.llm_calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cost_usd": round(self.cost_usd, 5),
            "wall_clock_s": round(self.seconds, 1),
            "median_case_s": round(median, 2),
        }


@contextmanager
def materialise(case: Case) -> Iterator[Path]:
    """Put the working tree into the state the case's diff describes, then restore it."""
    root = Path(case.worktree)
    if case.mutation is None:
        yield root
        return

    target = root / case.mutation.path
    original = target.read_bytes()
    try:
        # Reconstruct the mutated file by applying the diff's own after-state: the case
        # already carries it, so re-deriving would risk drifting from what was scored.
        mutated = _apply_case_diff(original.decode("utf-8", errors="replace"), case)
        target.write_text(mutated, encoding="utf-8", newline="")
        yield root
    finally:
        target.write_bytes(original)


def _apply_case_diff(original: str, case: Case) -> str:
    """Rebuild the mutated file from the case's unified diff."""
    parsed = parse_diff(case.diff)
    file_diff = parsed.by_path(case.path)
    if file_diff is None:
        return original

    lines = original.splitlines(keepends=True)
    out: list[str] = []
    cursor = 0
    for hunk in file_diff.hunks:
        start = hunk.old_start - 1
        out.extend(lines[cursor:start])
        for line in hunk.lines:
            if line.kind.value in ("context", "added"):
                out.append(line.text + "\n")
        cursor = start + hunk.old_count
    out.extend(lines[cursor:])
    return "".join(out)


@contextmanager
def _checked_out(root: Path, revision: str | None) -> Iterator[None]:
    """Detach onto a revision for the duration, then return to where we were."""
    if revision is None:
        yield
        return
    previous = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
    ).stdout.strip()
    try:
        subprocess.run(["git", "checkout", "-q", revision], cwd=root, check=True, capture_output=True)
        yield
    finally:
        subprocess.run(["git", "checkout", "-q", previous], cwd=root, check=True, capture_output=True)


class Harness:
    def __init__(
        self,
        models: list[str],
        passes: list[PassSpec],
        *,
        timeout_s: float = 120.0,
        min_interval_s: float = 0.6,
    ) -> None:
        self.models = models
        self.passes = passes
        self.timeout_s = timeout_s
        self.min_interval_s = min_interval_s
        self._indexes: dict[str, SymbolIndex] = {}

    def _index_for(self, root: Path) -> SymbolIndex:
        """One index per repository, reused across that repo's cases.

        Rebuilding per case would dominate the run and measure indexing throughput rather
        than review quality. The index is built from the unmutated tree; a single-line
        mutation does not change the symbol graph, and the enclosing-symbol *source* is
        read live from disk, which is the part that must match.
        """
        key = str(root)
        if key not in self._indexes:
            self._indexes[key] = build_index(root)
        return self._indexes[key]

    def run_arm(self, corpus: Corpus, config: ArmConfig) -> tuple[ArmResult, RunStats]:
        arm = ArmResult(name=config.name)
        stats = RunStats()
        started = time.monotonic()

        # One router for the whole arm: usage accumulates across cases, and the pacing
        # lock is shared, which is what actually keeps a free-tier quota intact.
        router = LLMRouter(self.models, timeout=self.timeout_s, min_interval_s=self.min_interval_s)

        for index, case in enumerate(corpus.cases, start=1):
            case_started = time.monotonic()
            try:
                outcome = self._run_case(case, config, router)
            except (DiffParseError, LLMError, OSError, subprocess.CalledProcessError) as exc:
                stats.errors += 1
                outcome = CaseOutcome(
                    case_id=case.case_id,
                    operator=case.mutation.operator if case.mutation else None,
                    error=str(exc)[:200],
                )
                log.warning("bench.case_failed", case=case.case_id, error=str(exc)[:160])

            if outcome.error:
                stats.failed_cases += 1
            arm.add(outcome)
            stats.cases += 1
            stats.per_case_seconds.append(time.monotonic() - case_started)
            if index % 10 == 0:
                log.info(
                    "bench.progress",
                    arm=config.name,
                    done=index,
                    total=len(corpus.cases),
                    detected=len(arm.detected_ids()),
                )

        stats.seconds = time.monotonic() - started
        if stats.usable_fraction < MIN_USABLE_FRACTION:
            raise BenchmarkUnusable(
                f"arm {config.name!r}: only {stats.usable_fraction:.0%} of {stats.cases} cases "
                f"produced an answer ({stats.errors} raised, {stats.failed_cases} had every "
                f"pass fail). Refusing to report — this measures the provider, not the "
                f"reviewer. Check API keys and quotas."
            )
        snapshot = router.usage.snapshot()
        stats.llm_calls = int(snapshot["calls"])
        stats.prompt_tokens = int(snapshot["prompt_tokens"])
        stats.completion_tokens = int(snapshot["completion_tokens"])
        stats.cost_usd = float(snapshot["cost_usd"])
        return arm, stats

    def _run_case(self, case: Case, config: ArmConfig, router: LLMRouter) -> CaseOutcome:
        diff = parse_diff(case.diff)
        if not diff.reviewable:
            return CaseOutcome(
                case_id=case.case_id,
                operator=case.mutation.operator if case.mutation else None,
                error="nothing reviewable in this diff",
            )

        with _checked_out(Path(case.worktree), case.revision), materialise(case) as root:
            builder: RepoContextBuilder | None = None
            known_locations: set[str] = set()
            if config.context:
                index = self._index_for(root)
                builder = RepoContextBuilder(root=root, index=index)
                known_locations = _known_locations(index, builder, diff)

            reviewer = Reviewer(
                router,
                self.passes,
                context_builder=builder,
                root=root,
                min_confidence=config.min_confidence,
                max_comments=config.max_comments,
                # Linters are disabled for the benchmark: their availability varies by
                # repository, so leaving them on would make one arm's score depend on
                # whether eslint happened to be installed rather than on the reviewer.
                run_lint=False,
            )
            outcome_data = reviewer.review(diff)

        outcome = score_case(case, outcome_data.findings, known_locations)
        outcome.error = "; ".join(outcome_data.errors)[:200] or None
        return outcome


def _known_locations(
    index: SymbolIndex, builder: RepoContextBuilder, diff: object
) -> set[str]:
    """Every `file:line` the index can vouch for, for grounding checks."""
    locations: set[str] = set()
    reviewable = getattr(diff, "reviewable", [])
    for file_diff in reviewable:
        for changed in builder.changed_symbols([file_diff]):
            result = index.references_to(
                changed.symbol.name,
                defining_path=changed.file_path,
                language=changed.language,
            )
            for reference in result.references:
                locations.add(f"{reference.path}:{reference.line}")
    return locations


def save_run(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
