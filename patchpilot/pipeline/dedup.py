"""Cross-pass deduplication.

Five passes read the same diff, and real defects are rarely confined to one category. A
line that interpolates a request parameter into SQL is a security finding, a correctness
finding, and arguably a conventions finding — three comments on one line, which reads to
the author as a bot that cannot count.

Clustering is on *location plus overlap of claim*, not on category, because the same issue
described by two passes is one issue. The survivor of a cluster is chosen by severity then
confidence, and the categories of the merged findings are recorded so the comment can say
"security · correctness" instead of pretending the other passes never spoke.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from patchpilot.pipeline.schema import Category, Finding

#: Findings within this many lines of each other are candidates for the same cluster.
#: Three lines rather than exact-match because passes disagree about whether a defect
#: lives on the condition, the body, or the line that assigns the value it reads.
LINE_TOLERANCE = 3

#: Jaccard overlap of claim keywords above which two findings are the same issue.
CLAIM_OVERLAP = 0.4

#: Containment threshold: the fraction of the SHORTER claim's keywords found in the longer.
#:
#: Jaccard alone is not enough, and a real run showed exactly why. Three passes reported
#: the same signature change on the same line:
#:
#:   api_contract  "Callers now invoke compute_fee with missing required arguments
#:                  'rate' and 'currency'."
#:   correctness   "Changing compute_fee signature removes default rate and adds required
#:                  currency argument, breaking existing callers that invoke it with a
#:                  single positional argument."
#:
#: Jaccard scores that pair at 0.32 — below threshold — purely because the second claim is
#: twice as long, so the union balloons while the intersection cannot. Containment scores
#: it 0.75, which is the right answer: one claim is essentially a subset of the other.
#: The threshold is higher than Jaccard's because containment is the more permissive
#: measure and would otherwise merge a short generic claim into anything.
CLAIM_CONTAINMENT = 0.6

_WORD = re.compile(r"[a-z_][a-z0-9_]{2,}")
_STOPWORDS = frozenset(
    {
        "the",
        "this",
        "that",
        "and",
        "for",
        "with",
        "when",
        "will",
        "which",
        "from",
        "not",
        "but",
        "are",
        "was",
        "has",
        "have",
        "can",
        "may",
        "should",
        "would",
        "could",
        "code",
        "line",
        "function",
        "method",
        "value",
        "change",
        "changed",
        "new",
        "old",
    }
)


@dataclass
class DedupResult:
    findings: list[Finding]
    #: How many were folded away, for the funnel.
    merged: int = 0
    clusters: list[list[Finding]] = field(default_factory=list)


def keywords(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOPWORDS}


def claim_similarity(a: str, b: str) -> tuple[float, float]:
    """(jaccard, containment) over claim keywords."""
    ka, kb = keywords(a), keywords(b)
    if not ka or not kb:
        return (0.0, 0.0)
    shared = len(ka & kb)
    return (shared / len(ka | kb), shared / min(len(ka), len(kb)))


def same_issue(a: Finding, b: Finding) -> bool:
    if a.file != b.file:
        return False
    if not _spans_overlap(a, b):
        return False
    jaccard, containment = claim_similarity(a.claim, b.claim)
    return jaccard >= CLAIM_OVERLAP or containment >= CLAIM_CONTAINMENT


def _spans_overlap(a: Finding, b: Finding) -> bool:
    return (
        a.start_line - LINE_TOLERANCE <= b.end_line and b.start_line - LINE_TOLERANCE <= a.end_line
    )


def dedupe(findings: list[Finding]) -> DedupResult:
    """Collapse findings that describe the same problem."""
    clusters: list[list[Finding]] = []

    for finding in sorted(findings, key=lambda f: (f.file, f.start_line, -f.severity.rank)):
        for cluster in clusters:
            # Matched against the cluster's REPRESENTATIVE, not against any member.
            # Matching any member lets clusters chain transitively: a finding on line 2
            # merges with line 5, which merges with line 8, and a run of similar findings
            # three lines apart collapses the whole file into a single comment. Anchoring
            # on the representative bounds every cluster to the line tolerance.
            if same_issue(finding, cluster[0]):
                cluster.append(finding)
                break
        else:
            clusters.append([finding])

    survivors: list[Finding] = []
    merged = 0
    for cluster in clusters:
        winner = max(cluster, key=lambda f: f.rank_key())
        if len(cluster) > 1:
            merged += len(cluster) - 1
            _absorb(winner, cluster)
        survivors.append(winner)

    return DedupResult(findings=survivors, merged=merged, clusters=clusters)


def _absorb(winner: Finding, cluster: list[Finding]) -> None:
    """Fold the losers' evidence into the survivor.

    Agreement between independently-prompted passes is genuine evidence, so a finding
    that several passes reached is nudged upward — but capped below certainty, because
    passes share a model and can be correlated in their mistakes.
    """
    categories = {f.category for f in cluster}
    if len(categories) > 1:
        winner.pass_name = "+".join(sorted({f.pass_name for f in cluster if f.pass_name}))

    citations = list(winner.citations)
    for member in cluster:
        for citation in member.citations:
            if citation not in citations:
                citations.append(citation)
    winner.citations = citations[:20]

    if winner.suggested_patch is None:
        for member in cluster:
            if member.suggested_patch is not None:
                winner.suggested_patch = member.suggested_patch
                break

    agreeing = len({f.pass_name for f in cluster if f.pass_name})
    if agreeing > 1:
        base = winner.score
        winner.adjusted_confidence = min(0.95, base + 0.05 * (agreeing - 1))


def category_labels(cluster: list[Finding]) -> list[Category]:
    return sorted({f.category for f in cluster})
