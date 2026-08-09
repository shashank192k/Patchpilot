"""Turning findings into a posted GitHub review, idempotently.

The idempotency contract is: **one review per (pull request, head SHA)**. A workflow can
re-run for many reasons that have nothing to do with new code — a flaky job retried, a
label added, someone clicking "Re-run all jobs" — and a bot that duplicates its comments
each time is a bot that gets muted before it is ever wrong. So the run key is written into
the summary comment as an HTML marker, and a re-run at the same SHA is a no-op.

When the SHA *does* change (a force-push or a new commit), the previous run's inline
comments are minimised rather than deleted. Deleting rewrites history and loses any human
replies underneath; minimising collapses advice about code that no longer exists while
leaving the conversation intact.

The other thing this module exists to handle: `POST /pulls/{n}/reviews` is all-or-nothing.
One comment anchored to a line GitHub does not consider part of the diff fails the entire
review with a 422 and loses every other finding with it. The batch is therefore
pre-validated, and on a 422 it degrades to posting comments individually so one bad anchor
costs one finding instead of the whole review.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from patchpilot.logging import get_logger
from patchpilot.pipeline.schema import Category, Finding, Severity
from patchpilot.vcs.diff import PullRequestDiff
from patchpilot.vcs.github import (
    GitHubClient,
    GitHubValidationError,
    PullRequestInfo,
    ReviewComment,
)

log = get_logger(__name__)

MARKER_PREFIX = "<!-- patchpilot:v1"
_RUN_MARKER = re.compile(r"<!-- patchpilot:v1 run=([0-9a-f]{7,40}) -->")
_FINDING_MARKER = re.compile(r"<!-- patchpilot:finding key=([0-9a-f]{8,64}) -->")

_SEVERITY_BADGE = {
    Severity.CRITICAL: "🔴 critical",
    Severity.HIGH: "🟠 high",
    Severity.MEDIUM: "🟡 medium",
    Severity.LOW: "⚪ low",
}

_CATEGORY_LABEL = {
    Category.CORRECTNESS: "correctness",
    Category.SECURITY: "security",
    Category.API_CONTRACT: "API contract",
    Category.TESTS: "tests",
    Category.CONVENTIONS: "conventions",
}


def run_marker(head_sha: str) -> str:
    return f"{MARKER_PREFIX} run={head_sha} -->"


def finding_key(finding: Finding) -> str:
    """Stable identity for a finding across runs.

    Deliberately excludes line numbers: the same issue shifts line as a branch is rebased,
    and keying on position would resurrect a finding the author already dismissed. Keyed
    on file, category and the claim text instead.
    """
    raw = f"{finding.file}|{finding.category}|{finding.claim}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclass
class PostOutcome:
    posted: int = 0
    skipped_unchanged: bool = False
    minimized: int = 0
    rejected: list[str] = field(default_factory=list)
    summary_comment_id: int | None = None
    review_id: int | None = None
    fell_back_to_individual: bool = False


def render_comment_body(finding: Finding, *, include_marker: bool = True) -> str:
    """One inline comment.

    Layout is deliberately terse. A reviewer reads this in a narrow gutter next to the
    code, and the failure mode of AI review comments is not being wrong — it is being long.
    """
    badge = _SEVERITY_BADGE[finding.severity]
    label = _CATEGORY_LABEL[finding.category]
    parts = [f"**{badge} · {label}** — {finding.claim}"]

    if finding.rationale:
        parts.append("")
        parts.append(finding.rationale)

    if finding.citations:
        parts.append("")
        shown = finding.citations[:5]
        more = len(finding.citations) - len(shown)
        cited = ", ".join(f"`{c}`" for c in shown)
        parts.append(f"Affects: {cited}" + (f" (+{more} more)" if more > 0 else ""))

    if finding.suggested_patch is not None:
        parts.append("")
        parts.append("```suggestion")
        parts.append(finding.suggested_patch.rstrip("\n"))
        parts.append("```")

    parts.append("")
    parts.append(f"<sub>PatchPilot · {finding.pass_name} pass · confidence {finding.score:.2f}</sub>")
    if include_marker:
        parts.append(f"<!-- patchpilot:finding key={finding_key(finding)} -->")
    return "\n".join(parts)


def _review_body(info: PullRequestInfo, comment_count: int) -> str:
    """The review's own body: one line.

    `event: COMMENT` requires a non-empty body, so this cannot be blank — but the detail
    belongs in the sticky summary comment, which is editable across runs. Keeping this
    short is what stops a heavily-pushed PR from filling with duplicated bot essays.
    """
    noun = "comment" if comment_count == 1 else "comments"
    return f"PatchPilot reviewed `{info.head_sha[:7]}` — {comment_count} inline {noun}."


def render_summary(
    info: PullRequestInfo,
    findings: list[Finding],
    *,
    suppressed: int,
    stats: dict[str, Any] | None = None,
) -> str:
    """The single summary comment: what was reviewed, what was found, what it cost."""
    lines = [run_marker(info.head_sha), "## PatchPilot review", ""]

    if not findings:
        lines.append("No findings above the confidence threshold on this diff.")
    else:
        by_category: dict[Category, int] = {}
        for f in findings:
            by_category[f.category] = by_category.get(f.category, 0) + 1
        breakdown = ", ".join(
            f"{count} {_CATEGORY_LABEL[cat]}" for cat, count in sorted(by_category.items())
        )
        noun = "comment" if len(findings) == 1 else "comments"
        lines.append(f"Posted **{len(findings)} {noun}** — {breakdown}.")

    if suppressed:
        lines.append("")
        lines.append(
            f"_{suppressed} lower-confidence finding(s) were suppressed to keep the comment "
            "budget. See the run artifact for the full funnel._"
        )

    if stats:
        lines.append("")
        lines.append("<details><summary>Run details</summary>")
        lines.append("")
        lines.append("| | |")
        lines.append("|---|---|")
        for key, value in stats.items():
            lines.append(f"| {key} | {value} |")
        lines.append("")
        lines.append("</details>")

    lines.append("")
    lines.append(
        "<sub>PatchPilot comments, it never approves or blocks. "
        f"Reviewed `{info.head_sha[:7]}`.</sub>"
    )
    return "\n".join(lines)


class ReviewPoster:
    def __init__(self, client: GitHubClient) -> None:
        self.client = client

    def post(
        self,
        info: PullRequestInfo,
        diff: PullRequestDiff,
        findings: list[Finding],
        *,
        suppressed: int = 0,
        stats: dict[str, Any] | None = None,
        force: bool = False,
    ) -> PostOutcome:
        outcome = PostOutcome()

        existing_summary = self._find_summary(info)
        if existing_summary is not None and not force:
            marker = _RUN_MARKER.search(existing_summary.body)
            if marker and marker.group(1) == info.head_sha:
                log.info("poster.already_reviewed", pr=info.ref.slug, sha=info.head_sha[:7])
                outcome.skipped_unchanged = True
                outcome.summary_comment_id = existing_summary.comment_id
                return outcome

        # The head SHA moved (or force was passed): collapse the previous run's advice
        # before adding new advice, so the PR never shows two generations at once.
        outcome.minimized = self._minimize_previous(info)

        comments = self._to_comments(diff, findings, outcome)

        if comments:
            try:
                review = self.client.create_review(
                    info.ref,
                    commit_id=info.head_sha,
                    body=_review_body(info, len(comments)),
                    comments=comments,
                )
                outcome.review_id = int(review.get("id") or 0) or None
                outcome.posted = len(comments)
            except GitHubValidationError as exc:
                log.warning("poster.batch_rejected", pr=info.ref.slug, errors=exc.errors[:3])
                outcome.fell_back_to_individual = True
                outcome.posted = self._post_individually(info, comments, outcome)

        # The summary is a *sticky issue comment*, edited in place on every run — never the
        # review body. Two reasons, and the second one is load-bearing: a PR that has been
        # pushed to six times should show one current summary rather than six stale ones,
        # and `GET /issues/{n}/comments` does not return review bodies, so a marker written
        # there would be invisible to the next run and idempotency would silently fail.
        self._upsert_summary(
            info,
            render_summary(info, findings, suppressed=suppressed, stats=stats),
            existing_summary,
            outcome,
        )
        return outcome

    # --- internals -----------------------------------------------------------

    def _find_summary(self, info: PullRequestInfo) -> Any:
        for comment in self.client.list_issue_comments(info.ref):
            if MARKER_PREFIX in comment.body:
                return comment
        return None

    def _minimize_previous(self, info: PullRequestInfo) -> int:
        minimized = 0
        for comment in self.client.list_review_comments(info.ref):
            if comment.is_minimized or not _FINDING_MARKER.search(comment.body):
                continue
            if comment.node_id and self.client.minimize_comment(comment.node_id):
                minimized += 1
        return minimized

    def _to_comments(
        self, diff: PullRequestDiff, findings: list[Finding], outcome: PostOutcome
    ) -> list[ReviewComment]:
        """Build the batch, dropping anything GitHub would reject.

        This is the last line of defence. The pipeline already filters to changed lines;
        checking again here means a bug upstream costs one finding rather than the review.
        """
        comments: list[ReviewComment] = []
        for finding in findings:
            file_diff = diff.by_path(finding.file)
            if file_diff is None:
                outcome.rejected.append(f"{finding.file}: not in this diff")
                continue
            commentable = file_diff.commentable_line_numbers
            if finding.end_line not in commentable:
                outcome.rejected.append(f"{finding.file}:{finding.end_line}: outside the diff hunks")
                continue

            start = finding.start_line if finding.start_line in commentable else None
            if start is not None and start >= finding.end_line:
                start = None
            comments.append(
                ReviewComment(
                    path=finding.file,
                    line=finding.end_line,
                    start_line=start,
                    body=render_comment_body(finding),
                )
            )
        return comments

    def _post_individually(
        self, info: PullRequestInfo, comments: list[ReviewComment], outcome: PostOutcome
    ) -> int:
        """Salvage what the batch could not deliver.

        Uses the standalone review-comment endpoint rather than one review per comment:
        N reviews would be N notification events for what is conceptually one review.
        """
        posted = 0
        for comment in comments:
            try:
                self.client.create_review_comment(
                    info.ref,
                    commit_id=info.head_sha,
                    path=comment.path,
                    line=comment.line,
                    start_line=comment.start_line,
                    side=comment.side,
                    body=comment.body,
                )
                posted += 1
            except GitHubValidationError as exc:
                outcome.rejected.append(f"{comment.path}:{comment.line}: {exc}")
        return posted

    def _upsert_summary(
        self,
        info: PullRequestInfo,
        body: str,
        existing: Any,
        outcome: PostOutcome,
    ) -> None:
        if existing is not None:
            self.client.update_issue_comment(info.ref, existing.comment_id, body)
            outcome.summary_comment_id = existing.comment_id
        else:
            created = self.client.create_issue_comment(info.ref, body)
            outcome.summary_comment_id = int(created.get("id") or 0) or None
