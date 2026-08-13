"""Building the benchmark corpus: seeded-bug cases and clean controls.

Two populations, measuring two different things, and both are necessary.

**Seeded cases** measure recall. A healthy file from a real repository is mutated by one
operator, and the diff between original and mutated is presented as a pull request. We know
exactly what is wrong and where, so a finding either lands on it or does not.

**Clean cases** measure precision, and they are the harder and more important half. Recall
on planted bugs is easy to make look good — a reviewer that comments on everything scores
100%. What separates a usable reviewer from an ignorable one is what it does on a diff
with nothing wrong in it. Clean cases are real commits from the same repositories, taken
as-is: every finding on one is a candidate false positive.

Clean cases are *assumed*-clean, not proven-clean, and that assumption is stated wherever
the precision number is reported. A merged commit from a maintained project is the best
available proxy for "code a reviewer approved", but it is a proxy.
"""

from __future__ import annotations

import json
import random
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

from bench.mutations import Mutation, apply_candidate, candidates_for
from patchpilot.logging import get_logger
from patchpilot.vcs.diff import language_for, skip_reason

log = get_logger(__name__)


@dataclass(frozen=True)
class RepoSpec:
    name: str
    url: str
    #: Pinned so the corpus is reproducible. A benchmark whose inputs move cannot detect
    #: its own regressions.
    ref: str
    language: str
    license: str


#: Small, permissively-licensed, genuinely-used projects. Kept small on purpose: a shallow
#: clone of each has to fit in a CI job, and the point is a variety of real code rather
#: than a large volume of it.
DEFAULT_REPOS: list[RepoSpec] = [
    RepoSpec("click", "https://github.com/pallets/click", "8.1.7", "python", "BSD-3-Clause"),
    RepoSpec("requests", "https://github.com/psf/requests", "v2.31.0", "python", "Apache-2.0"),
    RepoSpec("ky", "https://github.com/sindresorhus/ky", "v1.2.0", "typescript", "MIT"),
    # Added for the cross-file population, which is much scarcer than single-node
    # mutations: a case only exists where a call to a repo-local, non-variadic function
    # passes exactly its required number of arguments. Three repos yielded nine.
    RepoSpec("jinja", "https://github.com/pallets/jinja", "3.1.6", "python", "BSD-3-Clause"),
    RepoSpec("httpx", "https://github.com/encode/httpx", "0.28.1", "python", "BSD-3-Clause"),
    RepoSpec("got", "https://github.com/sindresorhus/got", "v15.1.0", "typescript", "MIT"),
    RepoSpec("p-queue", "https://github.com/sindresorhus/p-queue", "v9.3.3", "typescript", "MIT"),
]


@dataclass
class Case:
    """One benchmark case: a diff, and the truth about it."""

    case_id: str
    repo: str
    path: str
    language: str
    diff: str
    #: `None` for a clean control.
    mutation: Mutation | None = None
    #: Working tree the reviewer should index, i.e. the repo with the mutation applied.
    worktree: str = ""
    #: For a clean case, the commit whose diff this is. The working tree must be moved to
    #: it before reviewing: HEAD contains this commit *and everything after it*, so the
    #: context arm would otherwise be shown code from the future of its own diff.
    revision: str | None = None

    @property
    def is_seeded(self) -> bool:
        return self.mutation is not None

    def to_json(self) -> dict[str, object]:
        return {
            "case_id": self.case_id,
            "repo": self.repo,
            "path": self.path,
            "language": self.language,
            "seeded": self.is_seeded,
            "mutation": asdict(self.mutation) if self.mutation else None,
        }


@dataclass
class Corpus:
    cases: list[Case] = field(default_factory=list)
    #: Operators that matched nothing anywhere in the corpus — a genuine gap in coverage,
    #: usually because the construct does not occur in these repositories.
    unavailable_operators: list[str] = field(default_factory=list)
    #: Operators that had candidates but were not picked, because the corpus is smaller
    #: than the operator set. NOT the same fact as the above, and reported separately:
    #: "this bug class does not appear in these repos" and "we did not get round to it"
    #: lead to different readings of the bug-class table.
    unselected_operators: list[str] = field(default_factory=list)

    @property
    def seeded(self) -> list[Case]:
        return [c for c in self.cases if c.is_seeded]

    @property
    def clean(self) -> list[Case]:
        return [c for c in self.cases if not c.is_seeded]


def clone(spec: RepoSpec, into: Path) -> Path:
    """Shallow-clone a pinned ref. Reuses an existing checkout."""
    target = into / spec.name
    if (target / ".git").is_dir():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--depth", "1", "--branch", spec.ref, spec.url, str(target)],
        check=True,
        capture_output=True,
        text=True,
        timeout=300,
    )
    return target


def source_files(root: Path, language: str, *, max_bytes: int = 60_000) -> list[Path]:
    """Reviewable source files, excluding tests and anything on the skip list.

    Tests are excluded as mutation targets because a defect seeded into a test file is a
    broken test, not a defect a reviewer should catch in production code — and because the
    tests-pass would legitimately comment on it for unrelated reasons, muddying the score.
    """
    from patchpilot.context.builder import is_test_path

    out: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if skip_reason(relative) is not None or is_test_path(relative):
            continue
        if language_for(relative) != language:
            continue
        try:
            if path.stat().st_size > max_bytes or path.stat().st_size < 400:
                continue
        except OSError:
            continue
        out.append(path)
    return out


def make_diff(path: str, before: str, after: str, *, context: int = 4) -> str:
    """A unified diff in the exact shape GitHub produces."""
    import difflib

    lines = list(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            n=context,
        )
    )
    if not lines:
        return ""
    header = f"diff --git a/{path} b/{path}\nindex 0000000..1111111 100644\n"
    return header + "".join(lines)


def build_seeded_cases(
    spec: RepoSpec,
    root: Path,
    *,
    target: int,
    rng: random.Random,
    operators: list[str] | None = None,
) -> tuple[list[Case], set[str], set[str]]:
    """Seed `target` defects into distinct files. Returns (cases, selected, available)."""
    cases: list[Case] = []
    used: set[str] = set()
    available: set[str] = set()
    files = source_files(root, spec.language)
    rng.shuffle(files)

    for path in files:
        relative = path.relative_to(root).as_posix()
        try:
            source = path.read_bytes()
        except OSError:
            continue

        options = candidates_for(source, spec.language, operators)
        available.update(candidate[3] for candidate in options)
        # Availability is surveyed across EVERY file, not just the ones that end up
        # seeded — otherwise "this operator matched nothing" would really mean "we
        # stopped looking once we had enough cases".
        if len(cases) >= target:
            continue
        if not options:
            continue

        # One mutation per file, and spread across operators rather than taking whatever
        # is most common — otherwise `change_numeric_literal` dominates the corpus purely
        # because integers are everywhere, and the headline recall becomes a measurement
        # of one operator.
        by_operator: dict[str, list[tuple[int, int, str, str, str]]] = {}
        for candidate in options:
            by_operator.setdefault(candidate[3], []).append(candidate)
        rarest = min(by_operator, key=lambda name: (name in used, len(by_operator[name])))
        chosen = rng.choice(by_operator[rarest])

        result = apply_candidate(source, chosen, relative)
        diff = make_diff(relative, source.decode("utf-8", errors="replace"), result.source)
        if not diff.strip():
            continue

        used.add(result.mutation.operator)
        cases.append(
            Case(
                case_id=f"{spec.name}-seed-{len(cases):03d}",
                repo=spec.name,
                path=relative,
                language=spec.language,
                diff=diff,
                mutation=result.mutation,
            )
        )
    return cases, used, available


def build_clean_cases(spec: RepoSpec, root: Path, *, target: int, rng: random.Random) -> list[Case]:
    """Real commits from the repository's own history, used as-is.

    A shallow clone has one commit, so history is deepened only as far as needed. If that
    fails (no network, or a repo with genuinely one commit), the caller gets fewer clean
    cases and the report says so — a precision figure computed on three diffs would be
    worse than none.
    """
    try:
        subprocess.run(
            ["git", "fetch", "--deepen", str(target * 3)],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        log.warning("corpus.deepen_failed", repo=spec.name, error=str(exc)[:160])

    try:
        revisions = subprocess.run(
            ["git", "rev-list", "--no-merges", "-n", str(target * 3), "HEAD"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        ).stdout.split()
    except subprocess.CalledProcessError:
        return []

    cases: list[Case] = []
    for revision in revisions:
        if len(cases) >= target:
            break
        try:
            diff = subprocess.run(
                ["git", "show", "--format=", "--unified=4", revision],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            ).stdout
        except subprocess.CalledProcessError:
            continue

        if not diff.strip() or len(diff) > 20_000:
            continue
        # Only commits that touch code we can actually review; a docs-only commit would
        # score a free "no findings" and flatter the precision number.
        from patchpilot.vcs.diff import DiffParseError, parse_diff

        try:
            parsed = parse_diff(diff)
        except DiffParseError:
            continue
        reviewable = [f for f in parsed.reviewable if f.language == spec.language]
        if not reviewable or parsed.total_changed_lines > 120:
            continue

        cases.append(
            Case(
                case_id=f"{spec.name}-clean-{len(cases):03d}",
                repo=spec.name,
                path=reviewable[0].path,
                language=spec.language,
                diff=diff,
                revision=revision,
            )
        )
    del rng
    return cases


def build_corpus(
    repos: list[RepoSpec],
    workdir: Path,
    *,
    seeded_per_repo: int = 20,
    clean_per_repo: int = 10,
    seed: int = 20260809,
    operators: list[str] | None = None,
) -> Corpus:
    from bench.mutations import OPERATOR_NAMES

    rng = random.Random(seed)
    corpus = Corpus()
    used_operators: set[str] = set()
    available_operators: set[str] = set()

    for spec in repos:
        root = clone(spec, workdir)
        seeded, used, available = build_seeded_cases(
            spec, root, target=seeded_per_repo, rng=rng, operators=operators
        )
        used_operators |= used
        available_operators |= available
        clean = build_clean_cases(spec, root, target=clean_per_repo, rng=rng)
        for case in seeded + clean:
            case.worktree = str(root)
        corpus.cases.extend(seeded)
        corpus.cases.extend(clean)
        log.info("corpus.repo_built", repo=spec.name, seeded=len(seeded), clean=len(clean))

    corpus.unavailable_operators = sorted(set(OPERATOR_NAMES) - available_operators)
    corpus.unselected_operators = sorted(available_operators - used_operators)
    if corpus.unavailable_operators:
        log.warning("corpus.operators_unavailable", operators=corpus.unavailable_operators)
    if corpus.unselected_operators:
        log.info("corpus.operators_unselected", operators=corpus.unselected_operators)
    return corpus


def save_corpus(corpus: Corpus, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "cases": [c.to_json() for c in corpus.cases],
                "seeded": len(corpus.seeded),
                "clean": len(corpus.clean),
                "unavailable_operators": corpus.unavailable_operators,
                "unselected_operators": corpus.unselected_operators,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
