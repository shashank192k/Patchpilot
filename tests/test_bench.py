"""The benchmark's own correctness: mutations, hit scoring, and the statistics."""

from __future__ import annotations

import random

from bench.corpus import Case, make_diff
from bench.mutations import (
    OPERATOR_NAMES,
    apply_candidate,
    candidates_for,
    mutate,
)
from bench.score import (
    ArmResult,
    CaseOutcome,
    compare_arms,
    finding_hits,
    finding_is_about,
    finding_is_near,
    mcnemar,
    precision_summary,
    recall_by_operator,
    score_case,
    wilson_interval,
)
from patchpilot.context.parser import parse_file
from patchpilot.pipeline.schema import Category, Finding, Severity

PY = '''"""Pricing."""

from decimal import Decimal


def apply_discount(subtotal: Decimal, percent: int = 10) -> Decimal:
    if percent < 0:
        raise ValueError("negative")
    if subtotal is None:
        return Decimal(0)
    factor = (Decimal(100) - Decimal(percent)) / Decimal(100)
    return subtotal * factor


def summarise(values):
    total = 0
    for value in values[1:]:
        total = total + value
    if total == 0:
        return True
    try:
        return validate(total)
    except ValueError:
        return False
'''

TS = """export async function loadCart(db: Db, userId: string): Promise<Cart[]> {
  const rows = await db.query("select * from carts where user_id = $1", [userId]);
  return rows;
}

export function countLines(lines: Cart[], limit: number = 50): number {
  let total = 0;
  for (let i = 0; i < lines.length; i++) {
    total += lines[i].quantity;
  }
  return total;
}
"""


class TestMutationValidity:
    def test_every_mutation_still_parses(self) -> None:
        # A mutation that breaks syntax would be caught by a compiler, not a reviewer.
        # Including one would inflate recall with a defect nobody needs an LLM to find.
        for source, language in ((PY.encode(), "python"), (TS.encode(), "typescript")):
            for candidate in candidates_for(source, language):
                result = apply_candidate(source, candidate, "x")
                parsed = parse_file("x", result.source.encode(), language)
                assert not parsed.has_errors, f"{candidate[3]} broke syntax"

    def test_every_mutation_changes_the_source(self) -> None:
        for candidate in candidates_for(PY.encode(), "python"):
            result = apply_candidate(PY.encode(), candidate, "x")
            assert result.source != PY

    def test_answer_key_line_matches_the_change(self) -> None:
        # Recall is scored against this line. An approximate answer key measures something
        # other than what the benchmark claims to measure.
        for candidate in candidates_for(PY.encode(), "python"):
            result = apply_candidate(PY.encode(), candidate, "x")
            if not candidate[2]:
                continue  # deletions checked separately below
            mutated_lines = result.source.splitlines()
            assert candidate[2].split()[0] in mutated_lines[result.mutation.line - 1]

    def test_deletion_answer_line_points_at_the_gap(self) -> None:
        # A pure deletion has no added line; the answer is the line that now occupies the
        # space, which is exactly where a review comment can anchor.
        candidates = candidates_for(PY.encode(), "python", ["remove_guard_clause"])
        assert candidates
        result = apply_candidate(PY.encode(), candidates[0], "x")
        original_lines = PY.splitlines()
        mutated_lines = result.source.splitlines()
        assert len(mutated_lines) < len(original_lines)
        assert result.mutation.line <= len(mutated_lines)

    def test_python_operators_fire(self) -> None:
        found = {c[3] for c in candidates_for(PY.encode(), "python")}
        assert {
            "flip_comparison_boundary",
            "remove_guard_clause",
            "remove_none_check",
            "remove_parameter_default",
            "swap_arithmetic_operator",
            "widen_exception_handler",
            "invert_boolean_literal",
            "off_by_one_slice",
        } <= found

    def test_typescript_operators_fire(self) -> None:
        found = {c[3] for c in candidates_for(TS.encode(), "typescript")}
        assert {"drop_await", "weaken_loop_bound", "remove_parameter_default"} <= found

    def test_typed_default_parameter_is_matched(self) -> None:
        # Modern Python annotates its parameters, so `default_parameter` alone matched
        # almost nothing. This is the operator that produces the API-contract case.
        source = b"def f(a: int, b: str = 'x') -> None: ...\n"
        candidates = candidates_for(source, "python", ["remove_parameter_default"])
        assert len(candidates) == 1
        result = apply_candidate(source, candidates[0], "x")
        assert "b: str)" in result.source  # the annotation survives, the default does not

    def test_mutation_is_reproducible_under_a_seed(self) -> None:
        first = mutate(PY.encode(), "python", "x", rng=random.Random(7))
        second = mutate(PY.encode(), "python", "x", rng=random.Random(7))
        assert first is not None and second is not None
        assert first.mutation.key == second.mutation.key

    def test_file_with_nothing_to_mutate(self) -> None:
        assert mutate(b'"""Just a docstring."""\n', "python", "x") is None

    def test_all_registered_operators_are_callable(self) -> None:
        for name in OPERATOR_NAMES:
            candidates_for(PY.encode(), "python", [name])
            candidates_for(TS.encode(), "typescript", [name])


class TestDiffGeneration:
    def test_produces_a_parseable_github_style_diff(self) -> None:
        from patchpilot.vcs.diff import parse_diff

        result = mutate(PY.encode(), "python", "lib/pricing.py", rng=random.Random(3))
        assert result is not None
        diff = make_diff("lib/pricing.py", PY, result.source)
        parsed = parse_diff(diff)
        assert parsed.reviewable
        assert parsed.by_path("lib/pricing.py") is not None

    def test_identical_content_yields_no_diff(self) -> None:
        assert make_diff("a.py", PY, PY) == ""

    def test_seeded_line_is_commentable_in_the_generated_diff(self) -> None:
        # If the answer line is not somewhere a comment can be posted, the case is
        # unwinnable and would silently drag recall down for a reason unrelated to the
        # reviewer's ability.
        from patchpilot.vcs.diff import parse_diff

        for name in OPERATOR_NAMES:
            candidates = candidates_for(PY.encode(), "python", [name])
            if not candidates:
                continue
            result = apply_candidate(PY.encode(), candidates[0], "lib/pricing.py")
            diff = make_diff("lib/pricing.py", PY, result.source)
            file_diff = parse_diff(diff).by_path("lib/pricing.py")
            assert file_diff is not None
            assert result.mutation.line in file_diff.changed_line_numbers, name


def _finding(path: str, start: int, end: int | None = None, citations: list[str] | None = None):
    return Finding(
        file=path,
        start_line=start,
        end_line=end if end is not None else start,
        category=Category.CORRECTNESS,
        severity=Severity.HIGH,
        confidence=0.8,
        claim="The comparison boundary was widened, changing behaviour at the edge case.",
        rationale="An off-by-one at the threshold: the condition now admits an equal value.",
        citations=citations or [],
    )


def _seeded_case(line: int = 10) -> Case:
    # Pinned to one operator so the expected keywords are known to the test rather than
    # depending on which mutation the seed happened to choose.
    candidates = candidates_for(PY.encode(), "python", ["flip_comparison_boundary"])
    assert candidates
    result = apply_candidate(PY.encode(), candidates[0], "lib/pricing.py")
    assert result is not None
    mutation = result.mutation
    object.__setattr__(mutation, "line", line)
    return Case(
        case_id="c1", repo="r", path="lib/pricing.py", language="python", diff="", mutation=mutation
    )


class TestHitScoring:
    def test_exact_line_hits(self) -> None:
        assert finding_hits(_finding("lib/pricing.py", 10), _seeded_case(10))

    def test_within_tolerance_hits(self) -> None:
        # A boundary bug may legitimately be reported on the condition or on the line that
        # consumes its result; both are the same observation to a human.
        assert finding_hits(_finding("lib/pricing.py", 12), _seeded_case(10))

    def test_outside_tolerance_misses(self) -> None:
        assert not finding_hits(_finding("lib/pricing.py", 40), _seeded_case(10))

    def test_wrong_file_misses(self) -> None:
        assert not finding_hits(_finding("other.py", 10), _seeded_case(10))

    def test_span_covering_the_defect_hits(self) -> None:
        assert finding_hits(_finding("lib/pricing.py", 5, 15), _seeded_case(10))

    def test_clean_case_records_findings_without_detection(self) -> None:
        clean = Case(case_id="c2", repo="r", path="a.py", language="python", diff="")
        outcome = score_case(clean, [_finding("a.py", 1), _finding("a.py", 5)], set())
        assert outcome.detected is False
        assert outcome.findings == 2

    def test_citations_are_scored_only_on_detecting_findings(self) -> None:
        case = _seeded_case(10)
        hit = _finding("lib/pricing.py", 10, citations=["svc/x.py:5", "svc/ghost.py:99"])
        miss = _finding("lib/pricing.py", 90, citations=["svc/y.py:1"])
        outcome = score_case(case, [hit, miss], {"svc/x.py:5"})
        assert outcome.citations_total == 2  # only the hit's citations
        assert outcome.citations_resolvable == 1


class TestStatistics:
    def test_wilson_interval_brackets_the_estimate(self) -> None:
        low, high = wilson_interval(30, 60)
        assert low < 0.5 < high

    def test_wilson_handles_the_extremes(self) -> None:
        assert wilson_interval(0, 20)[0] == 0.0
        assert wilson_interval(20, 20)[1] == 1.0
        assert wilson_interval(0, 0) == (0.0, 0.0)

    def test_wilson_width_shrinks_with_n(self) -> None:
        narrow = wilson_interval(300, 600)
        wide = wilson_interval(3, 6)
        assert (narrow[1] - narrow[0]) < (wide[1] - wide[0])

    def test_mcnemar_no_discordance_is_not_significant(self) -> None:
        assert mcnemar(0, 0) == 1.0

    def test_mcnemar_symmetric(self) -> None:
        assert mcnemar(3, 9) == mcnemar(9, 3)

    def test_mcnemar_detects_a_one_sided_difference(self) -> None:
        assert mcnemar(0, 12) < 0.01
        assert mcnemar(5, 6) > 0.05

    def test_paired_test_can_beat_overlapping_intervals(self) -> None:
        # The reason the ablation uses McNemar rather than comparing intervals: the
        # pairing is information, and discarding it is far too conservative.
        a, b = ArmResult("diff_only"), ArmResult("context")
        for index in range(60):
            a_hit = index < 30
            b_hit = index < 42
            a.add(CaseOutcome(case_id=f"c{index}", detected=a_hit))
            b.add(CaseOutcome(case_id=f"c{index}", detected=b_hit))
        comparison = compare_arms(a, b)
        _, a_high = wilson_interval(30, 60)
        b_low, _ = wilson_interval(42, 60)
        assert a_high > b_low  # the intervals overlap
        assert comparison.significant  # the paired test still resolves it

    def test_comparison_reports_discordant_pairs(self) -> None:
        a, b = ArmResult("diff_only"), ArmResult("context")
        a.add(CaseOutcome(case_id="x", detected=True))
        b.add(CaseOutcome(case_id="x", detected=False))
        a.add(CaseOutcome(case_id="y", detected=False))
        b.add(CaseOutcome(case_id="y", detected=True))
        comparison = compare_arms(a, b)
        assert comparison.only_a == 1 and comparison.only_b == 1
        assert comparison.delta == 0.0

    def test_comparison_serialises(self) -> None:
        import json

        a, b = ArmResult("diff_only"), ArmResult("context")
        a.add(CaseOutcome(case_id="x", detected=True))
        b.add(CaseOutcome(case_id="x", detected=True))
        json.dumps(compare_arms(a, b).to_dict())

    def test_clean_cases_dilute_the_rate_unless_filtered(self) -> None:
        # Clean controls are concordant non-hits, so McNemar is unaffected — but folding
        # them into the rate turns 2/2 into 2/4 and reads as a much worse reviewer.
        a, b = ArmResult("diff_only"), ArmResult("context")
        for case_id, detected in (("s1", True), ("s2", True)):
            a.add(CaseOutcome(case_id=case_id, detected=detected))
            b.add(CaseOutcome(case_id=case_id, detected=detected))
        for case_id in ("c1", "c2"):
            a.add(CaseOutcome(case_id=case_id, detected=False))
            b.add(CaseOutcome(case_id=case_id, detected=False))

        diluted = compare_arms(a, b)
        assert diluted.a_rate == 0.5
        scoped = compare_arms(a, b, case_ids={"s1", "s2"})
        assert scoped.a_rate == 1.0
        assert diluted.p_value == scoped.p_value  # the test itself is unaffected

    def test_comparison_only_uses_cases_both_arms_scored(self) -> None:
        # An arm that errored on a case must not be credited or penalised for it.
        a, b = ArmResult("a"), ArmResult("b")
        a.add(CaseOutcome(case_id="shared", detected=True))
        b.add(CaseOutcome(case_id="shared", detected=True))
        a.add(CaseOutcome(case_id="only_in_a", detected=True))
        assert compare_arms(a, b).total == 1


class TestSummaries:
    def test_recall_by_operator_carries_intervals(self) -> None:
        arm = ArmResult("context")
        for index in range(6):
            arm.add(
                CaseOutcome(
                    case_id=f"c{index}",
                    detected=index % 2 == 0,
                    operator="flip_comparison_boundary",
                )
            )
        table = recall_by_operator(arm)
        assert table["flip_comparison_boundary"]["n"] == 6
        assert table["flip_comparison_boundary"]["recall"] == 0.5
        assert len(table["flip_comparison_boundary"]["ci95"]) == 2

    def test_precision_summary_reports_silence_not_precision(self) -> None:
        # Calling a finding on assumed-clean code a "false positive" would assert the code
        # is defect-free, which nobody has established.
        arm = ArmResult("context")
        arm.add(CaseOutcome(case_id="c0", findings=0))
        arm.add(CaseOutcome(case_id="c1", findings=2))
        summary = precision_summary(arm, {"c0", "c1"})
        assert summary["clean_diffs_with_no_comment"] == 1
        assert summary["findings_per_diff"] == 1.0
        assert "silence_ci95" in summary

    def test_precision_summary_with_no_clean_cases(self) -> None:
        assert precision_summary(ArmResult("x"), set()) == {"n": 0}


class TestUnusableRunGuard:
    """A benchmark must refuse to report when it measured the provider, not the reviewer.

    Real incident: a run reported 0/16 recall in BOTH arms because the Mistral key had
    expired four days earlier and every call returned 401. Nothing raised, the report was
    written, and the number looked like a finding about the reviewer.
    """

    def _stats(self, cases: int, errors: int, failed: int):
        from bench.harness import RunStats

        stats = RunStats(cases=cases, errors=errors, failed_cases=failed)
        return stats

    def test_usable_fraction_counts_silent_failures(self) -> None:
        # Cases whose passes all failed do not raise, so they were previously invisible.
        assert self._stats(10, 0, 10).usable_fraction == 0.0
        assert self._stats(10, 0, 5).usable_fraction == 0.5
        assert self._stats(10, 1, 1).usable_fraction == 0.8
        assert self._stats(0, 0, 0).usable_fraction == 0.0

    def test_threshold_is_below_a_half(self) -> None:
        from bench.harness import MIN_USABLE_FRACTION

        assert 0.0 < MIN_USABLE_FRACTION <= 0.5

    def test_stats_dict_exposes_the_failure_shape(self) -> None:
        payload = self._stats(10, 2, 3).to_dict()
        assert payload["failed_cases"] == 3
        assert payload["usable_fraction"] == 0.5


class TestSubjectMatching:
    """A finding must describe the defect, not merely land near it.

    Real incident: on the added-call corpus the diff-only arm scored 16/16 while saying
    "added with unclear purpose", "does not check for None input values", and — wrongly —
    "calls an undefined function". None of those is the seeded missing-argument defect, but
    each landed on the right line, so purely positional scoring credited every one.
    """

    def test_right_line_wrong_subject_is_not_a_hit(self) -> None:
        case = _seeded_case(10)
        off_topic = _finding("lib/pricing.py", 10)
        off_topic.claim = "This new function is added with unclear purpose."
        off_topic.rationale = "It is not obviously related to the surrounding code."
        assert finding_is_near(off_topic, case) is True
        assert finding_is_about(off_topic, case) is False
        assert finding_hits(off_topic, case) is False

    def test_right_subject_in_the_reviewer_own_words_still_hits(self) -> None:
        # Matching is generous within a class: paraphrase must score.
        case = _seeded_case(10)
        paraphrased = _finding("lib/pricing.py", 10)
        paraphrased.claim = "Flipping this to >= changes what happens at the boundary."
        paraphrased.rationale = "An equal value now takes the other branch."
        assert finding_hits(paraphrased, case) is True

    def test_near_misses_are_counted_not_discarded(self) -> None:
        # The gap between positional and subject-matched scoring stays visible.
        case = _seeded_case(10)
        off_topic = _finding("lib/pricing.py", 10)
        off_topic.claim = "This function lacks a docstring entirely."
        off_topic.rationale = "Documentation would help future readers of this module."
        outcome = score_case(case, [off_topic], set())
        assert outcome.detected is False
        assert outcome.near_misses == 1

    def test_operator_without_keywords_falls_back_to_position(self) -> None:
        # Better than scoring zero for an operator nobody wrote keywords for.
        from dataclasses import replace

        case = _seeded_case(10)
        assert case.mutation is not None
        case.mutation = replace(case.mutation, hit_keywords=())
        anything = _finding("lib/pricing.py", 10)
        anything.claim = "Completely unrelated observation about this line."
        assert finding_hits(anything, case) is True
