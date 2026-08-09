"""The precision pipeline: suggestions, dedup, calibration, lint subtraction, budget."""

from __future__ import annotations

from pathlib import Path

import pytest

from patchpilot.pipeline.confidence import CalibrationContext, calibrate
from patchpilot.pipeline.dedup import claim_similarity, dedupe, keywords, same_issue
from patchpilot.pipeline.funnel import run_pipeline
from patchpilot.pipeline.linters import LintFinding, LintRun, run_linters, subtract_lint_findings
from patchpilot.pipeline.schema import Category, Finding, Severity
from patchpilot.pipeline.suggestions import validate_suggestion

PY_SOURCE = """def compute(items):
    total = 0
    for item in items:
        total += item.price
    return total
"""

TS_SOURCE = """export async function loadCart(db: Db, userId: string): Promise<Cart> {
  const rows = await db.query("select * from carts where user_id = $1", [userId]);
  return { items: rows };
}
"""


def _finding(
    *,
    file: str = "src/a.py",
    start: int = 2,
    end: int | None = None,
    category: Category = Category.CORRECTNESS,
    severity: Severity = Severity.HIGH,
    confidence: float = 0.8,
    claim: str = "The accumulator starts at zero and never resets between batches.",
    rationale: str = "A stale total leaks into the next call because the variable is module level.",
    patch: str | None = None,
    citations: list[str] | None = None,
    pass_name: str = "correctness",
) -> Finding:
    return Finding(
        file=file,
        start_line=start,
        end_line=end if end is not None else start,
        category=category,
        severity=severity,
        confidence=confidence,
        claim=claim,
        rationale=rationale,
        suggested_patch=patch,
        citations=citations or [],
        pass_name=pass_name,
    )


class TestSuggestionValidation:
    def test_syntactically_valid_patch_is_accepted(self) -> None:
        finding = _finding(file="src/a.py", start=2, patch="    total = start_value")
        assert validate_suggestion(finding, PY_SOURCE).accepted is True

    @pytest.mark.parametrize(
        ("language", "source", "patch"),
        [
            ("ts", TS_SOURCE, '  const rows = await db.query("x";'),
            ("ts", TS_SOURCE, "  function broken() { return 1;"),
            ("py", PY_SOURCE, "    total = compute(1, 2"),
            ("py", PY_SOURCE, "    def f(:"),
        ],
    )
    def test_structurally_broken_patch_is_rejected(
        self, language: str, source: str, patch: str
    ) -> None:
        path = "src/cart.ts" if language == "ts" else "src/a.py"
        check = validate_suggestion(_finding(file=path, start=2, patch=patch), source)
        assert check.accepted is False
        assert "does not parse" in check.reason

    def test_dropped_argument_is_rejected_even_though_it_parses(self) -> None:
        # THE case that motivated this module, and the one a pure syntax check misses:
        # a trailing comma in a call is legal in both TypeScript and Python (verified —
        # tree-sitter reports no error), so this is valid code calling a two-argument
        # function with one argument.
        patch = '  const rows = await db.query("select * from carts where user_id = $1", );'
        finding = _finding(file="src/cart.ts", start=2, patch=patch)
        assert validate_suggestion(finding, TS_SOURCE).accepted is False
        # confirm the premise rather than assuming it
        from patchpilot.context.parser import parse_file

        assert parse_file("x", patch.encode(), "typescript").has_errors is False

    def test_multiline_trailing_comma_is_idiomatic_and_kept(self) -> None:
        # Every Python formatter emits this. Rejecting it would throw away most real
        # multi-line suggestions.
        patch = "    total = compute(\n        items,\n        rate,\n    )"
        assert validate_suggestion(_finding(file="src/a.py", start=2, patch=patch), PY_SOURCE).accepted

    def test_valid_typescript_patch_is_accepted(self) -> None:
        finding = _finding(
            file="src/cart.ts",
            start=2,
            patch='  const rows = await db.query("select * from carts where id = $1", [userId, limit]);',
        )
        assert validate_suggestion(finding, TS_SOURCE).accepted is True

    def test_no_op_patch_is_rejected(self) -> None:
        # A suggestion identical to the current code reads as a fix and does nothing.
        identical = _finding(file="src/a.py", start=1, patch="def compute(items):")
        check = validate_suggestion(identical, PY_SOURCE)
        assert check.accepted is False and "identical" in check.reason

    def test_already_broken_file_does_not_reject_every_patch(self) -> None:
        # Compared against the original, not against zero: a file that is mid-edit must
        # not have all its suggestions blamed for a pre-existing syntax error.
        broken = "def compute(:\n    total = 0\n"
        finding = _finding(file="src/a.py", start=2, patch="    total = 1")
        assert validate_suggestion(finding, broken).accepted is True

    def test_out_of_range_line_is_rejected(self) -> None:
        finding = _finding(file="src/a.py", start=900, patch="x = 1")
        assert validate_suggestion(finding, PY_SOURCE).accepted is False

    def test_unknown_language_keeps_the_patch(self) -> None:
        # Dropping every suggestion in an unsupported language loses more than it saves.
        finding = _finding(file="Dockerfile", start=1, patch="FROM python:3.11")
        assert validate_suggestion(finding, "FROM python:3.10\n").accepted is True

    def test_finding_survives_when_its_patch_is_rejected(self) -> None:
        # The diagnosis was the valuable part; only the one-click fix is withdrawn.
        findings = [
            _finding(
                file="src/cart.ts",
                start=2,
                patch='  const rows = await db.query("...", );',
            )
        ]
        result = run_pipeline(findings, sources={"src/cart.ts": TS_SOURCE}, min_confidence=0.0)
        assert len(result.posted) == 1
        assert result.posted[0].suggested_patch is None
        assert result.report.suggestions_rejected


class TestDedup:
    def test_same_issue_from_two_passes_collapses(self) -> None:
        a = _finding(category=Category.SECURITY, pass_name="security")
        b = _finding(category=Category.CORRECTNESS, pass_name="correctness")
        result = dedupe([a, b])
        assert len(result.findings) == 1
        assert result.merged == 1

    def test_nearby_lines_are_treated_as_one_issue(self) -> None:
        a = _finding(start=10)
        b = _finding(start=12)
        assert same_issue(a, b)

    def test_distant_lines_are_separate(self) -> None:
        assert not same_issue(_finding(start=10), _finding(start=40))

    def test_different_files_are_never_merged(self) -> None:
        assert not same_issue(_finding(file="a.py"), _finding(file="b.py"))

    def test_different_problems_on_the_same_line_are_kept(self) -> None:
        # Two real defects can share a line; merging them loses one.
        a = _finding(claim="The accumulator starts at zero and never resets between batches.")
        b = _finding(claim="Interpolating the request identifier permits injection.")
        assert not same_issue(a, b)
        assert len(dedupe([a, b]).findings) == 2

    def test_survivor_is_the_most_severe(self) -> None:
        low = _finding(severity=Severity.LOW, confidence=0.9, pass_name="conventions")
        high = _finding(severity=Severity.CRITICAL, confidence=0.7, pass_name="security")
        assert dedupe([low, high]).findings[0].severity is Severity.CRITICAL

    def test_agreement_between_passes_raises_confidence_but_never_to_certainty(self) -> None:
        a = _finding(confidence=0.7, pass_name="security", category=Category.SECURITY)
        b = _finding(confidence=0.7, pass_name="correctness")
        winner = dedupe([a, b]).findings[0]
        assert 0.7 < winner.score <= 0.95

    def test_citations_and_patches_are_absorbed_from_the_losers(self) -> None:
        a = _finding(pass_name="correctness", citations=["svc/x.py:1"])
        b = _finding(pass_name="security", category=Category.SECURITY, citations=["svc/y.py:2"])
        b.suggested_patch = "    total = 0"
        winner = dedupe([a, b]).findings[0]
        assert set(winner.citations) == {"svc/x.py:1", "svc/y.py:2"}
        assert winner.suggested_patch == "    total = 0"

    def test_verbose_and_terse_statements_of_one_issue_merge(self) -> None:
        # Verbatim from a real run: three passes reported one signature change on one
        # line and all three were posted, because Jaccard scores this pair at 0.32 —
        # the longer claim inflates the union while the intersection cannot grow.
        api = _finding(
            category=Category.API_CONTRACT,
            pass_name="api_contract",
            claim="Callers now invoke compute_fee with missing required arguments 'rate' "
            "and 'currency'.",
        )
        correctness = _finding(
            pass_name="correctness",
            claim="Changing compute_fee signature removes default rate and adds required "
            "currency argument, breaking existing callers that invoke it with a single "
            "positional argument.",
        )
        jaccard, containment = claim_similarity(api.claim, correctness.claim)
        assert jaccard < 0.4  # the reason it used to slip through
        assert containment >= 0.6
        assert len(dedupe([api, correctness]).findings) == 1

    def test_containment_does_not_merge_unrelated_short_claims(self) -> None:
        # Containment is the permissive measure, so it must not swallow a distinct issue
        # just because one claim is short.
        short = _finding(claim="Unbounded retry loop.")
        other = _finding(claim="Interpolating the request identifier permits SQL injection.")
        assert not same_issue(short, other)

    def test_keywords_drop_filler(self) -> None:
        assert "accumulator" in keywords("The accumulator will not reset")
        assert "the" not in keywords("The accumulator will not reset")


class TestCalibration:
    def test_api_contract_without_citations_is_penalised_hard(self) -> None:
        # This pass exists to name call sites. One that names none did not use its context.
        finding = _finding(category=Category.API_CONTRACT, confidence=0.9, citations=[])
        calibrate(finding, CalibrationContext())
        assert finding.score < 0.9 - 0.2

    def test_verified_citations_raise_confidence(self) -> None:
        finding = _finding(category=Category.API_CONTRACT, confidence=0.6, citations=["svc/x.py:5"])
        calibrate(finding, CalibrationContext(known_locations={"svc/x.py:5"}))
        assert finding.score > 0.6

    def test_invented_citations_are_penalised(self) -> None:
        # A fabricated file:line looks exactly like a real one, which makes it the most
        # damaging output this pass can produce.
        finding = _finding(
            category=Category.API_CONTRACT, confidence=0.9, citations=["svc/ghost.py:99"]
        )
        calibrate(finding, CalibrationContext(known_locations=set()))
        assert finding.score < 0.9

    def test_hedged_language_is_penalised(self) -> None:
        finding = _finding(claim="Consider adding a bounds check here for best practice.")
        calibrate(finding, CalibrationContext())
        assert finding.score < finding.confidence

    def test_high_fan_in_raises_confidence(self) -> None:
        finding = _finding(confidence=0.6)
        calibrate(finding, CalibrationContext(fan_in={"src/a.py": 25}))
        assert finding.score > 0.6

    def test_thin_rationale_is_penalised(self) -> None:
        finding = _finding(rationale="Bad.")
        calibrate(finding, CalibrationContext())
        assert finding.score < finding.confidence

    def test_adjustment_is_bounded(self) -> None:
        # Calibration reorders the middle of the distribution; it must never be able to
        # manufacture certainty, or it becomes a second and worse model.
        finding = _finding(confidence=0.5, citations=["a.py:1", "b.py:2"], patch="x")
        calibrate(finding, CalibrationContext(fan_in={"src/a.py": 99}))
        assert finding.score <= 0.5 + 0.20

    def test_original_confidence_is_preserved_for_analysis(self) -> None:
        finding = _finding(confidence=0.8, rationale="x")
        calibrate(finding, CalibrationContext())
        assert finding.confidence == 0.8
        assert finding.adjusted_confidence != 0.8


class TestLintSubtraction:
    def _lint(self, code: str = "E501", message: str = "Line too long (120 > 100)") -> LintRun:
        return LintRun(
            findings=[LintFinding(tool="ruff", file="src/a.py", line=2, code=code, message=message)],
            tools_run=["ruff"],
        )

    def test_conventions_finding_on_a_linted_line_is_removed(self) -> None:
        finding = _finding(category=Category.CONVENTIONS, claim="This line exceeds the limit.")
        kept, removed = subtract_lint_findings([finding], self._lint())
        assert kept == [] and removed

    def test_correctness_finding_on_a_linted_line_survives(self) -> None:
        # A real bug and a style warning can share a line. Only one is worth a comment,
        # and it is not the style warning.
        finding = _finding(category=Category.CORRECTNESS)
        kept, removed = subtract_lint_findings([finding], self._lint())
        assert len(kept) == 1 and removed == []

    def test_restated_lint_message_is_removed_even_outside_conventions(self) -> None:
        lint = self._lint(code="F841", message="Local variable total is assigned but never used")
        finding = _finding(claim="Local variable total is assigned but never used.")
        kept, _ = subtract_lint_findings([finding], lint)
        assert kept == []

    def test_no_lint_output_changes_nothing(self) -> None:
        findings = [_finding()]
        kept, removed = subtract_lint_findings(findings, LintRun())
        assert kept == findings and removed == []

    def test_multiline_finding_matches_a_lint_on_any_covered_line(self) -> None:
        finding = _finding(category=Category.CONVENTIONS, start=1, end=4)
        kept, _ = subtract_lint_findings([finding], self._lint())
        assert kept == []

    def test_missing_linter_is_recorded_not_silently_ignored(self, tmp_path: Path) -> None:
        # "no lint output" and "the linter was not installed" lead to different
        # conclusions about how much a clean review means.
        run = run_linters(tmp_path, ["app.ts"])
        assert "eslint" in run.skipped

    @pytest.mark.slow
    def test_ruff_actually_runs_on_a_real_file(self, tmp_path: Path) -> None:
        (tmp_path / "bad.py").write_text("import os\nx=1\n", encoding="utf-8")
        run = run_linters(tmp_path, ["bad.py"])
        if "ruff" in run.skipped:
            pytest.skip(f"ruff unavailable: {run.skipped['ruff']}")
        assert "ruff" in run.tools_run
        assert any(f.code.startswith("F401") for f in run.findings)


class TestFunnel:
    def test_counts_every_stage(self) -> None:
        result = run_pipeline([_finding()], sources={}, min_confidence=0.0)
        assert set(result.report.counts) >= {
            "validated",
            "after_suggestion_check",
            "after_dedup",
            "after_lint_subtraction",
            "above_threshold",
            "after_suppressions",
            "posted",
        }

    def test_threshold_drops_and_explains(self) -> None:
        result = run_pipeline([_finding(confidence=0.3)], sources={}, min_confidence=0.6)
        assert result.posted == []
        assert result.report.below_threshold

    def test_budget_withholds_rather_than_deletes(self) -> None:
        # Withheld findings are disclosed in the summary; a capped review must never
        # read as a complete one.
        distinct_claims = [
            "The accumulator never resets between batches.",
            "Interpolating the identifier permits injection.",
            "Opening the handle without closing leaks descriptors.",
            "Comparing floats for equality is unstable here.",
            "The retry loop has no upper bound.",
            "Timezone-naive datetimes are compared to aware ones.",
            "The lock is released before the write completes.",
            "Truncating the payload discards the checksum.",
        ]
        findings = [
            _finding(start=2 + index * 10, claim=claim)
            for index, claim in enumerate(distinct_claims)
        ]
        result = run_pipeline(findings, sources={}, min_confidence=0.0, max_comments=5)
        assert len(result.posted) == 5
        assert len(result.withheld) == 3
        assert result.report.over_budget

    def test_similar_findings_do_not_chain_across_the_whole_file(self) -> None:
        # Regression: cluster membership was tested against ANY member, so findings three
        # lines apart chained transitively and an entire file collapsed into one comment.
        # Line 2 and line 40 are plainly different issues however similar the wording.
        findings = [
            _finding(start=line, claim="The accumulator never resets between batches.")
            for line in (2, 4, 6, 40, 42)
        ]
        result = run_pipeline(findings, sources={}, min_confidence=0.0, max_comments=10)
        posted_lines = sorted(f.start_line for f in result.posted)
        # The distant pair must survive as its own comment; adjacent ones still merge.
        assert 2 in posted_lines and 40 in posted_lines
        assert len(result.posted) < 5

    def test_budget_keeps_the_most_severe(self) -> None:
        low = _finding(start=2, severity=Severity.LOW, claim="A minor formatting nit on this line.")
        critical = _finding(
            start=40, severity=Severity.CRITICAL, claim="Remote code execution via unsafe eval."
        )
        result = run_pipeline([low, critical], sources={}, min_confidence=0.0, max_comments=1)
        assert result.posted[0].severity is Severity.CRITICAL

    def test_suppression_store_is_honoured(self) -> None:
        class Store:
            def is_suppressed(self, finding: Finding) -> str | None:
                return "muted-rule" if finding.category is Category.CONVENTIONS else None

        findings = [
            _finding(category=Category.CONVENTIONS, claim="Naming does not match the house style."),
            _finding(start=30, claim="An entirely separate accumulator defect lives here."),
        ]
        result = run_pipeline(
            findings, sources={}, suppressions=Store(), min_confidence=0.0, max_comments=10
        )
        assert len(result.posted) == 1
        assert result.report.suppressed

    def test_dedup_runs_before_thresholding(self) -> None:
        # Agreement between passes should be able to lift a finding OVER the line, which
        # only works if merging happens first.
        a = _finding(confidence=0.58, pass_name="security", category=Category.SECURITY)
        b = _finding(confidence=0.58, pass_name="correctness")
        result = run_pipeline([a, b], sources={}, min_confidence=0.6)
        assert len(result.posted) == 1

    def test_report_is_serialisable(self) -> None:
        import json

        result = run_pipeline([_finding()], sources={}, min_confidence=0.0)
        json.dumps(result.report.to_dict())
