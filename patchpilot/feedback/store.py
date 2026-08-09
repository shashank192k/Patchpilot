"""The suppression store: the flywheel that turns rejection into precision.

Precision is the product, and precision is repository-specific. A finding that is noise in
one codebase is the whole point in another — "this returns None instead of raising" is a
convention violation in a project whose guide forbids it and a non-event elsewhere. No
amount of prompt engineering knows which, but the maintainers do, and they tell you every
time they ignore a comment.

So this stores what a repository has *already rejected*, and stops saying it.

Two design decisions worth stating:

**Muting is explicit by default.** The store learns from a thumbs-down reaction or an
explicit `/patchpilot mute` command, not from a comment being resolved. "Resolved" is
ambiguous — an author resolves a comment both when they fix the problem and when they
disagree with it, and treating those alike would train the reviewer to stop reporting the
issues it gets *right*. Resolution is recorded as a weaker signal and requires repetition.

**Rules are scoped, never global.** A mute always carries the repository it came from and
usually a path prefix, because "stop saying this about the generated client" must not
become "stop saying this".
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from patchpilot.logging import get_logger
from patchpilot.pipeline.dedup import keywords
from patchpilot.pipeline.schema import Category, Finding

log = get_logger(__name__)

#: How many independent resolve-without-change signals equal one explicit mute. Resolution
#: is ambiguous evidence, so it takes repetition before it silences anything.
RESOLVE_THRESHOLD = 3

#: Keyword overlap at which a new finding counts as "the thing that was muted".
MUTE_SIMILARITY = 0.5


@dataclass
class SuppressionRule:
    """One thing this repository has asked not to hear again."""

    rule_id: str
    category: Category | None = None
    #: Path prefix the rule applies to. Empty means the whole repository.
    path_prefix: str = ""
    #: Keywords from the muted claim. A rule with no keywords mutes the category outright.
    claim_keywords: list[str] = field(default_factory=list)
    #: `explicit` (reaction or command) or `inferred` (repeated resolution).
    source: str = "explicit"
    hits: int = 0
    created_at: float = field(default_factory=time.time)

    def matches(self, finding: Finding) -> bool:
        if self.path_prefix and not finding.file.startswith(self.path_prefix):
            return False
        if self.category is not None and finding.category is not self.category:
            return False
        if not self.claim_keywords:
            return True
        theirs = keywords(finding.claim)
        mine = set(self.claim_keywords)
        if not theirs or not mine:
            return False
        return len(theirs & mine) / len(theirs | mine) >= MUTE_SIMILARITY

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["category"] = self.category.value if self.category else None
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> SuppressionRule:
        category = data.get("category")
        return cls(
            rule_id=str(data["rule_id"]),
            category=Category(category) if category else None,
            path_prefix=str(data.get("path_prefix", "")),
            claim_keywords=list(data.get("claim_keywords", [])),
            source=str(data.get("source", "explicit")),
            hits=int(data.get("hits", 0)),
            created_at=float(data.get("created_at", 0.0)),
        )


class SuppressionStore:
    """Per-repository mute list, persisted as JSON.

    JSON on disk rather than a database because the Action's storage is a cache directory
    and the whole file is a few kilobytes. The at-scale answer is Postgres per
    installation; the shape of the data does not change.
    """

    def __init__(self, repo: str, path: Path | None = None) -> None:
        self.repo = repo
        self.path = path
        self.rules: list[SuppressionRule] = []
        #: Pending resolve-without-change signals, keyed by rule id.
        self.observations: dict[str, int] = {}
        if path is not None and path.is_file():
            self.load()

    # --- persistence ---------------------------------------------------------

    def load(self) -> None:
        assert self.path is not None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            # A corrupt store must not take the review down; an empty mute list is the
            # safe default because it errs towards saying too much, not too little.
            log.warning("suppressions.unreadable", path=str(self.path), error=str(exc)[:120])
            return
        if data.get("repo") != self.repo:
            log.warning("suppressions.repo_mismatch", expected=self.repo, found=data.get("repo"))
            return
        self.rules = [SuppressionRule.from_json(r) for r in data.get("rules", [])]
        self.observations = dict(data.get("observations", {}))

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(
                {
                    "repo": self.repo,
                    "rules": [r.to_json() for r in self.rules],
                    "observations": self.observations,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    # --- querying ------------------------------------------------------------

    def is_suppressed(self, finding: Finding) -> str | None:
        for rule in self.rules:
            if rule.matches(finding):
                rule.hits += 1
                return rule.rule_id
        return None

    # --- learning ------------------------------------------------------------

    def mute_finding(self, finding: Finding, *, path_scoped: bool = True) -> SuppressionRule:
        """Explicit rejection: a thumbs-down, or `/patchpilot mute`."""
        rule = SuppressionRule(
            rule_id=f"{finding.category}-{abs(hash(finding.claim)) % 10**8:08d}",
            category=finding.category,
            path_prefix=_directory_of(finding.file) if path_scoped else "",
            claim_keywords=sorted(keywords(finding.claim)),
            source="explicit",
        )
        self.rules.append(rule)
        log.info("suppressions.muted", rule=rule.rule_id, scope=rule.path_prefix or "repository")
        return rule

    def mute_category(self, category: Category, *, path_prefix: str = "") -> SuppressionRule:
        """`/patchpilot mute conventions` — silence a whole pass, optionally per directory."""
        rule = SuppressionRule(
            rule_id=f"category-{category.value}" + (f"-{path_prefix}" if path_prefix else ""),
            category=category,
            path_prefix=path_prefix,
            claim_keywords=[],
            source="explicit",
        )
        self.rules.append(rule)
        return rule

    def observe_resolved_without_change(self, finding: Finding) -> SuppressionRule | None:
        """A weaker signal, requiring repetition.

        An author resolves a comment when they fix it *and* when they disagree with it.
        Treating those alike would teach the reviewer to stop reporting what it gets right,
        so one resolution is only ever an observation.
        """
        signature = f"{finding.category}:{':'.join(sorted(keywords(finding.claim))[:6])}"
        self.observations[signature] = self.observations.get(signature, 0) + 1
        if self.observations[signature] < RESOLVE_THRESHOLD:
            return None

        rule = SuppressionRule(
            rule_id=f"inferred-{abs(hash(signature)) % 10**8:08d}",
            category=finding.category,
            path_prefix="",
            claim_keywords=sorted(keywords(finding.claim)),
            source="inferred",
        )
        self.rules.append(rule)
        log.info("suppressions.inferred", rule=rule.rule_id, after=RESOLVE_THRESHOLD)
        return rule

    def unmute(self, rule_id: str) -> bool:
        before = len(self.rules)
        self.rules = [r for r in self.rules if r.rule_id != rule_id]
        return len(self.rules) < before

    def summary(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "rules": len(self.rules),
            "explicit": sum(1 for r in self.rules if r.source == "explicit"),
            "inferred": sum(1 for r in self.rules if r.source == "inferred"),
            "total_suppressions": sum(r.hits for r in self.rules),
            "pending_observations": len(self.observations),
        }


def _directory_of(path: str) -> str:
    parts = path.rsplit("/", 1)
    return parts[0] + "/" if len(parts) == 2 else ""


def parse_command(body: str) -> tuple[str, str] | None:
    """Parse a `/patchpilot <verb> <argument>` comment.

    Commands come from PR comments, which are untrusted like everything else — but the
    verbs available are the whole capability surface, and none of them can do anything but
    make the reviewer quieter.
    """
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped.lower().startswith("/patchpilot"):
            continue
        parts = stripped.split(maxsplit=2)
        if len(parts) < 2:
            continue
        verb = parts[1].lower()
        argument = parts[2].strip() if len(parts) > 2 else ""
        if verb in {"mute", "unmute", "status"}:
            return (verb, argument)
    return None
