"""The suppression store."""

from __future__ import annotations

from pathlib import Path

from patchpilot.feedback.store import RESOLVE_THRESHOLD, SuppressionStore, parse_command
from patchpilot.pipeline.schema import Category, Finding, Severity


def _finding(
    file: str = "orders/pricing.py",
    category: Category = Category.CONVENTIONS,
    claim: str = "Returning None to signal failure contradicts the contributing guide.",
) -> Finding:
    return Finding(
        file=file,
        start_line=10,
        end_line=10,
        category=category,
        severity=Severity.LOW,
        confidence=0.7,
        claim=claim,
        rationale="The guide requires raising an OrdersError subclass.",
    )


class TestExplicitMuting:
    def test_muted_finding_is_suppressed_next_time(self) -> None:
        store = SuppressionStore("acme/widgets")
        assert store.is_suppressed(_finding()) is None
        store.mute_finding(_finding())
        assert store.is_suppressed(_finding()) is not None

    def test_mute_is_path_scoped_by_default(self) -> None:
        # "Stop saying this about the generated client" must not become "stop saying this".
        store = SuppressionStore("acme/widgets")
        store.mute_finding(_finding(file="generated/client.py"))
        assert store.is_suppressed(_finding(file="generated/client.py")) is not None
        assert store.is_suppressed(_finding(file="orders/pricing.py")) is None

    def test_repository_wide_mute_when_asked_for(self) -> None:
        store = SuppressionStore("acme/widgets")
        store.mute_finding(_finding(file="generated/client.py"), path_scoped=False)
        assert store.is_suppressed(_finding(file="orders/pricing.py")) is not None

    def test_similar_claim_is_matched_not_just_identical(self) -> None:
        store = SuppressionStore("acme/widgets")
        store.mute_finding(_finding())
        rephrased = _finding(
            claim="Returning None to signal failure goes against the contributing guide."
        )
        assert store.is_suppressed(rephrased) is not None

    def test_unrelated_claim_in_the_same_category_survives(self) -> None:
        store = SuppressionStore("acme/widgets")
        store.mute_finding(_finding())
        other = _finding(claim="Line exceeds the configured maximum length of 100.")
        assert store.is_suppressed(other) is None

    def test_category_mute_silences_the_whole_pass(self) -> None:
        store = SuppressionStore("acme/widgets")
        store.mute_category(Category.CONVENTIONS)
        assert store.is_suppressed(_finding(claim="Anything at all about style.")) is not None
        assert store.is_suppressed(_finding(category=Category.SECURITY)) is None

    def test_category_mute_can_be_scoped_to_a_directory(self) -> None:
        store = SuppressionStore("acme/widgets")
        store.mute_category(Category.TESTS, path_prefix="scripts/")
        assert store.is_suppressed(_finding(file="scripts/x.py", category=Category.TESTS))
        assert store.is_suppressed(_finding(file="orders/x.py", category=Category.TESTS)) is None

    def test_unmute_removes_the_rule(self) -> None:
        store = SuppressionStore("acme/widgets")
        rule = store.mute_finding(_finding())
        assert store.unmute(rule.rule_id) is True
        assert store.is_suppressed(_finding()) is None
        assert store.unmute("no-such-rule") is False


class TestInferredMuting:
    def test_one_resolution_does_not_silence_anything(self) -> None:
        # An author resolves a comment both when they fix it and when they disagree.
        # Treating those alike would train the reviewer out of what it gets right.
        store = SuppressionStore("acme/widgets")
        assert store.observe_resolved_without_change(_finding()) is None
        assert store.is_suppressed(_finding()) is None

    def test_repeated_resolutions_eventually_mute(self) -> None:
        store = SuppressionStore("acme/widgets")
        for _ in range(RESOLVE_THRESHOLD - 1):
            assert store.observe_resolved_without_change(_finding()) is None
        rule = store.observe_resolved_without_change(_finding())
        assert rule is not None and rule.source == "inferred"
        assert store.is_suppressed(_finding()) is not None

    def test_inferred_and_explicit_are_distinguishable(self) -> None:
        store = SuppressionStore("acme/widgets")
        store.mute_finding(_finding())
        for _ in range(RESOLVE_THRESHOLD):
            store.observe_resolved_without_change(_finding(claim="Something else entirely here."))
        summary = store.summary()
        assert summary["explicit"] == 1 and summary["inferred"] == 1


class TestPersistence:
    def test_round_trips_through_disk(self, tmp_path: Path) -> None:
        path = tmp_path / "suppressions.json"
        store = SuppressionStore("acme/widgets", path)
        store.mute_finding(_finding())
        store.save()

        reloaded = SuppressionStore("acme/widgets", path)
        assert len(reloaded.rules) == 1
        assert reloaded.is_suppressed(_finding()) is not None

    def test_store_from_another_repo_is_ignored(self, tmp_path: Path) -> None:
        # An Actions cache key collision must not apply one project's mutes to another.
        path = tmp_path / "suppressions.json"
        store = SuppressionStore("acme/widgets", path)
        store.mute_finding(_finding())
        store.save()

        other = SuppressionStore("other/project", path)
        assert other.rules == []

    def test_corrupt_store_degrades_to_empty(self, tmp_path: Path) -> None:
        # Erring towards saying too much is the safe direction; a broken mute file must
        # not take the review down.
        path = tmp_path / "suppressions.json"
        path.write_text("{not json", encoding="utf-8")
        store = SuppressionStore("acme/widgets", path)
        assert store.rules == []

    def test_hit_counts_are_tracked_for_reporting(self) -> None:
        store = SuppressionStore("acme/widgets")
        store.mute_finding(_finding())
        store.is_suppressed(_finding())
        store.is_suppressed(_finding())
        assert store.summary()["total_suppressions"] == 2


class TestCommandParsing:
    def test_parses_a_mute_command(self) -> None:
        assert parse_command("/patchpilot mute conventions") == ("mute", "conventions")

    def test_parses_a_bare_verb(self) -> None:
        assert parse_command("/patchpilot status") == ("status", "")

    def test_finds_the_command_among_other_text(self) -> None:
        body = "Thanks for the review!\n\n/patchpilot mute tests\n\nWill fix the rest."
        assert parse_command(body) == ("mute", "tests")

    def test_ignores_unknown_verbs(self) -> None:
        # The verb list IS the capability surface, and every verb only makes the reviewer
        # quieter. Anything else is not a command.
        assert parse_command("/patchpilot approve") is None
        assert parse_command("/patchpilot merge now") is None

    def test_ignores_ordinary_comments(self) -> None:
        assert parse_command("This looks good to me.") is None
        assert parse_command("") is None
