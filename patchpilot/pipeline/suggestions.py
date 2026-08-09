"""Validating suggested patches before they are offered as one-click fixes.

A GitHub ```suggestion block is one button away from being committed. That makes a broken
suggestion strictly worse than no suggestion: it converts the reviewer's attention from
"is this finding right" into "why did the build break", and it costs trust permanently.

This is not hypothetical. The first real run of this reviewer produced:

    const rows = await db.query('select * from carts where user_id = $1', );

— correct diagnosis, correct intent, and the second argument silently dropped.

**And it taught the more useful lesson.** The obvious defence is a syntax check, and since
tree-sitter is already a dependency that is nearly free: splice the suggestion into the
file where it would land, parse, and reject it if the result has a syntax error the
original did not. Parsing the *spliced file* rather than the snippet alone matters — a
suggestion is usually an indented fragment that is not a valid program on its own, so
parsing it in isolation would reject everything.

But a syntax check would not have caught that patch. A trailing comma in a call is legal
in TypeScript *and* in Python — measured, not assumed: tree-sitter reports no error for
either. The patch was valid code that called a two-argument function with one argument.

So there are two checks, and the second one is the one that catches real damage:

- **structural**: the spliced file must parse no worse than it did before.
- **dropped argument**: a comma followed only by spaces and a closing bracket, on the same
  line, is an argument that went missing. The multi-line trailing comma that formatters
  emit is explicitly excluded, because that form is idiomatic and rejecting it would throw
  away most legitimate Python suggestions.

Neither check is a type checker. A suggestion that is syntactically fine and semantically
wrong in some other way will still get through; what these buy is that the *cheap,
frequent* failure modes cannot reach the author's merge button.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from patchpilot.context.parser import parse_file
from patchpilot.logging import get_logger
from patchpilot.pipeline.schema import Finding
from patchpilot.vcs.diff import language_for

log = get_logger(__name__)


#: A comma, then only spaces or tabs, then a closing bracket — all on ONE line. The
#: newline exclusion is what makes this usable: `f(\n    a,\n)` is how every Python
#: formatter writes a multi-line call, and flagging it would reject most real patches.
_DROPPED_ARGUMENT = re.compile(r",[ \t]*[)\]]")


@dataclass
class SuggestionCheck:
    accepted: bool
    reason: str = ""


def validate_suggestion(
    finding: Finding,
    file_source: str | None,
    *,
    language: str | None = None,
) -> SuggestionCheck:
    """Decide whether a finding's suggested patch is safe to offer."""
    patch = finding.suggested_patch
    if patch is None:
        return SuggestionCheck(accepted=True, reason="no suggestion")

    if not patch.strip():
        return SuggestionCheck(accepted=False, reason="empty suggestion")

    if _DROPPED_ARGUMENT.search(patch):
        return SuggestionCheck(
            accepted=False, reason="suggestion appears to drop a call argument"
        )

    # A suggestion identical to the code it replaces is a no-op that reads as a fix.
    if file_source is not None:
        original = _extract_range(file_source, finding.start_line, finding.end_line)
        if original is not None and original.rstrip() == patch.rstrip():
            return SuggestionCheck(accepted=False, reason="suggestion is identical to the current code")

    language = language or language_for(finding.file)
    if language is None or file_source is None:
        # Nothing to parse against: keep the suggestion, since dropping every patch in an
        # unsupported language would be a bigger loss than the occasional bad one.
        return SuggestionCheck(accepted=True, reason="not syntax-checkable")

    before = parse_file(finding.file, file_source.encode("utf-8"), language)
    spliced = _splice(file_source, finding.start_line, finding.end_line, patch)
    if spliced is None:
        return SuggestionCheck(accepted=False, reason="line range does not exist in the file")

    after = parse_file(finding.file, spliced.encode("utf-8"), language)

    # Compared against the original, not against zero: a file that already had a syntax
    # error (mid-edit, or a language feature the grammar lags on) would otherwise have
    # every suggestion rejected for a fault that is not the suggestion's.
    if after.has_errors and not before.has_errors:
        return SuggestionCheck(accepted=False, reason="suggestion does not parse")

    return SuggestionCheck(accepted=True, reason="parses")


def apply_suggestion_policy(
    findings: list[Finding], sources: dict[str, str]
) -> tuple[list[Finding], list[str]]:
    """Strip unsafe suggestions in place, keeping the findings themselves.

    A finding whose patch is rejected is still a finding — the diagnosis was the valuable
    part. Only the one-click fix is withdrawn.
    """
    rejected: list[str] = []
    for finding in findings:
        if finding.suggested_patch is None:
            continue
        check = validate_suggestion(finding, sources.get(finding.file))
        if not check.accepted:
            rejected.append(f"{finding.file}:{finding.start_line} {check.reason}")
            finding.suggested_patch = None
            log.info(
                "suggestion.rejected",
                file=finding.file,
                line=finding.start_line,
                reason=check.reason,
            )
    return findings, rejected


def _extract_range(source: str, start_line: int, end_line: int) -> str | None:
    lines = source.splitlines()
    if not 1 <= start_line <= end_line <= len(lines):
        return None
    return "\n".join(lines[start_line - 1 : end_line])


def _splice(source: str, start_line: int, end_line: int, replacement: str) -> str | None:
    lines = source.splitlines()
    if not 1 <= start_line <= end_line <= len(lines):
        return None
    replaced = replacement.splitlines() or [""]
    return "\n".join(lines[: start_line - 1] + replaced + lines[end_line:]) + "\n"
