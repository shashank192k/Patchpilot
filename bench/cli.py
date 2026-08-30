"""`patchpilot bench` — build the corpus, run both arms, write the report."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

from bench.corpus import DEFAULT_REPOS, Corpus, build_corpus, save_corpus
from bench.harness import ArmConfig, Harness, save_run
from bench.score import (
    compare_arms,
    grounding_summary,
    precision_summary,
    recall_by_operator,
    wilson_interval,
)
from patchpilot.config import get_settings
from patchpilot.logging import configure
from patchpilot.passes.library import API_CONTRACT, CORRECTNESS, SECURITY

app = typer.Typer(add_completion=False, help="Seeded-bug benchmark and the context ablation.")
console = Console()

#: Three passes, not five. The tests and conventions passes do not report the kind of
#: defect this corpus seeds, so including them would add a third more LLM calls to every
#: case while contributing nothing to either recall or the ablation.
BENCH_PASSES = [CORRECTNESS, SECURITY, API_CONTRACT]


@app.command()
def run(
    workdir: Annotated[Path, typer.Option(help="Where to clone corpus repositories")] = Path(
        "bench/repos"
    ),
    out: Annotated[Path, typer.Option(help="Where to write results")] = Path("bench/runs"),
    seeded: Annotated[int, typer.Option(help="Seeded defects per repository")] = 20,
    clean: Annotated[int, typer.Option(help="Clean control diffs per repository")] = 10,
    model: Annotated[
        str, typer.Option(help="Benchmark model. Held identical across both arms.")
    ] = "mistral:mistral-small-latest",
    arms: Annotated[str, typer.Option(help="'both', 'context' or 'diff_only'")] = "both",
    limit: Annotated[int, typer.Option(help="Cap total cases (0 = no cap). Use for a smoke run.")] = 0,
) -> None:
    """Run the benchmark end to end."""
    settings = get_settings()
    configure(level=settings.log_level, json_output=settings.log_json)
    settings.export_provider_keys()

    console.print("[bold]Building corpus[/]")
    corpus = build_corpus(
        DEFAULT_REPOS, workdir, seeded_per_repo=seeded, clean_per_repo=clean
    )
    if limit:
        # Interleave so a capped smoke run still contains both populations.
        seeded_cases, clean_cases = corpus.seeded, corpus.clean
        half = max(1, limit // 2)
        corpus.cases = seeded_cases[:half] + clean_cases[: limit - half]

    out.mkdir(parents=True, exist_ok=True)
    save_corpus(corpus, out / "corpus.json")
    console.print(
        f"  {len(corpus.seeded)} seeded, {len(corpus.clean)} clean, "
        f"{len({c.repo for c in corpus.cases})} repo(s)"
    )
    # Never silent: an operator contributing nothing makes the bug-class table a fiction,
    # and the reader has no way to tell "this class does not occur in these repos" from
    # "the corpus was too small to reach it".
    if corpus.unavailable_operators:
        console.print(
            f"  [yellow]no occurrences in this corpus: {corpus.unavailable_operators}[/]"
        )
    if corpus.unselected_operators:
        console.print(f"  [dim]available but not selected: {corpus.unselected_operators}[/]")

    # The configured fallback chain matters more here than anywhere else: a benchmark
    # is hundreds of sequential calls on a free tier, and a single provider running out
    # of quota part-way through would otherwise silently turn the rest of the run into
    # zeros. Both arms share the identical chain, so the ablation is unaffected.
    chain = [model] + [m for m in settings.model_chain if m != model]
    harness = Harness(chain, BENCH_PASSES, min_interval_s=settings.min_request_interval_s)
    configs = []
    if arms in {"both", "diff_only"}:
        configs.append(ArmConfig(name="diff_only", context=False))
    if arms in {"both", "context"}:
        configs.append(ArmConfig(name="context", context=True))

    results = {}
    stats = {}
    for config in configs:
        console.print(f"\n[bold]Running arm: {config.name}[/] ({len(corpus.cases)} cases)")
        started = time.monotonic()
        arm, arm_stats = harness.run_arm(corpus, config)
        results[config.name] = arm
        stats[config.name] = arm_stats
        console.print(
            f"  detected {len(arm.detected_ids())}/{len(corpus.seeded)} seeded "
            f"in {time.monotonic() - started:.0f}s"
        )

    clean_ids = {c.case_id for c in corpus.clean}
    report: dict[str, object] = {
        "model": model,
        "passes": [spec.name for spec in BENCH_PASSES],
        "corpus": {
            "seeded": len(corpus.seeded),
            "clean": len(corpus.clean),
            "repos": sorted({c.repo for c in corpus.cases}),
            "unavailable_operators": corpus.unavailable_operators,
            "unselected_operators": corpus.unselected_operators,
        },
        "arms": {},
    }

    for name, arm in results.items():
        seeded_ids = {c.case_id for c in corpus.seeded}
        detected = len(arm.detected_ids() & seeded_ids)
        low, high = wilson_interval(detected, len(seeded_ids))
        report["arms"][name] = {  # type: ignore[index]
            "recall": {
                "detected": detected,
                "n": len(seeded_ids),
                "rate": round(detected / len(seeded_ids), 4) if seeded_ids else 0.0,
                "ci95": [round(low, 4), round(high, 4)],
            },
            "by_operator": recall_by_operator(arm),
            "clean_behaviour": precision_summary(arm, clean_ids),
            "grounding": grounding_summary(arm),
            "run": stats[name].to_dict(),
        }

    if len(results) == 2:
        seeded_ids = {c.case_id for c in corpus.seeded}
        comparison = compare_arms(results["diff_only"], results["context"], case_ids=seeded_ids)
        report["ablation"] = comparison.to_dict()

    # Per-case outcomes, so a headline number can be audited rather than trusted.
    report["case_outcomes"] = {
        name: {
            cid: {
                "detected": o.detected,
                "findings": o.findings,
                "operator": o.operator,
                "citations": [o.citations_total, o.citations_resolvable],
                "error": o.error,
            }
            for cid, o in arm.outcomes.items()
        }
        for name, arm in results.items()
    }

    save_run(out / "report.json", report)
    _print_report(report)
    console.print(f"\nwrote {out / 'report.json'}")


def _print_report(report: dict[str, object]) -> None:
    arms = report.get("arms", {})
    assert isinstance(arms, dict)

    table = Table(title="Seeded-bug recall")
    table.add_column("arm")
    table.add_column("detected", justify="right")
    table.add_column("recall", justify="right")
    table.add_column("95% CI")
    table.add_column("clean diffs silent", justify="right")
    table.add_column("cost", justify="right")
    for name, data in arms.items():
        recall = data["recall"]
        clean = data["clean_behaviour"]
        run = data["run"]
        table.add_row(
            name,
            f"{recall['detected']}/{recall['n']}",
            f"{recall['rate']:.3f}",
            f"[{recall['ci95'][0]:.3f}, {recall['ci95'][1]:.3f}]",
            f"{clean.get('clean_diffs_with_no_comment', 0)}/{clean.get('n', 0)}",
            f"${run['cost_usd']:.4f}",
        )
    console.print(table)

    ablation = report.get("ablation")
    if isinstance(ablation, dict):
        console.print()
        console.print("[bold]Context vs diff-only (paired, same cases)[/]")
        console.print(
            f"  delta {ablation['delta_pp']:+.1f}pp | discordant {ablation['discordant']} | "
            f"McNemar p={ablation['mcnemar_p']:.4g} | "
            f"{'SIGNIFICANT' if ablation['significant_at_0.05'] else 'not significant'} at 0.05"
        )


@app.command("crossfile")
def crossfile(
    workdir: Annotated[Path, typer.Option()] = Path("bench/repos"),
    out: Annotated[Path, typer.Option()] = Path("bench/runs/crossfile"),
    per_repo: Annotated[int, typer.Option(help="Cross-file cases per repository")] = 12,
    model: Annotated[str, typer.Option()] = "mistral:mistral-small-latest",
    population: Annotated[
        str,
        typer.Option(
            help="'dropped_argument' (modification diff) or 'added_call' (pure addition)"
        ),
    ] = "dropped_argument",
) -> None:
    """The ablation the single-node corpus structurally could not run.

    Every case drops a required argument from a call to a repo-local function. The changed
    line is plausible read on its own — only the callee's signature, in another file,
    shows it is wrong. This is the population where repository context should matter for
    *detection* rather than only for grounding.
    """
    import random

    from bench.addedcall import build_added_call_cases
    from bench.corpus import clone
    from bench.crossfile import build_cross_file_cases
    from patchpilot.context.index import build_index

    builders = {"dropped_argument": build_cross_file_cases, "added_call": build_added_call_cases}
    if population not in builders:
        raise typer.BadParameter(f"unknown population {population!r}; known: {sorted(builders)}")
    build_cases = builders[population]

    settings = get_settings()
    configure(level=settings.log_level, json_output=settings.log_json)
    settings.export_provider_keys()

    rng = random.Random(20260809)
    corpus = Corpus()
    console.print(f"[bold]Building cross-file corpus[/] (population: {population})")
    for spec in DEFAULT_REPOS:
        try:
            root = clone(spec, workdir)
        except Exception as exc:  # a single unreachable repo must not lose the run
            console.print(f"  [yellow]{spec.name}: clone failed ({str(exc)[:80]})[/]")
            continue
        index = build_index(root)
        cases = build_cases(spec, root, index, target=per_repo, rng=rng)
        corpus.cases.extend(cases)
        console.print(f"  {spec.name:10s} {len(cases):>3} cases")

    if not corpus.cases:
        console.print("[red]no cross-file cases found[/]")
        raise typer.Exit(1)

    out.mkdir(parents=True, exist_ok=True)
    save_corpus(corpus, out / "corpus.json")
    console.print(f"  [bold]{len(corpus.cases)} cases total[/]")

    # The configured fallback chain matters more here than anywhere else: a benchmark
    # is hundreds of sequential calls on a free tier, and a single provider running out
    # of quota part-way through would otherwise silently turn the rest of the run into
    # zeros. Both arms share the identical chain, so the ablation is unaffected.
    chain = [model] + [m for m in settings.model_chain if m != model]
    harness = Harness(chain, BENCH_PASSES, min_interval_s=settings.min_request_interval_s)
    results = {}
    stats = {}
    for config in (ArmConfig(name="diff_only", context=False), ArmConfig(name="context", context=True)):
        console.print(f"\n[bold]Running arm: {config.name}[/]")
        arm, arm_stats = harness.run_arm(corpus, config)
        results[config.name] = arm
        stats[config.name] = arm_stats
        console.print(f"  detected {len(arm.detected_ids())}/{len(corpus.cases)}")

    seeded_ids = {c.case_id for c in corpus.cases}
    comparison = compare_arms(results["diff_only"], results["context"], case_ids=seeded_ids)
    arm_report: dict[str, dict[str, Any]] = {
        name: {
            "detected": len(arm.detected_ids() & seeded_ids),
            "n": len(seeded_ids),
            "grounding": grounding_summary(arm),
            "run": stats[name].to_dict(),
        }
        for name, arm in results.items()
    }
    report: dict[str, Any] = {
        "population": population,
        "model": model,
        "passes": [spec.name for spec in BENCH_PASSES],
        "corpus": {"cases": len(corpus.cases), "repos": sorted({c.repo for c in corpus.cases})},
        "arms": arm_report,
        "ablation": comparison.to_dict(),
        "case_outcomes": {
            name: {cid: {"detected": o.detected, "findings": o.findings} for cid, o in arm.outcomes.items()}
            for name, arm in results.items()
        },
    }
    save_run(out / "report.json", report)

    console.print()
    console.print("[bold]Cross-file ablation (paired)[/]")
    for name, data in arm_report.items():
        low, high = wilson_interval(data["detected"], data["n"])
        console.print(
            f"  {name:10s} {data['detected']}/{data['n']} = "
            f"{data['detected'] / data['n']:.3f}  95% CI [{low:.3f}, {high:.3f}]"
        )
    console.print(
        f"  delta {comparison.delta * 100:+.1f}pp | discordant "
        f"{{only_diff_only: {comparison.only_a}, only_context: {comparison.only_b}}} | "
        f"McNemar p={comparison.p_value:.4g} | "
        f"{'SIGNIFICANT' if comparison.significant else 'not significant'}"
    )
    console.print(f"\nwrote {out / 'report.json'}")


@app.command("show")
def show(path: Annotated[Path, typer.Argument()] = Path("bench/runs/report.json")) -> None:
    """Print a previously-saved report."""
    _print_report(json.loads(path.read_text(encoding="utf-8")))


if __name__ == "__main__":
    app()
