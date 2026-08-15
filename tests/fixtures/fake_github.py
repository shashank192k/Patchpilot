"""An in-memory stand-in for the GitHub API.

Exists so the whole posting path — idempotency, minimisation, the 422 fallback, comment
rendering — is testable with no token and no network, which is what lets the CI gate run
on a fork. It models the two behaviours that actually bite in production: reviews are
all-or-nothing, and minimisation is GraphQL-only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from patchpilot.vcs.github import (
    ExistingComment,
    GitHubValidationError,
    PullRequestInfo,
    PullRequestRef,
    ReviewComment,
)


@dataclass
class FakeGitHubClient:
    #: Login this fake token acts as, mirroring GitHubClient.authenticated_login().
    login: str = "patchpilot-bot"
    #: line numbers GitHub will accept, per path. Anything else raises 422 like the real API.
    valid_lines: dict[str, set[int]] = field(default_factory=dict)
    review_comments: list[ExistingComment] = field(default_factory=list)
    issue_comments: list[ExistingComment] = field(default_factory=list)
    minimized: list[str] = field(default_factory=list)
    reviews: list[dict[str, Any]] = field(default_factory=list)
    updated_comments: list[tuple[int, str]] = field(default_factory=list)
    minimize_should_fail: bool = False
    _next_id: int = 1000

    def _allocate(self) -> int:
        self._next_id += 1
        return self._next_id

    def authenticated_login(self) -> str:
        return self.login

    # --- reads ---------------------------------------------------------------

    def list_review_comments(self, ref: PullRequestRef) -> list[ExistingComment]:
        del ref
        return list(self.review_comments)

    def list_issue_comments(self, ref: PullRequestRef) -> list[ExistingComment]:
        del ref
        return list(self.issue_comments)

    # --- writes --------------------------------------------------------------

    def create_review(
        self,
        ref: PullRequestRef,
        *,
        commit_id: str,
        body: str,
        comments: list[ReviewComment],
    ) -> dict[str, Any]:
        del ref
        # All-or-nothing, exactly like the real endpoint: one bad anchor kills the batch.
        for index, comment in enumerate(comments):
            allowed = self.valid_lines.get(comment.path)
            if allowed is None or comment.line not in allowed:
                raise GitHubValidationError(
                    "POST reviews -> 422: line must be part of the diff",
                    errors=[{"resource": "PullRequestReviewComment", "index": index}],
                )
        review_id = self._allocate()
        self.reviews.append({"id": review_id, "commit_id": commit_id, "body": body, "comments": comments})
        for comment in comments:
            self.review_comments.append(
                ExistingComment(
                    comment_id=self._allocate(),
                    node_id=f"node-{self._allocate()}",
                    path=comment.path,
                    line=comment.line,
                    body=comment.body,
                    is_minimized=False,
                    author=self.login,
                )
            )
        return {"id": review_id}

    def create_review_comment(
        self,
        ref: PullRequestRef,
        *,
        commit_id: str,
        path: str,
        line: int,
        body: str,
        start_line: int | None = None,
        side: str = "RIGHT",
    ) -> dict[str, Any]:
        del ref, commit_id, start_line, side
        allowed = self.valid_lines.get(path)
        if allowed is None or line not in allowed:
            raise GitHubValidationError("POST comments -> 422: line must be part of the diff")
        comment_id = self._allocate()
        self.review_comments.append(
            ExistingComment(
                comment_id=comment_id,
                node_id=f"node-{comment_id}",
                path=path,
                line=line,
                body=body,
                is_minimized=False,
            )
        )
        return {"id": comment_id}

    def create_issue_comment(self, ref: PullRequestRef, body: str) -> dict[str, Any]:
        del ref
        comment_id = self._allocate()
        self.issue_comments.append(
            ExistingComment(
                comment_id=comment_id,
                node_id=f"node-{comment_id}",
                path=None,
                line=None,
                body=body,
                is_minimized=False,
            )
        )
        return {"id": comment_id}

    def update_issue_comment(self, ref: PullRequestRef, comment_id: int, body: str) -> dict[str, Any]:
        del ref
        self.updated_comments.append((comment_id, body))
        for index, comment in enumerate(self.issue_comments):
            if comment.comment_id == comment_id:
                self.issue_comments[index] = ExistingComment(
                    comment_id=comment.comment_id,
                    node_id=comment.node_id,
                    path=comment.path,
                    line=comment.line,
                    body=body,
                    is_minimized=comment.is_minimized,
                )
        return {"id": comment_id}

    def minimize_comment(self, node_id: str, reason: str = "OUTDATED") -> bool:
        del reason
        if self.minimize_should_fail:
            return False
        self.minimized.append(node_id)
        for index, comment in enumerate(self.review_comments):
            if comment.node_id == node_id:
                self.review_comments[index] = ExistingComment(
                    comment_id=comment.comment_id,
                    node_id=comment.node_id,
                    path=comment.path,
                    line=comment.line,
                    body=comment.body,
                    is_minimized=True,
                )
        return True


def make_pr_info(head_sha: str = "a" * 40, *, number: int = 7) -> PullRequestInfo:
    return PullRequestInfo(
        ref=PullRequestRef(owner="acme", repo="widgets", number=number),
        head_sha=head_sha,
        base_sha="b" * 40,
        title="Add currency to fee computation",
        body="",
        draft=False,
        changed_files=1,
        additions=2,
        deletions=1,
        node_id="PR_node",
    )
