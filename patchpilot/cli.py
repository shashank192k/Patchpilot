"""Command line: the same code path the GitHub Action runs.

`review-local` exists so the reviewer can be exercised on a real diff with no GitHub, no
token and no PR — which is how the benchmark drives it, and how anyone can try it on their
own branch before installing anything.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from patchpilot import __version__
from patchpilot.config import get_settings
from patchpilot.llm.client import LLMRouter
from patchpilot.logging import configure, get_logger
from patchpilot.passes.base import PassSpec
from patchpilot.passes.library import ALL_PASSES
from patchpilot.pipeline.schema import Finding
from patchpilot.review import ContextBuilder, Reviewer
from patchpilot.vcs.diff import parse_diff

app = typer.Typer(add_completion=False, help="Context-aware AI code review for pull requests.")
console = Console()
log = get_logger(__name__)


@app.callback()
def _main() -> None:
    settings = get_settings()
    configure(level=settings.log_level, json_output=settings.log_json)
    settings.export_provider_keys()


@app.command()
def version() -> None:
    """Print the version."""
    console.print(f"patchpilot {__version__}")


@app.command("parse-diff")
def parse_diff_command(
    path: Annotated[Path, typer.Argument(help="File containing a unified diff, or - for stdin")],
) -> None:
    """Show how a diff is parsed: files, hunks, and which lines are commentable.

    Useful on its own — "why did the bot not comment there?" is almost always answered by
    the difference between a changed line and a context line.
    """
    text = sys.stdin.read() if str(path) == "-" else path.read_text(encoding="utf-8")
    diff = parse_diff(text)

    table = Table(title="Parsed diff")
    table.add_column("file")
    table.add_column("status")
    table.add_column("lang")
    table.add_column("hunks", justify="right")
    table.add_column("changed", justify="right")
    table.add_column("skipped")
    for file_diff in diff.files:
        table.add_row(
            file_diff.path,
            str(file_diff.status),
            file_diff.language or "-",
            str(len(file_diff.hunks)),
            str(file_diff.change_size),
            file_diff.skipped or "",
        )
    console.print(table)
    console.print(
        f"[bold]{len(diff.reviewable)}[/] reviewable file(s), "
        f"{diff.total_changed_lines} changed line(s)"
    )


@app.command("review-local")
def review_local(
    base: Annotated[str, typer.Option(help="Base ref to diff against")] = "HEAD~1",
    head: Annotated[str, typer.Option(help="Head ref")] = "HEAD",
    repo: Annotated[Path, typer.Option(help="Repository to review")] = Path("."),
    diff_file: Annotated[Path | None, typer.Option(help="Review this diff instead of running git")] = None,
    json_out: Annotated[Path | None, typer.Option(help="Write findings + telemetry here")] = None,
    dry_run: Annotated[bool, typer.Option(help="Parse and group only; make no LLM calls")] = False,
    context: Annotated[
        bool,
        typer.Option(
            help="Build repository context (AST + symbol index). --no-context is the ablation control."
        ),
    ] = True,
    context_out: Annotated[
        Path | None, typer.Option(help="Dump the assembled context bundle for inspection")
    ] = None,
    passes: Annotated[
        str, typer.Option(help="Comma-separated pass names, or 'all'")
    ] = "all",
) -> None:
    """Review a local diff and print findings. Posts nothing."""
    settings = get_settings()

    if diff_file is not None:
        diff_text = diff_file.read_text(encoding="utf-8")
    else:
        diff_text = _git_diff(repo, base, head)

    diff = parse_diff(diff_text)
    if not diff.reviewable:
        console.print("[yellow]Nothing reviewable in this diff.[/]")
        raise typer.Exit(0)

    if dry_run:
        from patchpilot.review import group_files

        groups = group_files(
            diff, budget_tokens=settings.max_context_tokens, max_files=settings.max_files_reviewed
        )
        for index, group in enumerate(groups):
            console.print(f"group {index}: {group.tokens} tokens — {', '.join(group.paths)}")
        raise typer.Exit(0)

    router = LLMRouter(
        settings.model_chain,
        timeout=settings.request_timeout_s,
        min_interval_s=settings.min_request_interval_s,
        max_cost_usd=settings.max_cost_per_pr_usd,
    )
    reviewer = Reviewer(
        router,
        _resolve_passes(passes),
        context_builder=_make_context_builder(repo) if context else None,
        root=repo,
        max_context_tokens=settings.max_context_tokens,
        max_files=settings.max_files_reviewed,
        min_confidence=settings.min_confidence,
        max_comments=settings.max_comments_per_pr,
    )
    outcome = reviewer.review(diff)

    if context_out is not None:
        context_out.write_text(json.dumps(outcome.context_debug, indent=2), encoding="utf-8")
        console.print(f"wrote context bundle to {context_out}")

    _print_findings(outcome.findings)
    console.print()
    console.print(f"context: {'on' if context else 'OFF (ablation control)'}")
    console.print(f"funnel: {outcome.funnel} | anchoring: {outcome.anchor_counts}")
    if outcome.lint_tools or outcome.lint_skipped:
        console.print(f"linters run: {outcome.lint_tools or 'none'} | skipped: {outcome.lint_skipped}")
    if outcome.withheld:
        console.print(f"[yellow]{len(outcome.withheld)} finding(s) withheld by the comment budget[/]")
    console.print(f"timings: {outcome.timings} | usage: {router.usage.snapshot()}")
    for error in outcome.errors:
        console.print(f"[red]error:[/] {error}")

    if json_out is not None:
        payload = {
            "findings": [f.model_dump(mode="json") for f in outcome.findings],
            "withheld": [f.model_dump(mode="json") for f in outcome.withheld],
            "funnel": outcome.funnel,
            "anchoring": outcome.anchor_counts,
            "pipeline": outcome.pipeline_report,
            "lint": {"tools_run": outcome.lint_tools, "skipped": outcome.lint_skipped},
            "timings": outcome.timings,
            "usage": router.usage.snapshot(),
            "errors": outcome.errors,
        }
        json_out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        console.print(f"wrote {json_out}")


@app.command("review-pr")
def review_pr(
    repo_slug: Annotated[
        str | None, typer.Option("--repo", help="owner/repo. Defaults to GITHUB_REPOSITORY.")
    ] = None,
    pr_number: Annotated[
        int | None, typer.Option("--pr", help="PR number. Defaults to the Action event payload.")
    ] = None,
    post: Annotated[bool, typer.Option(help="Actually post to GitHub")] = True,
    force: Annotated[bool, typer.Option(help="Re-review even if this head SHA was already done")] = False,
    artifact: Annotated[Path | None, typer.Option(help="Write the run telemetry artifact here")] = None,
) -> None:
    """Review a real pull request. This is what the GitHub Action runs."""
    import os

    from patchpilot.action.context import ActionContextError, load_context
    from patchpilot.vcs.github import GitHubClient, PullRequestRef, parse_repo_slug
    from patchpilot.vcs.poster import ReviewPoster

    settings = get_settings()

    if repo_slug and pr_number:
        owner, repo = parse_repo_slug(repo_slug)
        ref = PullRequestRef(owner=owner, repo=repo, number=pr_number)
        event_name, privileged = "manual", False
    else:
        try:
            context = load_context()
        except ActionContextError as exc:
            raise typer.BadParameter(
                f"{exc}\nOutside a workflow, pass --repo owner/name --pr N."
            ) from exc
        ref, event_name = context.ref, context.event_name
        privileged = context.privileged_fork_trigger

    if privileged:
        log.warning(
            "action.privileged_trigger",
            detail="pull_request_target exposes secrets to a fork's diff; "
            "PatchPilot treats all PR content as untrusted input",
        )

    client = GitHubClient(os.environ.get("GITHUB_TOKEN", "") or settings.github_token)
    info = client.get_pull_request(ref)
    console.print(f"reviewing {ref.slug} @ {info.head_sha[:7]} ({event_name})")

    diff = parse_diff(client.get_diff(ref))
    if not diff.reviewable:
        console.print("[yellow]Nothing reviewable in this diff.[/]")
        raise typer.Exit(0)

    router = LLMRouter(
        settings.model_chain,
        timeout=settings.request_timeout_s,
        min_interval_s=settings.min_request_interval_s,
        max_cost_usd=settings.max_cost_per_pr_usd,
    )
    # The Action checks the head revision out into the workspace, so the context builder,
    # suggestion validation and the repo's own linters all have real files to read.
    workspace = Path(os.environ.get("GITHUB_WORKSPACE", ".")).resolve()
    reviewer = Reviewer(
        router,
        ALL_PASSES,
        context_builder=_make_context_builder(workspace) if workspace.is_dir() else None,
        root=workspace if workspace.is_dir() else None,
        max_context_tokens=settings.max_context_tokens,
        max_files=settings.max_files_reviewed,
        min_confidence=settings.min_confidence,
        max_comments=settings.max_comments_per_pr,
    )
    outcome = reviewer.review(diff)
    _print_findings(outcome.findings)

    stats = {
        "files reviewed": len(diff.reviewable),
        "changed lines": diff.total_changed_lines,
        "findings": len(outcome.findings),
        "latency": f"{outcome.timings.get('total_s', 0):.1f}s",
        "cost": f"${router.usage.snapshot()['cost_usd']:.4f}",
        "model": router.models[0],
        "linters subtracted": ", ".join(outcome.lint_tools) or "none available",
    }

    if post:
        result = ReviewPoster(client).post(
            info,
            diff,
            outcome.findings,
            suppressed=outcome.suppressed_count,
            stats=stats,
            force=force,
        )
        if result.skipped_unchanged:
            console.print(f"[dim]{info.head_sha[:7]} already reviewed — nothing posted.[/]")
        else:
            console.print(
                f"posted {result.posted} comment(s); minimized {result.minimized} stale one(s)"
            )
        for rejected in result.rejected:
            console.print(f"[yellow]rejected:[/] {rejected}")
    else:
        console.print("[dim]--no-post: nothing was sent to GitHub.[/]")

    if artifact is not None:
        artifact.write_text(
            json.dumps(
                {
                    "pr": ref.slug,
                    "head_sha": info.head_sha,
                    "event": event_name,
                    "findings": [f.model_dump(mode="json") for f in outcome.findings],
                    "withheld": [f.model_dump(mode="json") for f in outcome.withheld],
                    "funnel": outcome.funnel,
                    "anchoring": outcome.anchor_counts,
                    "pipeline": outcome.pipeline_report,
                    "lint": {"tools_run": outcome.lint_tools, "skipped": outcome.lint_skipped},
                    "context_aware": outcome.context_aware,
                    "timings": outcome.timings,
                    "usage": router.usage.snapshot(),
                    "errors": outcome.errors,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        console.print(f"wrote {artifact}")


def _resolve_passes(names: str) -> list[PassSpec]:
    if names.strip().lower() in {"all", ""}:
        return ALL_PASSES
    wanted = {n.strip().lower() for n in names.split(",") if n.strip()}
    known = {spec.name: spec for spec in ALL_PASSES}
    unknown = wanted - set(known)
    if unknown:
        raise typer.BadParameter(f"unknown pass(es): {sorted(unknown)}; known: {sorted(known)}")
    return [known[name] for name in sorted(wanted)]


def _make_context_builder(root: Path) -> ContextBuilder:
    """Index the checkout and return a context builder over it.

    Building the index is the expensive part of a cold run, so it is timed and logged:
    "why did this review take 90 seconds" should be answerable from the log alone.
    """
    import time

    from patchpilot.context.builder import RepoContextBuilder
    from patchpilot.context.index import build_index

    started = time.monotonic()
    index = build_index(root)
    elapsed = time.monotonic() - started
    console.print(
        f"indexed {index.file_count} file(s), {index.symbol_count} symbol(s), "
        f"{index.reference_count} reference(s) in {elapsed:.1f}s"
    )
    return RepoContextBuilder(root=root, index=index)


def _print_findings(findings: list[Finding]) -> None:
    if not findings:
        console.print("[green]No findings above the confidence threshold.[/]")
        return
    for finding in sorted(findings, key=lambda f: f.rank_key(), reverse=True):
        console.print(
            f"[bold]{finding.file}:{finding.start_line}"
            f"{'' if finding.start_line == finding.end_line else f'-{finding.end_line}'}[/] "
            f"[{_severity_colour(finding)}]{finding.severity}[/] "
            f"{finding.category} ({finding.score:.2f})"
        )
        console.print(f"  {finding.claim}")
        if finding.rationale:
            console.print(f"  [dim]{finding.rationale}[/]")
        if finding.suggested_patch:
            console.print("  [dim]suggested patch:[/]")
            for line in finding.suggested_patch.splitlines():
                console.print(f"    [green]{line}[/]")
        console.print()


def _severity_colour(finding: Finding) -> str:
    return {"critical": "red", "high": "dark_orange", "medium": "yellow", "low": "white"}[
        str(finding.severity)
    ]


def _git_diff(repo: Path, base: str, head: str) -> str:
    """`git diff base...head` — the merge-base form, which is what GitHub shows on a PR.

    Two dots would include everything that landed on the base branch since the fork point,
    which is other people's work and not this PR's responsibility.
    """
    try:
        result = subprocess.run(
            ["git", "diff", f"{base}...{head}"],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError as exc:
        raise typer.BadParameter("git is not on PATH") from exc
    except subprocess.CalledProcessError as exc:
        raise typer.BadParameter(f"git diff failed: {exc.stderr.strip()[:300]}") from exc
    return result.stdout


if __name__ == "__main__":
    app()
