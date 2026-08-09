"""Posting, idempotency and the all-or-nothing 422 fallback."""

from __future__ import annotations

from patchpilot.pipeline.schema import Category, Finding, Severity
from patchpilot.vcs.diff import parse_diff
from patchpilot.vcs.github import ExistingComment
from patchpilot.vcs.poster import (
    ReviewPoster,
    finding_key,
    render_comment_body,
    render_summary,
    run_marker,
)
from tests.fixtures.diffs import MIXED_DIFF
from tests.fixtures.fake_github import FakeGitHubClient, make_pr_info

SHA_OLD = "1" * 40
SHA_NEW = "2" * 40


def _finding(
    *,
    line: int = 11,
    start: int | None = None,
    file: str = "src/account.py",
    patch: str | None = None,
    category: Category = Category.CORRECTNESS,
    claim: str = "Boundary changed from > to >=, allowing a withdrawal that empties the account.",
) -> Finding:
    return Finding(
        file=file,
        start_line=start if start is not None else line,
        end_line=line,
        category=category,
        severity=Severity.HIGH,
        confidence=0.8,
        claim=claim,
        rationale="`amount >= self.balance` now rejects an exact-balance withdrawal.",
        suggested_patch=patch,
        pass_name="correctness",
    )


def _poster(valid: dict[str, set[int]] | None = None) -> tuple[ReviewPoster, FakeGitHubClient]:
    client = FakeGitHubClient(valid_lines=valid or {"src/account.py": {10, 11, 12, 13, 14, 15}})
    return ReviewPoster(client), client  # type: ignore[arg-type]


class TestCommentRendering:
    def test_body_carries_badge_claim_and_marker(self) -> None:
        body = render_comment_body(_finding())
        assert body.startswith("**🟠 high · correctness** —")
        assert "amount >= self.balance" in body
        assert f"<!-- patchpilot:finding key={finding_key(_finding())} -->" in body

    def test_suggestion_block_is_fenced_for_one_click_apply(self) -> None:
        body = render_comment_body(_finding(patch="        if amount > self.balance:"))
        assert "```suggestion\n        if amount > self.balance:\n```" in body

    def test_no_suggestion_block_when_fix_is_not_mechanical(self) -> None:
        assert "```suggestion" not in render_comment_body(_finding(patch=None))

    def test_citations_are_listed_and_capped(self) -> None:
        finding = _finding()
        finding.citations = [f"svc/caller_{i}.py:{i}" for i in range(8)]
        body = render_comment_body(finding)
        assert "`svc/caller_0.py:0`" in body
        assert "(+3 more)" in body  # 8 citations, 5 shown

    def test_finding_key_ignores_line_numbers(self) -> None:
        # A rebase shifts every line; keying on position would resurrect findings the
        # author already dealt with.
        assert finding_key(_finding(line=11)) == finding_key(_finding(line=91))

    def test_finding_key_separates_different_claims(self) -> None:
        assert finding_key(_finding()) != finding_key(_finding(claim="Something else entirely."))


class TestSummaryRendering:
    def test_marker_encodes_the_run_key(self) -> None:
        info = make_pr_info(SHA_NEW)
        summary = render_summary(info, [_finding()], suppressed=0)
        assert run_marker(SHA_NEW) in summary
        assert SHA_NEW[:7] in summary

    def test_empty_review_says_so_plainly(self) -> None:
        summary = render_summary(make_pr_info(SHA_NEW), [], suppressed=0)
        assert "No findings above the confidence threshold" in summary

    def test_suppressed_count_is_disclosed(self) -> None:
        # Silent truncation reads as "nothing else was found", which is a lie.
        summary = render_summary(make_pr_info(SHA_NEW), [_finding()], suppressed=4)
        assert "4 lower-confidence finding(s) were suppressed" in summary

    def test_states_it_never_approves(self) -> None:
        summary = render_summary(make_pr_info(SHA_NEW), [_finding()], suppressed=0)
        assert "never approves or blocks" in summary


class TestPosting:
    def test_posts_inline_comments_and_a_summary(self) -> None:
        poster, client = _poster()
        diff = parse_diff(MIXED_DIFF)
        outcome = poster.post(make_pr_info(SHA_NEW), diff, [_finding()])
        assert outcome.posted == 1
        assert len(client.reviews) == 1
        assert client.reviews[0]["comments"][0].line == 11
        assert client.reviews[0]["comments"][0].side == "RIGHT"

    def test_review_event_is_always_comment(self) -> None:
        # Structural: create_review hard-codes COMMENT and the schema has no approval
        # field, so there is nothing a hijacked pass could set to approve a PR.
        from patchpilot.vcs import github

        source = (github.__file__ or "")
        assert source
        with open(source, encoding="utf-8") as fh:
            text = fh.read()
        assert '"event": "COMMENT"' in text
        assert "REQUEST_CHANGES" not in text
        assert '"APPROVE"' not in text

    def test_multiline_finding_sets_start_line(self) -> None:
        poster, client = _poster()
        poster.post(make_pr_info(SHA_NEW), parse_diff(MIXED_DIFF), [_finding(start=11, line=14)])
        payload = client.reviews[0]["comments"][0].to_payload()
        assert payload["start_line"] == 11 and payload["line"] == 14
        assert payload["start_side"] == "RIGHT"

    def test_single_line_finding_omits_start_line(self) -> None:
        poster, client = _poster()
        poster.post(make_pr_info(SHA_NEW), parse_diff(MIXED_DIFF), [_finding(line=11)])
        assert "start_line" not in client.reviews[0]["comments"][0].to_payload()

    def test_finding_outside_the_diff_is_dropped_not_posted(self) -> None:
        poster, client = _poster()
        outcome = poster.post(make_pr_info(SHA_NEW), parse_diff(MIXED_DIFF), [_finding(line=900)])
        assert outcome.posted == 0
        assert any("outside the diff hunks" in r for r in outcome.rejected)
        assert client.reviews == []

    def test_finding_in_a_file_not_in_the_diff_is_dropped(self) -> None:
        poster, _ = _poster()
        outcome = poster.post(
            make_pr_info(SHA_NEW), parse_diff(MIXED_DIFF), [_finding(file="src/imaginary.py")]
        )
        assert outcome.posted == 0
        assert any("not in this diff" in r for r in outcome.rejected)

    def test_no_findings_still_posts_a_summary(self) -> None:
        poster, client = _poster()
        outcome = poster.post(make_pr_info(SHA_NEW), parse_diff(MIXED_DIFF), [])
        assert outcome.posted == 0
        assert outcome.summary_comment_id is not None
        assert "No findings" in client.issue_comments[0].body


class TestIdempotency:
    def test_rerun_at_the_same_sha_is_a_no_op(self) -> None:
        poster, client = _poster()
        info = make_pr_info(SHA_NEW)
        diff = parse_diff(MIXED_DIFF)
        poster.post(info, diff, [_finding()])
        reviews_after_first = len(client.reviews)

        outcome = poster.post(info, diff, [_finding()])
        assert outcome.skipped_unchanged is True
        assert outcome.posted == 0
        assert len(client.reviews) == reviews_after_first  # nothing duplicated

    def test_run_marker_lives_in_the_sticky_comment_not_the_review_body(self) -> None:
        # Regression. The marker used to be written into the review body, but
        # GET /issues/{n}/comments does not return review bodies — so the next run could
        # not see it, the idempotency check never fired, and every re-run duplicated the
        # whole review. It only shows up when the run has findings.
        poster, client = _poster()
        poster.post(make_pr_info(SHA_NEW), parse_diff(MIXED_DIFF), [_finding()])
        assert run_marker(SHA_NEW) not in client.reviews[0]["body"]
        assert any(run_marker(SHA_NEW) in c.body for c in client.issue_comments)

    def test_review_body_is_non_empty_and_short(self) -> None:
        # event=COMMENT requires a body, so it cannot be blank; keeping it to one line is
        # what stops a heavily-pushed PR filling up with duplicated bot essays.
        poster, client = _poster()
        poster.post(make_pr_info(SHA_NEW), parse_diff(MIXED_DIFF), [_finding()])
        body = client.reviews[0]["body"]
        assert body.strip()
        assert len(body.splitlines()) == 1

    def test_force_overrides_the_no_op(self) -> None:
        poster, client = _poster()
        info = make_pr_info(SHA_NEW)
        diff = parse_diff(MIXED_DIFF)
        poster.post(info, diff, [_finding()])
        outcome = poster.post(info, diff, [_finding()], force=True)
        assert outcome.skipped_unchanged is False
        assert len(client.reviews) == 2

    def test_new_sha_supersedes_and_minimizes_the_previous_run(self) -> None:
        poster, client = _poster()
        diff = parse_diff(MIXED_DIFF)
        poster.post(make_pr_info(SHA_OLD), diff, [_finding()])
        assert client.minimized == []

        outcome = poster.post(make_pr_info(SHA_NEW), diff, [_finding()])
        assert outcome.skipped_unchanged is False
        assert outcome.minimized == 1  # the previous run's inline comment was collapsed
        assert client.review_comments[0].is_minimized is True

    def test_summary_is_updated_in_place_not_duplicated(self) -> None:
        poster, client = _poster()
        diff = parse_diff(MIXED_DIFF)
        poster.post(make_pr_info(SHA_OLD), diff, [_finding()])
        poster.post(make_pr_info(SHA_NEW), diff, [_finding()])
        assert len(client.issue_comments) == 1
        assert run_marker(SHA_NEW) in client.issue_comments[0].body

    def test_human_comments_are_never_minimized(self) -> None:
        poster, client = _poster()
        client.review_comments.append(
            ExistingComment(
                comment_id=1,
                node_id="human-node",
                path="src/account.py",
                line=11,
                body="I actually meant to do this.",
                is_minimized=False,
            )
        )
        poster.post(make_pr_info(SHA_NEW), parse_diff(MIXED_DIFF), [_finding()])
        assert "human-node" not in client.minimized

    def test_minimize_failure_does_not_abort_the_run(self) -> None:
        poster, client = _poster()
        diff = parse_diff(MIXED_DIFF)
        poster.post(make_pr_info(SHA_OLD), diff, [_finding()])
        client.minimize_should_fail = True
        outcome = poster.post(make_pr_info(SHA_NEW), diff, [_finding()])
        assert outcome.minimized == 0
        assert outcome.posted == 1  # the new review still went out


class TestAllOrNothingFallback:
    def test_one_bad_anchor_does_not_lose_the_whole_review(self) -> None:
        # GitHub rejects the entire review if any single comment is off-diff. Without the
        # fallback, one bad line number costs every finding in the run.
        client = FakeGitHubClient(valid_lines={"src/account.py": {11}})
        poster = ReviewPoster(client)  # type: ignore[arg-type]
        diff = parse_diff(MIXED_DIFF)

        good = _finding(line=11)
        # 14 is inside the diff hunk, so the poster's own validation passes it through,
        # but this fake repo rejects it — simulating any upstream anchoring bug.
        bad = _finding(line=14, claim="Second finding on a line GitHub will refuse.")

        outcome = poster.post(make_pr_info(SHA_NEW), diff, [good, bad])
        assert outcome.fell_back_to_individual is True
        assert outcome.posted == 1
        assert len(outcome.rejected) == 1

    def test_summary_is_still_written_after_a_fallback(self) -> None:
        client = FakeGitHubClient(valid_lines={"src/account.py": set()})
        poster = ReviewPoster(client)  # type: ignore[arg-type]
        outcome = poster.post(make_pr_info(SHA_NEW), parse_diff(MIXED_DIFF), [_finding(line=11)])
        assert outcome.posted == 0
        assert outcome.summary_comment_id is not None
        assert run_marker(SHA_NEW) in client.issue_comments[0].body
