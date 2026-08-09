"""Reading the GitHub Actions environment.

A workflow can trigger on several events and only some of them carry a pull request. The
PR number in particular is *not* an environment variable — it lives in the event payload
JSON that `GITHUB_EVENT_PATH` points at, and its location inside that payload differs by
event type. Getting this wrong is the classic way an Action works locally and then reviews
the wrong PR, or none at all, in CI.

`pull_request_target` is deliberately supported and deliberately flagged: it is the only
trigger that gives a fork's PR access to repository secrets, which is exactly what makes
it both useful (the LLM key is available) and dangerous (the diff is attacker-controlled).
The reviewer's injection defences are what make it survivable, and the README says so.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from patchpilot.vcs.github import PullRequestRef, parse_repo_slug

#: Events that carry a pull request payload we can review.
PR_EVENTS = frozenset({"pull_request", "pull_request_target", "pull_request_review_comment"})


class ActionContextError(RuntimeError):
    """The workflow environment does not describe a reviewable pull request."""


@dataclass(frozen=True)
class ActionContext:
    ref: PullRequestRef
    event_name: str
    #: True when secrets were available to a fork's diff — worth stating in the log.
    privileged_fork_trigger: bool
    workspace: Path

    @property
    def is_ci(self) -> bool:
        return os.environ.get("GITHUB_ACTIONS") == "true"


def load_context(env: dict[str, str] | None = None) -> ActionContext:
    environ = dict(os.environ if env is None else env)

    slug = environ.get("GITHUB_REPOSITORY", "").strip()
    if not slug:
        raise ActionContextError("GITHUB_REPOSITORY is not set — this is not a GitHub Actions run")
    owner, repo = parse_repo_slug(slug)

    event_name = environ.get("GITHUB_EVENT_NAME", "").strip()
    number = _pr_number(environ)
    if number is None:
        raise ActionContextError(
            f"event {event_name!r} does not carry a pull request. Trigger PatchPilot on "
            "`pull_request` (or `pull_request_target` for forks)."
        )

    return ActionContext(
        ref=PullRequestRef(owner=owner, repo=repo, number=number),
        event_name=event_name,
        privileged_fork_trigger=event_name == "pull_request_target",
        workspace=Path(environ.get("GITHUB_WORKSPACE", ".")),
    )


def _pr_number(environ: dict[str, str]) -> int | None:
    """Find the PR number, trying the cheap sources before the payload.

    `PATCHPILOT_PR_NUMBER` is honoured first so the Action can be driven manually via
    `workflow_dispatch`, which is how a maintainer re-reviews a PR without pushing to it.
    """
    explicit = environ.get("PATCHPILOT_PR_NUMBER", "").strip()
    if explicit.isdigit():
        return int(explicit)

    event_path = environ.get("GITHUB_EVENT_PATH", "").strip()
    if not event_path or not Path(event_path).is_file():
        return None
    try:
        payload = json.loads(Path(event_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None

    # `pull_request.number` covers pull_request and pull_request_target.
    # `issue.number` covers issue_comment on a PR, where there is no pull_request key.
    for path in (("pull_request", "number"), ("issue", "number"), ("number",)):
        node: object = payload
        for key in path:
            if not isinstance(node, dict) or key not in node:
                node = None
                break
            node = node[key]
        if isinstance(node, int):
            return node
    return None
