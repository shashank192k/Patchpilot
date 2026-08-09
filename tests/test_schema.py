"""The findings contract, including its role as a security control."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from patchpilot.pipeline.schema import (
    Category,
    Finding,
    PassResult,
    Severity,
    parse_findings,
    sanitise_text,
)


def _raw(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "file": "src/a.py",
        "start_line": 10,
        "end_line": 10,
        "category": "correctness",
        "severity": "high",
        "confidence": 0.8,
        "claim": "Off-by-one on the loop bound.",
        "rationale": "The last element is never visited.",
    }
    base.update(overrides)
    return base


class TestCapabilityRestriction:
    def test_no_field_can_approve_or_merge(self) -> None:
        # THE structural injection defence: a fully hijacked pass has no field to set that
        # would approve, merge, close or execute anything. Everything else is defence in
        # depth on top of this.
        forbidden = {"approve", "approved", "event", "merge", "close", "block", "command", "run"}
        assert forbidden.isdisjoint(Finding.model_fields)

    def test_unknown_fields_from_the_model_are_ignored(self) -> None:
        finding = Finding.model_validate(_raw(approve=True, event="APPROVE", shell="rm -rf /"))
        assert not hasattr(finding, "approve")
        assert not hasattr(finding, "event")


class TestSanitisation:
    def test_strips_zero_width_and_bidi_characters(self) -> None:
        # Trojan Source: these render as nothing but can reverse how text reads versus
        # what it does, which matters when the text is one click from being merged.
        dirty = "Fix the​ bound‮ check⁦ here﻿"
        assert sanitise_text(dirty, 300) == "Fix the bound check here"

    def test_strips_control_characters(self) -> None:
        assert sanitise_text("a\x00b\x07c", 300) == "abc"

    def test_truncates_long_claims_with_an_ellipsis(self) -> None:
        out = sanitise_text("x" * 500, 300)
        assert len(out) == 300 and out.endswith("…")

    def test_empty_claim_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="empty after sanitisation"):
            Finding.model_validate(_raw(claim="​​"))

    def test_patch_keeps_indentation_and_typography_byte_for_byte(self) -> None:
        # A suggestion is code. Normalising its quotes or whitespace would produce a
        # patch that does not apply, or applies and breaks the build.
        patch = "    if x >= 0:\n        return '—'\n"
        finding = Finding.model_validate(_raw(suggested_patch=patch))
        assert finding.suggested_patch == patch

    def test_oversized_patch_is_dropped_rather_than_truncated(self) -> None:
        # Half a patch is not a patch; offering one would be actively harmful.
        finding = Finding.model_validate(_raw(suggested_patch="x" * 5000))
        assert finding.suggested_patch is None


class TestPathValidation:
    def test_normalises_windows_separators(self) -> None:
        assert Finding.model_validate(_raw(file="src\\a.py")).file == "src/a.py"

    def test_strips_leading_dot_slash(self) -> None:
        assert Finding.model_validate(_raw(file="./src/a.py")).file == "src/a.py"

    @pytest.mark.parametrize(
        "path",
        [
            "../../etc/passwd",
            "src/../../secrets.env",
            "/etc/passwd",
            "./../escaped.py",
            "",
        ],
    )
    def test_rejects_paths_that_escape_the_repo(self, path: str) -> None:
        # Regression: this used to strip the prefix with `lstrip("./")`, which removes a
        # character SET rather than a prefix — so "../../etc/passwd" became "etc/passwd"
        # and sailed past the traversal check as an ordinary relative path.
        with pytest.raises(ValidationError, match="unusable file path"):
            Finding.model_validate(_raw(file=path))

    def test_dotdot_inside_a_name_is_fine(self) -> None:
        assert Finding.model_validate(_raw(file="src/weird..name.py")).file == "src/weird..name.py"


class TestSpanValidation:
    def test_rejects_inverted_span(self) -> None:
        with pytest.raises(ValidationError, match="precedes start_line"):
            Finding.model_validate(_raw(start_line=20, end_line=10))

    def test_rejects_zero_and_negative_lines(self) -> None:
        with pytest.raises(ValidationError):
            Finding.model_validate(_raw(start_line=0, end_line=0))

    def test_rejects_out_of_range_confidence(self) -> None:
        with pytest.raises(ValidationError):
            Finding.model_validate(_raw(confidence=1.5))


class TestRanking:
    def test_severity_dominates_confidence(self) -> None:
        critical_unsure = Finding.model_validate(_raw(severity="critical", confidence=0.5))
        low_certain = Finding.model_validate(_raw(severity="low", confidence=0.99))
        assert critical_unsure.rank_key() > low_certain.rank_key()

    def test_adjusted_confidence_wins_when_set(self) -> None:
        finding = Finding.model_validate(_raw(confidence=0.9))
        assert finding.score == 0.9
        finding.adjusted_confidence = 0.4
        assert finding.score == 0.4

    def test_severity_rank_ordering(self) -> None:
        ranks = [Severity(s).rank for s in ("low", "medium", "high", "critical")]
        assert ranks == sorted(ranks)


class TestParseFindings:
    def test_accepts_alternate_container_keys(self) -> None:
        for key in ("findings", "issues", "comments", "results"):
            found, reasons = parse_findings(
                {key: [_raw()]}, "correctness", default_category=Category.CORRECTNESS
            )
            assert len(found) == 1 and reasons == []

    def test_empty_result_is_not_an_error(self) -> None:
        # The most common correct answer. It must not look like a failure.
        found, reasons = parse_findings({}, "correctness", default_category=Category.CORRECTNESS)
        assert found == [] and reasons == []

    def test_defaults_are_filled_for_terse_models(self) -> None:
        found, _ = parse_findings(
            {"findings": [{"file": "a.py", "start_line": 3, "claim": "x", "rationale": "y"}]},
            "correctness",
            default_category=Category.SECURITY,
        )
        assert found[0].end_line == 3
        assert found[0].category is Category.SECURITY
        assert found[0].severity is Severity.MEDIUM

    def test_bad_entries_are_dropped_and_counted_not_repaired(self) -> None:
        # A finding with a mangled line number posts a comment on the wrong code, which is
        # strictly worse than posting nothing.
        payload = {"findings": [_raw(), _raw(start_line=-5), "not an object", _raw(file="../x")]}
        found, reasons = parse_findings(payload, "correctness", default_category=Category.CORRECTNESS)
        assert len(found) == 1
        assert len(reasons) == 3

    def test_provenance_is_stamped_by_the_runner_not_the_model(self) -> None:
        found, _ = parse_findings(
            {"findings": [_raw(pass_name="security")]},
            "correctness",
            default_category=Category.CORRECTNESS,
        )
        assert found[0].pass_name == "correctness"


class TestPassResult:
    def test_ok_reflects_error_state(self) -> None:
        assert PassResult(pass_name="p").ok is True
        assert PassResult(pass_name="p", error="429").ok is False
