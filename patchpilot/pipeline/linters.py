"""Running the repository's own linters, and subtracting what they already say.

The fastest way to make an AI reviewer ignorable is to have it repeat the tool that
already ran in the same CI pipeline. If ruff has said "line too long" on line 42, a second
comment saying the same thing on line 42 is not a review — it is noise with a personality.

So the linters are actually executed, in the target repository, with the target
repository's own configuration, and their output is subtracted.

Subtraction is *narrow* on purpose. A linter warning and a model finding can legitimately
land on the same line and mean different things — "unused variable `total`" and "this
returns the pre-discount total" are both true of one line. Dropping the second because the
first exists would silently lose the finding that mattered. So a model finding is only
removed when it plausibly restates the lint message: same line, and either the finding is
a conventions finding or its wording overlaps the rule's.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from patchpilot.logging import get_logger
from patchpilot.pipeline.dedup import keywords
from patchpilot.pipeline.schema import Category, Finding

log = get_logger(__name__)

LINT_TIMEOUT_S = 60


@dataclass(frozen=True)
class LintFinding:
    tool: str
    file: str
    line: int
    code: str
    message: str

    @property
    def location(self) -> tuple[str, int]:
        return (self.file, self.line)


@dataclass
class LintRun:
    findings: list[LintFinding] = field(default_factory=list)
    tools_run: list[str] = field(default_factory=list)
    #: Why a tool did not run. Surfaced rather than swallowed: "no linter output" and
    #: "the linter was not installed" lead to very different conclusions about a review.
    skipped: dict[str, str] = field(default_factory=dict)

    def by_location(self) -> dict[tuple[str, int], list[LintFinding]]:
        grouped: dict[tuple[str, int], list[LintFinding]] = {}
        for finding in self.findings:
            grouped.setdefault(finding.location, []).append(finding)
        return grouped


def run_linters(root: Path, paths: list[str]) -> LintRun:
    run = LintRun()
    python_paths = [p for p in paths if p.endswith((".py", ".pyi"))]
    js_paths = [p for p in paths if p.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"))]

    if python_paths:
        _run_ruff(root, python_paths, run)
    if js_paths:
        _run_eslint(root, js_paths, run)
    return run


def _find_tool(name: str) -> str | None:
    """Locate a Python-ecosystem tool, checking the running interpreter's own directory.

    `shutil.which` searches PATH only. When PatchPilot runs from a virtualenv that was
    never "activated" — which is exactly how it runs as a module, and how a CI job
    invokes it — the venv's Scripts/bin directory is not on PATH even though the tool is
    installed right beside the interpreter. Skipping the linter in that case silently
    turns linter subtraction off, and a review that quietly stops de-duplicating against
    ruff looks identical to one that never needed to.
    """
    found = shutil.which(name)
    if found:
        return found
    interpreter_dir = Path(sys.executable).parent
    for candidate in (interpreter_dir / name, interpreter_dir / f"{name}.exe"):
        if candidate.is_file():
            return str(candidate)
    return None


def _run_ruff(root: Path, paths: list[str], run: LintRun) -> None:
    executable = _find_tool("ruff")
    if executable is None:
        run.skipped["ruff"] = "not installed"
        return
    try:
        result = subprocess.run(
            [executable, "check", "--output-format", "json", "--force-exclude", *paths],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=LINT_TIMEOUT_S,
            encoding="utf-8",
            errors="replace",
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        run.skipped["ruff"] = str(exc)[:120]
        return

    # ruff exits non-zero when it finds problems, which is the normal case here.
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        run.skipped["ruff"] = f"unparseable output: {result.stderr.strip()[:120]}"
        return

    run.tools_run.append("ruff")
    for item in payload:
        location = item.get("location") or {}
        filename = str(item.get("filename", ""))
        run.findings.append(
            LintFinding(
                tool="ruff",
                file=_relative(root, filename),
                line=int(location.get("row") or 0),
                code=str(item.get("code") or ""),
                message=str(item.get("message") or ""),
            )
        )


def _run_eslint(root: Path, paths: list[str], run: LintRun) -> None:
    """Run eslint only if the target repo has it installed.

    Deliberately not `npx eslint`: on a repo without eslint, npx would download it from
    the network mid-review and then lint with a default configuration the project never
    chose — producing exactly the generic style noise this module exists to remove.
    """
    local = root / "node_modules" / ".bin" / ("eslint.cmd" if _is_windows() else "eslint")
    if not local.exists():
        run.skipped["eslint"] = "not installed in the target repository"
        return
    try:
        result = subprocess.run(
            [str(local), "--format", "json", *paths],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=LINT_TIMEOUT_S,
            encoding="utf-8",
            errors="replace",
        )
        payload = json.loads(result.stdout or "[]")
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError) as exc:
        run.skipped["eslint"] = str(exc)[:120]
        return

    run.tools_run.append("eslint")
    for file_result in payload:
        filename = _relative(root, str(file_result.get("filePath", "")))
        for message in file_result.get("messages", []):
            run.findings.append(
                LintFinding(
                    tool="eslint",
                    file=filename,
                    line=int(message.get("line") or 0),
                    code=str(message.get("ruleId") or ""),
                    message=str(message.get("message") or ""),
                )
            )


def subtract_lint_findings(
    findings: list[Finding], lint: LintRun
) -> tuple[list[Finding], list[str]]:
    """Remove model findings that restate a linter finding on the same line."""
    grouped = lint.by_location()
    if not grouped:
        return findings, []

    kept: list[Finding] = []
    removed: list[str] = []

    for finding in findings:
        overlapping = [
            lint_finding
            for line in range(finding.start_line, finding.end_line + 1)
            for lint_finding in grouped.get((finding.file, line), [])
        ]
        duplicate = next((lf for lf in overlapping if _restates(finding, lf)), None)
        if duplicate is None:
            kept.append(finding)
            continue
        removed.append(
            f"{finding.file}:{finding.start_line} already reported by "
            f"{duplicate.tool} {duplicate.code}"
        )
        log.info(
            "lint.subtracted",
            file=finding.file,
            line=finding.start_line,
            tool=duplicate.tool,
            code=duplicate.code,
        )
    return kept, removed


def _restates(finding: Finding, lint_finding: LintFinding) -> bool:
    """Is this model finding the same complaint as the linter's?

    Conventions findings are removed on location alone — that pass exists to enforce the
    repo's declared style, which is precisely the linter's job, so an overlap there is a
    duplicate by definition. Every other category needs wording overlap, because a real
    bug and a style warning can share a line and only one of them is worth a comment.
    """
    if finding.category is Category.CONVENTIONS:
        return True
    model_words = keywords(finding.claim)
    lint_words = keywords(lint_finding.message)
    if not model_words or not lint_words:
        return False
    return len(model_words & lint_words) / len(model_words | lint_words) >= 0.3


def _relative(root: Path, filename: str) -> str:
    if not filename:
        return ""
    try:
        return Path(filename).resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return Path(filename).as_posix()


def _is_windows() -> bool:
    import os

    return os.name == "nt"
