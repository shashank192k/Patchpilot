"""Anchoring findings to lines GitHub will accept.

This is where model-reported line numbers meet reality. Two rules apply, and they are
different in kind:

*GitHub's rule* is that a review comment must sit on a line inside a diff hunk. Break it
and the API rejects the entire review, not just the offending comment.

*PatchPilot's rule* is stricter: a comment may only sit on a line the author actually
added or modified. Commenting on untouched context is the fastest route to being muted,
because the author reads it as the bot reviewing code they did not write.

Findings that miss are dropped, not relocated. Nudging a finding onto a nearby changed
line makes a comment that points at the wrong code while looking authoritative — the worst
outcome available. The drop count is reported instead, so a pass that anchors badly is
visible in the funnel rather than hidden behind a plausible comment.
"""

from __future__ import annotations

from dataclasses import dataclass

from patchpilot.pipeline.schema import Finding
from patchpilot.vcs.diff import PullRequestDiff


@dataclass
class AnchorReport:
    kept: list[Finding]
    dropped_unknown_file: list[Finding]
    dropped_outside_hunk: list[Finding]
    dropped_unchanged_line: list[Finding]

    @property
    def dropped_total(self) -> int:
        return (
            len(self.dropped_unknown_file)
            + len(self.dropped_outside_hunk)
            + len(self.dropped_unchanged_line)
        )

    def counts(self) -> dict[str, int]:
        return {
            "kept": len(self.kept),
            "unknown_file": len(self.dropped_unknown_file),
            "outside_hunk": len(self.dropped_outside_hunk),
            "unchanged_line": len(self.dropped_unchanged_line),
        }


def anchor(findings: list[Finding], diff: PullRequestDiff) -> AnchorReport:
    report = AnchorReport(
        kept=[], dropped_unknown_file=[], dropped_outside_hunk=[], dropped_unchanged_line=[]
    )

    for finding in findings:
        file_diff = diff.by_path(finding.file)
        if file_diff is None or file_diff.skipped is not None:
            report.dropped_unknown_file.append(finding)
            continue

        commentable = file_diff.commentable_line_numbers
        changed = file_diff.changed_line_numbers

        if finding.end_line not in commentable:
            report.dropped_outside_hunk.append(finding)
            continue

        # The span must touch at least one line the author wrote. A finding that spans a
        # changed line is legitimate even if its end lands on context, so the whole range
        # is checked rather than just the anchor point.
        span = range(finding.start_line, finding.end_line + 1)
        if not any(line in changed for line in span):
            report.dropped_unchanged_line.append(finding)
            continue

        # Clamp the comment to the changed region: GitHub anchors on `end_line`, and a
        # start_line outside the hunk is rejected even when the end is valid.
        if finding.start_line not in commentable:
            finding.start_line = finding.end_line
        report.kept.append(finding)

    return report
