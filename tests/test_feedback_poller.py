"""Reading feedback back off a pull request."""

from __future__ import annotations

from typing import ClassVar

import pytest

from patchpilot.feedback.poller import FeedbackPoller, finding_from_comment
from patchpilot.feedback.store import SuppressionStore
from patchpilot.pipeline.schema import Category, Finding, Severity
from patchpilot.vcs.github import ExistingComment, PullRequestRef
from patchpilot.vcs.poster import render_comment_body
from tests.fixtures.fake_github import FakeGitHubClient

REF = PullRequestRef(owner="acme", repo="widgets", number=7)


class ReactingClient(FakeGitHubClient):
    """Fake with reaction support."""

    reactions: ClassVar[dict[int, dict[str, int]]] = {}

    def list_reactions(self, ref: PullRequestRef, comment_id: int) -> dict[str, int]:
        del ref
        return dict(self.reactions.get(comment_id, {}))


def _finding(
    claim: str = "Returning None to signal failure contradicts the guide.",
    category: Category = Category.CONVENTIONS,
) -> Finding:
    return Finding(
        file="orders/pricing.py",
        start_line=30,
        end_line=30,
        category=category,
        severity=Severity.MEDIUM,
        confidence=0.72,
        claim=claim,
        rationale="The guide requires raising an OrdersError subclass instead.",
        pass_name="conventions",
    )


def _bot_comment(
    comment_id: int, finding: Finding, author: str = "patchpilot-bot"
) -> ExistingComment:
    return ExistingComment(
        comment_id=comment_id,
        node_id=f"node-{comment_id}",
        path=finding.file,
        line=finding.start_line,
        body=render_comment_body(finding),
        is_minimized=False,
        author=author,
    )


class TestCommentRoundTrip:
    def test_a_posted_comment_parses_back_into_a_finding(self) -> None:
        # Cheaper than persisting every finding we post, and it survives the run artifact
        # being garbage-collected by the Actions cache — which it will be.
        original = _finding()
        recovered = finding_from_comment(render_comment_body(original), original.file, 30)
        assert recovered is not None
        assert recovered.claim == original.claim
        assert recovered.category is original.category
        assert recovered.pass_name == "conventions"

    def test_round_trip_survives_every_category(self) -> None:
        for category in Category:
            original = _finding(category=category, claim="A distinctive claim to recover.")
            recovered = finding_from_comment(render_comment_body(original), "a.py", 1)
            assert recovered is not None and recovered.category is category

    def test_a_human_comment_yields_nothing(self) -> None:
        assert finding_from_comment("Looks good to me!", "a.py", 1) is None


class TestReactionPolling:
    def _poller(self) -> tuple[FeedbackPoller, ReactingClient, SuppressionStore]:
        client = ReactingClient()
        client.reactions = {}
        store = SuppressionStore("acme/widgets")
        return FeedbackPoller(client, store), client, store  # type: ignore[arg-type]

    def test_thumbs_down_mutes_the_finding(self) -> None:
        poller, client, store = self._poller()
        finding = _finding()
        client.review_comments.append(_bot_comment(1, finding))
        client.reactions = {1: {"-1": 1}}

        summary = poller.poll(REF)
        assert summary.negative == 1
        assert summary.muted
        assert store.is_suppressed(finding) is not None

    def test_thumbs_up_never_mutes(self) -> None:
        poller, client, store = self._poller()
        finding = _finding()
        client.review_comments.append(_bot_comment(1, finding))
        client.reactions = {1: {"+1": 2}}

        summary = poller.poll(REF)
        assert summary.positive == 2
        assert summary.muted == []
        assert store.is_suppressed(finding) is None

    def test_contested_comment_stays_loud(self) -> None:
        # Disagreement among reviewers is not a rejection. Being too quiet is invisible
        # and permanent; being too loud is visible and gets corrected.
        poller, client, store = self._poller()
        finding = _finding()
        client.review_comments.append(_bot_comment(1, finding))
        client.reactions = {1: {"-1": 1, "+1": 1}}

        poller.poll(REF)
        assert store.is_suppressed(finding) is None

    def test_human_comments_are_ignored(self) -> None:
        poller, client, _ = self._poller()
        client.review_comments.append(
            ExistingComment(
                comment_id=9,
                node_id="human",
                path="a.py",
                line=1,
                body="I disagree with this whole approach.",
                is_minimized=False,
            )
        )
        client.reactions = {9: {"-1": 5}}
        summary = poller.poll(REF)
        assert summary.inspected == 0 and summary.muted == []

    def test_missing_reactions_endpoint_does_not_fail_the_run(self) -> None:
        poller, client, _ = self._poller()
        client.review_comments.append(_bot_comment(1, _finding()))
        client.reactions = {}
        assert poller.poll(REF).muted == []


class TestImpersonation:
    """Found by running PatchPilot on its own source.

    The finding marker is visible in every comment PatchPilot posts, and on a public
    repository anyone can comment. Without an authorship check, an outsider could post a
    comment carrying the marker, thumbs-down their own comment, and write a rule into the
    mute store — silencing the reviewer on exactly the patch they are submitting.
    """

    def _poller(self) -> tuple[FeedbackPoller, ReactingClient, SuppressionStore]:
        client = ReactingClient()
        client.reactions = {}
        store = SuppressionStore("acme/widgets")
        return FeedbackPoller(client, store), client, store  # type: ignore[arg-type]

    def test_a_forged_bot_comment_cannot_mute(self) -> None:
        poller, client, store = self._poller()
        finding = _finding()
        # Same marker, same shape, different author.
        client.review_comments.append(_bot_comment(1, finding, author="random-outsider"))
        client.reactions = {1: {"-1": 3}}

        summary = poller.poll(REF)
        assert summary.inspected == 0
        assert summary.muted == []
        assert store.is_suppressed(finding) is None

    def test_a_genuine_bot_comment_still_mutes(self) -> None:
        poller, client, store = self._poller()
        finding = _finding()
        client.review_comments.append(_bot_comment(1, finding, author="patchpilot-bot"))
        client.reactions = {1: {"-1": 1}}

        assert poller.poll(REF).muted
        assert store.is_suppressed(finding) is not None

    def test_unattributed_comment_is_not_trusted(self) -> None:
        # Failing closed costs a feedback signal; failing open costs the mute store.
        poller, client, store = self._poller()
        finding = _finding()
        client.review_comments.append(_bot_comment(1, finding, author=""))
        client.reactions = {1: {"-1": 3}}

        assert poller.poll(REF).muted == []
        assert store.is_suppressed(finding) is None

    def test_action_bot_login_is_trusted_when_identity_is_unresolvable(self) -> None:
        # Inside an Action the installation token's /user lookup does not resolve, so the
        # default bot logins are the fallback — otherwise the loop would never learn.
        client = ReactingClient(login="")
        client.reactions = {}
        store = SuppressionStore("acme/widgets")
        poller = FeedbackPoller(client, store)  # type: ignore[arg-type]
        finding = _finding()
        client.review_comments.append(_bot_comment(1, finding, author="github-actions[bot]"))
        client.reactions = {1: {"-1": 1}}

        assert poller.poll(REF).muted
        assert store.is_suppressed(finding) is not None


class TestCommands:
    def _poller(self) -> tuple[FeedbackPoller, ReactingClient, SuppressionStore]:
        client = ReactingClient()
        client.reactions = {}
        return FeedbackPoller(client, SuppressionStore("acme/widgets")), client, SuppressionStore("x")

    def test_mute_command_silences_a_category(self) -> None:
        client = ReactingClient()
        client.reactions = {}
        store = SuppressionStore("acme/widgets")
        poller = FeedbackPoller(client, store)  # type: ignore[arg-type]
        client.create_issue_comment(REF, "/patchpilot mute conventions")

        summary = poller.poll(REF)
        assert "mute conventions" in summary.commands
        assert store.is_suppressed(_finding()) is not None

    def test_mute_command_accepts_a_path_scope(self) -> None:
        client = ReactingClient()
        client.reactions = {}
        store = SuppressionStore("acme/widgets")
        poller = FeedbackPoller(client, store)  # type: ignore[arg-type]
        client.create_issue_comment(REF, "/patchpilot mute conventions generated/")

        poller.poll(REF)
        assert store.is_suppressed(_finding()) is None  # orders/ is out of scope
        scoped = _finding()
        scoped.file = "generated/client.py"
        assert store.is_suppressed(scoped) is not None

    @pytest.mark.parametrize(
        "body",
        ["/patchpilot approve", "/patchpilot merge", "/patchpilot mute nonsense"],
    )
    def test_unsupported_commands_do_nothing(self, body: str) -> None:
        # The verb list IS the capability surface, and every verb only makes the
        # reviewer quieter.
        client = ReactingClient()
        client.reactions = {}
        store = SuppressionStore("acme/widgets")
        poller = FeedbackPoller(client, store)  # type: ignore[arg-type]
        client.create_issue_comment(REF, body)

        poller.poll(REF)
        assert store.rules == []

    def test_our_own_summary_comment_is_not_parsed_as_a_command(self) -> None:
        from patchpilot.vcs.poster import MARKER_PREFIX

        client = ReactingClient()
        client.reactions = {}
        store = SuppressionStore("acme/widgets")
        poller = FeedbackPoller(client, store)  # type: ignore[arg-type]
        client.create_issue_comment(REF, f"{MARKER_PREFIX} run=abc -->\n/patchpilot mute security")

        summary = poller.poll(REF)
        assert summary.commands == []
