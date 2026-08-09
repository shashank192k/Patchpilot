"""Anchoring, file grouping, and the orchestrator's funnel."""

from __future__ import annotations

from patchpilot.context.bundle import ContextBundle, ContextSection, Priority, assemble
from patchpilot.llm.client import LLMError, ScriptedLLM
from patchpilot.passes.library import CORRECTNESS
from patchpilot.pipeline.anchor import anchor
from patchpilot.pipeline.schema import Category, Finding, Severity
from patchpilot.review import Reviewer, group_files, render_file_diff, risk_score
from patchpilot.vcs.diff import parse_diff
from tests.fixtures.diffs import MIXED_DIFF, TWO_HUNK_DIFF


def _finding(file: str, start: int, end: int | None = None) -> Finding:
    return Finding(
        file=file,
        start_line=start,
        end_line=end if end is not None else start,
        category=Category.CORRECTNESS,
        severity=Severity.MEDIUM,
        confidence=0.7,
        claim="Something is wrong here.",
        rationale="Because of a reason.",
    )


class TestAnchoring:
    def test_keeps_a_finding_on_a_changed_line(self) -> None:
        diff = parse_diff(MIXED_DIFF)
        report = anchor([_finding("src/account.py", 11)], diff)
        assert len(report.kept) == 1

    def test_drops_a_finding_on_an_unchanged_context_line(self) -> None:
        # GitHub would accept line 12 (it is inside the hunk). PatchPilot will not:
        # commenting on code the author did not touch is how a bot gets muted.
        diff = parse_diff(MIXED_DIFF)
        report = anchor([_finding("src/account.py", 12)], diff)
        assert report.kept == []
        assert len(report.dropped_unchanged_line) == 1

    def test_drops_a_finding_outside_every_hunk(self) -> None:
        diff = parse_diff(MIXED_DIFF)
        report = anchor([_finding("src/account.py", 500)], diff)
        assert len(report.dropped_outside_hunk) == 1

    def test_drops_a_finding_in_a_file_that_is_not_in_the_diff(self) -> None:
        diff = parse_diff(MIXED_DIFF)
        report = anchor([_finding("src/nowhere.py", 1)], diff)
        assert len(report.dropped_unknown_file) == 1

    def test_drops_findings_in_skipped_files(self) -> None:
        # The lockfile IS in the diff, so `by_path` finds it; it must still be refused.
        diff = parse_diff(MIXED_DIFF)
        report = anchor([_finding("package-lock.json", 1)], diff)
        assert len(report.dropped_unknown_file) == 1

    def test_span_touching_one_changed_line_is_kept(self) -> None:
        diff = parse_diff(MIXED_DIFF)
        report = anchor([_finding("src/account.py", 12, 14)], diff)
        assert len(report.kept) == 1

    def test_start_line_outside_the_hunk_is_clamped_to_the_anchor(self) -> None:
        # GitHub rejects a start_line outside the diff even when end_line is valid, and it
        # rejects the whole review with it.
        diff = parse_diff(MIXED_DIFF)
        finding = _finding("src/account.py", 2, 11)
        report = anchor([finding], diff)
        assert len(report.kept) == 1
        assert report.kept[0].start_line == 11

    def test_findings_are_never_relocated_to_a_nearby_line(self) -> None:
        # A comment pointing at the wrong code while looking authoritative is worse than
        # no comment. Misses are dropped and counted, never nudged into place.
        diff = parse_diff(MIXED_DIFF)
        report = anchor([_finding("src/account.py", 13)], diff)
        assert report.kept == []
        assert report.counts()["unchanged_line"] == 1


class TestGrouping:
    def test_single_small_diff_is_one_group(self) -> None:
        groups = group_files(parse_diff(MIXED_DIFF), budget_tokens=20_000, max_files=40)
        assert len(groups) == 1
        assert set(groups[0].paths) == {"src/account.py", "src/renamed.py", "web/widget.tsx"}

    def test_splits_when_the_budget_is_exceeded(self) -> None:
        groups = group_files(parse_diff(MIXED_DIFF), budget_tokens=40, max_files=40)
        assert len(groups) > 1
        # every file still appears exactly once
        seen = [p for g in groups for p in g.paths]
        assert sorted(seen) == sorted({"src/account.py", "src/renamed.py", "web/widget.tsx"})

    def test_riskiest_files_come_first(self) -> None:
        # Under truncation the files that get reviewed should be the ones most likely to
        # contain the problem, not the alphabetically luckiest.
        diff = parse_diff(MIXED_DIFF)
        groups = group_files(diff, budget_tokens=40, max_files=40)
        first = groups[0].paths[0]
        assert risk_score(diff.by_path(first)) == max(  # type: ignore[arg-type]
            risk_score(f) for f in diff.reviewable
        )

    def test_file_cap_is_applied(self) -> None:
        groups = group_files(parse_diff(MIXED_DIFF), budget_tokens=20_000, max_files=1)
        assert sum(len(g.files) for g in groups) == 1

    def test_a_file_larger_than_the_budget_still_gets_a_group(self) -> None:
        groups = group_files(parse_diff(MIXED_DIFF), budget_tokens=1, max_files=40)
        assert len(groups) == 3
        assert all(len(g.files) == 1 for g in groups)

    def test_rendered_diff_carries_paths_and_line_numbers(self) -> None:
        account = parse_diff(MIXED_DIFF).by_path("src/account.py")
        assert account is not None
        text = render_file_diff(account)
        assert "+++ src/account.py" in text
        assert "  11 +        if amount >= self.balance:" in text


class TestContextBundleAssembly:
    def _sections(self) -> list[ContextSection]:
        return [
            ContextSection("SIMILAR_CODE", "s" * 4000, Priority.SIMILAR_CODE),
            ContextSection("ENCLOSING_SYMBOL", "def f():\n    return 1\n", Priority.ENCLOSING_SYMBOL),
            ContextSection("CALLERS", "caller.py:1\n" * 50, Priority.CALLERS),
        ]

    def test_priority_order_survives_a_tight_budget(self) -> None:
        bundle = assemble(self._sections(), budget_tokens=60)
        assert bundle.labels()[0] == "ENCLOSING_SYMBOL"
        assert "SIMILAR_CODE" not in bundle.labels()

    def test_dropped_sections_are_recorded_with_a_reason(self) -> None:
        bundle = assemble(self._sections(), budget_tokens=60)
        assert bundle.dropped
        assert all("budget" in reason for _, reason in bundle.dropped)

    def test_generous_budget_keeps_everything(self) -> None:
        bundle = assemble(self._sections(), budget_tokens=100_000)
        assert len(bundle.sections) == 3 and bundle.dropped == []

    def test_zero_budget_drops_all_and_says_so(self) -> None:
        bundle = assemble(self._sections(), budget_tokens=0)
        assert bundle.sections == [] and len(bundle.dropped) == 3

    def test_partially_fitting_section_is_truncated_not_discarded(self) -> None:
        sections = [ContextSection("ENCLOSING_SYMBOL", "line\n" * 400, Priority.ENCLOSING_SYMBOL)]
        bundle = assemble(sections, budget_tokens=300)
        assert len(bundle.sections) == 1
        assert "truncated" in bundle.sections[0].provenance
        assert bundle.total_tokens <= 300

    def test_debug_dict_is_serialisable(self) -> None:
        import json

        json.dumps(assemble(self._sections(), budget_tokens=500).to_debug_dict())


def _reply(findings: list[dict[str, object]]) -> dict[str, object]:
    return {"findings": findings}


class TestReviewer:
    def test_runs_the_pass_and_anchors_the_result(self) -> None:
        llm = ScriptedLLM(
            [
                (
                    lambda u: "account.py" in u,
                    _reply(
                        [
                            {
                                "file": "src/account.py",
                                "start_line": 11,
                                "end_line": 11,
                                "severity": "high",
                                "confidence": 0.9,
                                "claim": "Boundary flipped.",
                                "rationale": "An exact-balance withdrawal now fails.",
                            }
                        ]
                    ),
                ),
                (lambda u: True, _reply([])),
            ]
        )
        outcome = Reviewer(llm, [CORRECTNESS]).review(parse_diff(MIXED_DIFF))
        assert len(outcome.findings) == 1
        assert outcome.findings[0].pass_name == "correctness"
        assert outcome.funnel["validated"] == 1
        assert outcome.funnel["anchored"] == 1

    def test_off_diff_findings_are_visible_in_the_funnel(self) -> None:
        llm = ScriptedLLM(
            [
                (
                    lambda u: True,
                    _reply(
                        [
                            {
                                "file": "src/account.py",
                                "start_line": 999,
                                "end_line": 999,
                                "severity": "high",
                                "confidence": 0.9,
                                "claim": "Anchored nowhere.",
                                "rationale": "r",
                            }
                        ]
                    ),
                )
            ]
        )
        outcome = Reviewer(llm, [CORRECTNESS]).review(parse_diff(MIXED_DIFF))
        assert outcome.findings == []
        assert outcome.funnel["validated"] == 1
        assert outcome.funnel["anchored"] == 0
        assert outcome.anchor_counts["outside_hunk"] == 1

    def test_a_failing_pass_is_recorded_not_raised(self) -> None:
        llm = ScriptedLLM([(lambda u: True, LLMError("429 everywhere"))])
        outcome = Reviewer(llm, [CORRECTNESS]).review(parse_diff(MIXED_DIFF))
        assert outcome.findings == []
        assert any("429" in e for e in outcome.errors)
        assert all(not r.ok for r in outcome.pass_results)

    def test_malformed_findings_appear_in_the_raw_count_only(self) -> None:
        llm = ScriptedLLM([(lambda u: True, _reply([{"file": "src/account.py", "claim": "no lines"}]))])
        outcome = Reviewer(llm, [CORRECTNESS]).review(parse_diff(MIXED_DIFF))
        assert outcome.funnel["raw"] == 1
        assert outcome.funnel["validated"] == 0

    def test_file_cap_is_reported_never_silent(self) -> None:
        # A truncated review that looks complete is a lie about coverage.
        llm = ScriptedLLM([(lambda u: True, _reply([]))])
        outcome = Reviewer(llm, [CORRECTNESS], max_files=1).review(parse_diff(MIXED_DIFF))
        assert any("exceeded the file cap" in e for e in outcome.errors)

    def test_diff_only_arm_has_no_context(self) -> None:
        llm = ScriptedLLM([(lambda u: True, _reply([]))])
        outcome = Reviewer(llm, [CORRECTNESS]).review(parse_diff(TWO_HUNK_DIFF))
        assert outcome.context_aware is False
        assert outcome.context_debug == []

    def test_context_arm_records_a_bundle_per_group(self) -> None:
        class StubBuilder:
            def build(self, files: list[object], budget_tokens: int) -> ContextBundle:
                del files, budget_tokens
                return ContextBundle(
                    sections=[ContextSection("ENCLOSING_SYMBOL", "def f(): ...", Priority.ENCLOSING_SYMBOL)]
                )

        llm = ScriptedLLM([(lambda u: True, _reply([]))])
        reviewer = Reviewer(llm, [CORRECTNESS], context_builder=StubBuilder())  # type: ignore[arg-type]
        outcome = reviewer.review(parse_diff(TWO_HUNK_DIFF))
        assert outcome.context_aware is True
        assert outcome.context_debug[0]["sections"]

    def test_context_arm_sees_the_context_in_its_prompt(self) -> None:
        # The two arms must differ by the bundle alone — same code path, same scaffolding —
        # or the ablation measures prompt drift instead of context.
        class StubBuilder:
            def build(self, files: list[object], budget_tokens: int) -> ContextBundle:
                del files, budget_tokens
                marker = ContextSection(
                    "ENCLOSING_SYMBOL", "MARKER_SYMBOL_TEXT", Priority.ENCLOSING_SYMBOL
                )
                return ContextBundle(sections=[marker])

        llm = ScriptedLLM([(lambda u: True, _reply([]))])
        Reviewer(llm, [CORRECTNESS], context_builder=StubBuilder()).review(  # type: ignore[arg-type]
            parse_diff(TWO_HUNK_DIFF)
        )
        assert any("MARKER_SYMBOL_TEXT" in user for _, user in llm.calls)

        plain = ScriptedLLM([(lambda u: True, _reply([]))])
        Reviewer(plain, [CORRECTNESS]).review(parse_diff(TWO_HUNK_DIFF))
        assert not any("MARKER_SYMBOL_TEXT" in user for _, user in plain.calls)

    def test_requires_at_least_one_pass(self) -> None:
        import pytest

        with pytest.raises(ValueError, match="at least one pass"):
            Reviewer(ScriptedLLM([]), [])
