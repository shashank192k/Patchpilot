"""Reading reviewer feedback back off the pull request.

This is what closes the loop. A comment is posted, a human reacts to it, and that reaction
is the only ground truth anyone will ever give us about whether the comment was worth
making. Everything else in this project is a proxy for it.

What counts as a signal, and what does not:

- **👎 on a bot comment** is an explicit rejection. It mutes.
- **`/patchpilot mute ...`** is an explicit instruction. It mutes.
- **👍** is explicit approval. Recorded, never used to mute.
- **A resolved conversation** is *ambiguous* — an author resolves a thread both when they
  fix the problem and when they disagree with it — so it is only ever an observation, and
  needs repetition before it silences anything.

The asymmetry is deliberate. Being too quiet is invisible and permanent; being too loud is
visible and gets corrected. So the loop is biased towards staying loud.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from patchpilot.feedback.store import SuppressionStore, parse_command
from patchpilot.logging import get_logger
from patchpilot.pipeline.schema import Category, Finding, Severity
from patchpilot.vcs.github import GitHubClient, PullRequestRef
from patchpilot.vcs.poster import MARKER_PREFIX

log = get_logger(__name__)

_FINDING_MARKER = re.compile(r"<!-- patchpilot:finding key=([0-9a-f]{8,64}) -->")
#: The comment body carries which pass produced it, so a reaction can be attributed.
_PASS_LINE = re.compile(r"PatchPilot · (\w+) pass · confidence ([0-9.]+)")
_HEADER = re.compile(r"\*\*.+? · (.+?)\*\* — (.+)")

NEGATIVE_REACTIONS = frozenset({"-1", "confused"})
POSITIVE_REACTIONS = frozenset({"+1", "heart", "hooray", "rocket"})

_LABEL_TO_CATEGORY = {
    "correctness": Category.CORRECTNESS,
    "security": Category.SECURITY,
    "API contract": Category.API_CONTRACT,
    "tests": Category.TESTS,
    "conventions": Category.CONVENTIONS,
}


@dataclass
class FeedbackSummary:
    inspected: int = 0
    negative: int = 0
    positive: int = 0
    muted: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    observations: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "comments_inspected": self.inspected,
            "negative_reactions": self.negative,
            "positive_reactions": self.positive,
            "rules_added": self.muted,
            "commands_handled": self.commands,
            "ambiguous_observations": self.observations,
        }


def finding_from_comment(body: str, path: str, line: int) -> Finding | None:
    """Reconstruct enough of a finding from its posted comment to key a mute on it.

    The alternative would be persisting every finding we ever post, keyed by comment id.
    Parsing the comment back is cheaper and — more importantly — survives the run
    artifact being garbage-collected by the Actions cache, which it will be.
    """
    header = _HEADER.search(body)
    if header is None:
        return None
    label, claim = header.group(1).strip(), header.group(2).strip()
    category = _LABEL_TO_CATEGORY.get(label)
    if category is None:
        return None

    pass_match = _PASS_LINE.search(body)
    try:
        return Finding(
            file=path,
            start_line=max(1, line),
            end_line=max(1, line),
            category=category,
            # Severity plays no part in matching a mute, so it is not worth parsing back.
            severity=Severity.LOW,
            confidence=float(pass_match.group(2)) if pass_match else 0.5,
            claim=claim,
            rationale="reconstructed from a posted comment",
            pass_name=pass_match.group(1) if pass_match else "",
        )
    except Exception:  # a malformed comment is not worth failing a run over
        return None


#: Logins whose comments may be treated as PatchPilot's own when the token's identity
#: cannot be resolved (which is the normal case for an Action installation token).
DEFAULT_BOT_LOGINS = frozenset({"github-actions[bot]", "github-actions"})


class FeedbackPoller:
    """Turns reactions on PatchPilot's own comments into suppression rules.

    **Only its own comments.** The finding marker is plainly visible in every comment it
    posts, and on a public repository anyone at all can leave a comment — so without an
    authorship check an outsider could post a comment carrying the marker, react to it
    themselves, and write a rule into the mute store. The damage is bounded (every rule
    only makes the reviewer quieter, never louder or more permissive) but silencing a
    reviewer is precisely what an attacker submitting a malicious patch would want.

    This was found by running PatchPilot on its own source.
    """

    def __init__(
        self,
        client: GitHubClient,
        store: SuppressionStore,
        *,
        bot_logins: frozenset[str] | None = None,
    ) -> None:
        self.client = client
        self.store = store
        resolved = client.authenticated_login()
        self.trusted_logins = (
            bot_logins if bot_logins is not None else DEFAULT_BOT_LOGINS | ({resolved} if resolved else set())
        )

    def _is_ours(self, comment: Any) -> bool:
        author = getattr(comment, "author", "") or ""
        if not author:
            # An unattributed comment cannot be verified, so it is not trusted. Failing
            # closed here costs a feedback signal; failing open costs the mute store.
            return False
        return author in self.trusted_logins

    def poll(self, ref: PullRequestRef) -> FeedbackSummary:
        summary = FeedbackSummary()

        for comment in self.client.list_review_comments(ref):
            if not _FINDING_MARKER.search(comment.body):
                continue  # not ours
            if not self._is_ours(comment):
                # Carries our marker but was written by someone else: an impersonation.
                log.warning(
                    "feedback.impersonated_comment",
                    comment=comment.comment_id,
                    author=comment.author or "(unknown)",
                )
                continue
            summary.inspected += 1

            reactions = self._reactions(ref, comment.comment_id)
            negative = sum(reactions.get(name, 0) for name in NEGATIVE_REACTIONS)
            positive = sum(reactions.get(name, 0) for name in POSITIVE_REACTIONS)
            summary.negative += negative
            summary.positive += positive

            if negative == 0:
                continue
            if positive >= negative:
                # Disagreement among reviewers is not a rejection. Leave it loud.
                log.info("feedback.contested", comment=comment.comment_id)
                continue

            finding = finding_from_comment(comment.body, comment.path or "", comment.line or 1)
            if finding is None:
                continue
            rule = self.store.mute_finding(finding)
            summary.muted.append(rule.rule_id)

        for comment in self.client.list_issue_comments(ref):
            if MARKER_PREFIX in comment.body:
                continue  # our own summary comment
            command = parse_command(comment.body)
            if command is None:
                continue
            verb, argument = command
            summary.commands.append(f"{verb} {argument}".strip())
            if verb == "mute" and argument:
                self._apply_mute(argument, summary)
            elif verb == "unmute" and argument:
                self.store.unmute(argument)

        self.store.save()
        return summary

    def _apply_mute(self, argument: str, summary: FeedbackSummary) -> None:
        """`/patchpilot mute conventions` or `/patchpilot mute conventions src/generated/`."""
        parts = argument.split(maxsplit=1)
        name = parts[0].strip().lower()
        prefix = parts[1].strip() if len(parts) > 1 else ""
        try:
            category = Category(name)
        except ValueError:
            log.info("feedback.unknown_mute_target", target=name)
            return
        rule = self.store.mute_category(category, path_prefix=prefix)
        summary.muted.append(rule.rule_id)

    def _reactions(self, ref: PullRequestRef, comment_id: int) -> dict[str, int]:
        return self.client.list_reactions(ref, comment_id)
