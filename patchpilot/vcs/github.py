"""GitHub REST + GraphQL access.

Written against httpx directly rather than PyGithub for one reason that matters: the
review-creation endpoint is all-or-nothing. If a single comment in the batch names a line
GitHub does not consider part of the diff, the whole POST returns 422 and every finding in
the review is lost. Handling that needs the raw response body — the specific comment index
GitHub objects to — which higher-level wrappers discard.

The retry posture follows the same rule as the LLM client: obey the server's own reset
header instead of guessing a backoff.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx

from patchpilot.logging import get_logger

log = get_logger(__name__)

API_ROOT = "https://api.github.com"
GRAPHQL_URL = "https://api.github.com/graphql"


class GitHubError(RuntimeError):
    pass


class GitHubValidationError(GitHubError):
    """422 — GitHub rejected the payload. Retrying the same body will not help."""

    def __init__(self, message: str, errors: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or []


@dataclass(frozen=True)
class PullRequestRef:
    owner: str
    repo: str
    number: int

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}#{self.number}"


@dataclass(frozen=True)
class PullRequestInfo:
    ref: PullRequestRef
    head_sha: str
    base_sha: str
    title: str
    body: str
    draft: bool
    changed_files: int
    additions: int
    deletions: int
    node_id: str


@dataclass(frozen=True)
class ReviewComment:
    """One inline comment, already validated against the diff."""

    path: str
    line: int
    body: str
    #: Set for a multi-line comment; must be < `line` and on the same side.
    start_line: int | None = None
    side: str = "RIGHT"

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "path": self.path,
            "line": self.line,
            "side": self.side,
            "body": self.body,
        }
        if self.start_line is not None and self.start_line < self.line:
            payload["start_line"] = self.start_line
            payload["start_side"] = self.side
        return payload


@dataclass(frozen=True)
class ExistingComment:
    comment_id: int
    node_id: str
    path: str | None
    line: int | None
    body: str
    is_minimized: bool
    #: Login of whoever wrote it. Load-bearing for the feedback loop: the finding marker
    #: is plainly visible in every comment PatchPilot posts, so on a public repository
    #: anyone can write a comment that looks like ours. Authorship is the only thing that
    #: distinguishes our own comment from an impersonation of it.
    author: str = ""


class GitHubClient:
    def __init__(self, token: str, *, timeout: float = 30.0, max_retries: int = 4) -> None:
        if not token:
            raise GitHubError(
                "no GitHub token. Inside an Action pass ${{ github.token }}; locally set "
                "GITHUB_TOKEN to a fine-grained PAT with Contents=read, Pull requests=write."
            )
        self._token = token
        self.timeout = timeout
        self.max_retries = max_retries

    # --- plumbing ------------------------------------------------------------

    def _headers(self, accept: str = "application/vnd.github+json") -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "patchpilot",
        }

    def _request(
        self,
        method: str,
        url: str,
        *,
        accept: str = "application/vnd.github+json",
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        for attempt in range(self.max_retries):
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    response = client.request(
                        method,
                        url,
                        headers=self._headers(accept),
                        json=json_body,
                        params=params,
                    )
            except httpx.RequestError as exc:
                log.warning("github.transport_error", attempt=attempt, error=str(exc))
                time.sleep(min(2**attempt, 20))
                continue

            if response.status_code < 300:
                return response

            if response.status_code == 422:
                body = _safe_json(response)
                raise GitHubValidationError(
                    f"{method} {url} -> 422: {body.get('message', response.text[:200])}",
                    errors=body.get("errors") or [],
                )

            if response.status_code in (403, 429) and _is_rate_limited(response):
                wait = _rate_limit_wait(response)
                log.warning("github.rate_limited", attempt=attempt, sleep_s=round(wait, 1))
                time.sleep(wait)
                continue

            if response.status_code in (401, 403, 404):
                raise GitHubError(f"{method} {url} -> {response.status_code}: {response.text[:300]}")

            log.warning("github.http_error", status=response.status_code, attempt=attempt)
            time.sleep(min(2**attempt, 20))

        raise GitHubError(f"{method} {url}: giving up after {self.max_retries} attempts")

    def _paginate(self, url: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page_params = dict(params or {})
        page_params.setdefault("per_page", 100)
        page = 1
        while True:
            page_params["page"] = page
            response = self._request("GET", url, params=page_params)
            batch = response.json()
            if not isinstance(batch, list) or not batch:
                break
            out.extend(batch)
            if len(batch) < int(page_params["per_page"]):
                break
            page += 1
            if page > 20:  # 2000 comments is far past any sane PR; stop rather than spin
                log.warning("github.pagination_truncated", url=url)
                break
        return out

    # --- reads ---------------------------------------------------------------

    def get_pull_request(self, ref: PullRequestRef) -> PullRequestInfo:
        url = f"{API_ROOT}/repos/{ref.owner}/{ref.repo}/pulls/{ref.number}"
        data = self._request("GET", url).json()
        return PullRequestInfo(
            ref=ref,
            head_sha=data["head"]["sha"],
            base_sha=data["base"]["sha"],
            title=data.get("title") or "",
            body=data.get("body") or "",
            draft=bool(data.get("draft")),
            changed_files=int(data.get("changed_files") or 0),
            additions=int(data.get("additions") or 0),
            deletions=int(data.get("deletions") or 0),
            node_id=data.get("node_id") or "",
        )

    def get_diff(self, ref: PullRequestRef) -> str:
        """The PR's unified diff.

        Uses the `.diff` media type rather than the file-list JSON: the JSON `patch` field
        is omitted entirely for large files, which would silently drop them from review.
        """
        url = f"{API_ROOT}/repos/{ref.owner}/{ref.repo}/pulls/{ref.number}"
        return self._request("GET", url, accept="application/vnd.github.v3.diff").text

    def get_file_content(self, ref: PullRequestRef, path: str, sha: str) -> str | None:
        """Raw file content at a revision, or `None` if it does not exist there."""
        url = f"{API_ROOT}/repos/{ref.owner}/{ref.repo}/contents/{path}"
        try:
            response = self._request("GET", url, accept="application/vnd.github.raw", params={"ref": sha})
        except GitHubError:
            return None
        return response.text

    def list_review_comments(self, ref: PullRequestRef) -> list[ExistingComment]:
        url = f"{API_ROOT}/repos/{ref.owner}/{ref.repo}/pulls/{ref.number}/comments"
        return [
            ExistingComment(
                comment_id=int(c["id"]),
                node_id=str(c.get("node_id") or ""),
                path=c.get("path"),
                line=c.get("line"),
                body=c.get("body") or "",
                is_minimized=bool(c.get("is_minimized")),
                author=str((c.get("user") or {}).get("login") or ""),
            )
            for c in self._paginate(url)
        ]

    def authenticated_login(self) -> str:
        """Who this token acts as. Empty when the identity cannot be established.

        Used to decide which comments PatchPilot may trust as its own. Inside an Action
        the token is the `github-actions[bot]` installation token, whose `/user` lookup
        does not resolve — so callers must treat an empty result as "trust nothing" and
        fall back to an explicitly configured login rather than trusting everything.
        """
        try:
            data = self._request("GET", f"{API_ROOT}/user").json()
        except GitHubError:
            return ""
        return str(data.get("login") or "")

    def list_reactions(self, ref: PullRequestRef, comment_id: int) -> dict[str, int]:
        """Reaction counts on one review comment, by content name.

        The only ground truth anyone gives us about whether a comment was worth making.
        Returns an empty dict rather than raising when reactions are unavailable — losing
        the feedback signal must not lose the run.
        """
        url = f"{API_ROOT}/repos/{ref.owner}/{ref.repo}/pulls/comments/{comment_id}/reactions"
        try:
            response = self._request("GET", url)
        except GitHubError as exc:
            log.info("github.reactions_unavailable", comment=comment_id, error=str(exc)[:120])
            return {}
        counts: dict[str, int] = {}
        for reaction in response.json():
            content = str(reaction.get("content", ""))
            if content:
                counts[content] = counts.get(content, 0) + 1
        return counts

    def list_issue_comments(self, ref: PullRequestRef) -> list[ExistingComment]:
        url = f"{API_ROOT}/repos/{ref.owner}/{ref.repo}/issues/{ref.number}/comments"
        return [
            ExistingComment(
                comment_id=int(c["id"]),
                node_id=str(c.get("node_id") or ""),
                path=None,
                line=None,
                body=c.get("body") or "",
                is_minimized=False,
                author=str((c.get("user") or {}).get("login") or ""),
            )
            for c in self._paginate(url)
        ]

    # --- writes --------------------------------------------------------------

    def create_review(
        self,
        ref: PullRequestRef,
        *,
        commit_id: str,
        body: str,
        comments: list[ReviewComment],
    ) -> dict[str, Any]:
        """Post a review.

        `event` is hard-coded to COMMENT. PatchPilot never approves and never requests
        changes: it is advice, and a bot that can block a merge is a bot that gets
        uninstalled the first time it is wrong. This is also why the findings schema has
        no approval field — there is nothing a hijacked pass could set to change it.
        """
        url = f"{API_ROOT}/repos/{ref.owner}/{ref.repo}/pulls/{ref.number}/reviews"
        payload = {
            "commit_id": commit_id,
            "body": body,
            "event": "COMMENT",
            "comments": [c.to_payload() for c in comments],
        }
        return dict(self._request("POST", url, json_body=payload).json())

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
        """Post one standalone inline comment.

        Used only as the fallback after a batched review is rejected. It is a different
        endpoint from `create_review` and, unlike that one, needs no review body — which
        is exactly what makes it usable for salvaging comments one at a time.
        """
        url = f"{API_ROOT}/repos/{ref.owner}/{ref.repo}/pulls/{ref.number}/comments"
        payload: dict[str, Any] = {
            "commit_id": commit_id,
            "path": path,
            "line": line,
            "side": side,
            "body": body,
        }
        if start_line is not None and start_line < line:
            payload["start_line"] = start_line
            payload["start_side"] = side
        return dict(self._request("POST", url, json_body=payload).json())

    def create_issue_comment(self, ref: PullRequestRef, body: str) -> dict[str, Any]:
        url = f"{API_ROOT}/repos/{ref.owner}/{ref.repo}/issues/{ref.number}/comments"
        return dict(self._request("POST", url, json_body={"body": body}).json())

    def update_issue_comment(self, ref: PullRequestRef, comment_id: int, body: str) -> dict[str, Any]:
        url = f"{API_ROOT}/repos/{ref.owner}/{ref.repo}/issues/comments/{comment_id}"
        return dict(self._request("PATCH", url, json_body={"body": body}).json())

    def minimize_comment(self, node_id: str, reason: str = "OUTDATED") -> bool:
        """Collapse a stale bot comment. REST cannot do this; GraphQL can.

        Used on re-runs after a force-push: the previous run's comments are minimised
        rather than deleted, so the conversation history stays intact but the reviewer is
        not reading advice about code that no longer exists.
        """
        query = """
        mutation($id: ID!, $reason: ReportedContentClassifiers!) {
          minimizeComment(input: {subjectId: $id, classifier: $reason}) {
            minimizedComment { isMinimized }
          }
        }
        """
        response = self._request(
            "POST",
            GRAPHQL_URL,
            json_body={"query": query, "variables": {"id": node_id, "reason": reason}},
        )
        body = response.json()
        if body.get("errors"):
            log.warning("github.minimize_failed", node_id=node_id, errors=body["errors"])
            return False
        return True


def _safe_json(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except Exception:  # a non-JSON error body is itself useful information, not a crash
        return {}
    return data if isinstance(data, dict) else {}


def _is_rate_limited(response: httpx.Response) -> bool:
    if response.headers.get("x-ratelimit-remaining") == "0":
        return True
    return "rate limit" in response.text.lower() or "secondary rate" in response.text.lower()


def _rate_limit_wait(response: httpx.Response) -> float:
    """Prefer `retry-after`, then the absolute reset timestamp, then a fixed pause."""
    retry_after = response.headers.get("retry-after")
    if retry_after:
        try:
            return max(1.0, min(float(retry_after), 120.0))
        except ValueError:
            pass
    reset = response.headers.get("x-ratelimit-reset")
    if reset:
        try:
            return max(1.0, min(float(reset) - time.time() + 1.0, 120.0))
        except ValueError:
            pass
    return 10.0


def parse_repo_slug(slug: str) -> tuple[str, str]:
    """`owner/repo` -> parts. Accepts the `GITHUB_REPOSITORY` env var verbatim."""
    parts = slug.strip().split("/")
    if len(parts) != 2 or not all(parts):
        raise ValueError(f"expected 'owner/repo', got {slug!r}")
    return parts[0], parts[1]
