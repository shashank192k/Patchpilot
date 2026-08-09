"""Assembling repository context for a group of changed files.

The output of this module is the entire difference between PatchPilot and a script that
pipes a diff into a chat model. Everything here answers questions the diff cannot:

- *What is this code?* The enclosing symbol, in full, from the head revision. A hunk shows
  three changed lines; the function shows what those lines were supposed to do.
- *Who depends on it?* Call sites of every changed symbol, with exact `file:line`. This is
  the only reason the API-contract pass can exist.
- *What does it call?* Signatures of repo-local callees, so a changed argument can be
  checked against the thing receiving it.
- *Is it tested?* Which test files exercise the changed symbols — the tests pass reports on
  changed logic whose tests did not move.
- *What are the house rules?* Read from the repo's own config, never asserted.

Everything is priority-ordered and fitted to a token budget, because context is not free
and the failure mode of "include everything" is a truncated prompt that silently loses the
most important section.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from patchpilot.context.bundle import ContextBundle, ContextSection, Priority, assemble
from patchpilot.context.conventions import ConventionPack, load_conventions
from patchpilot.context.index import SymbolIndex
from patchpilot.context.parser import ParsedFile, Symbol, parse_file
from patchpilot.llm.tokens import estimate_tokens
from patchpilot.logging import get_logger
from patchpilot.vcs.diff import FileDiff, language_for

log = get_logger(__name__)

#: Directories whose contents are tests, whatever the files inside are called.
_TEST_DIRS = frozenset({"tests", "test", "__tests__", "spec", "e2e"})
#: Filename shapes that mark a test. Anchored, NOT substring-matched: `test_` appears
#: inside `latest_prices.py` ("la-test_-prices"), and treating that as a test file would
#: quietly report a source file as its own test coverage.
_TEST_FILENAME = re.compile(
    r"""
    ^test[_.]              # test_foo.py, test.foo.ts
  | [_.]test\.[a-z]+$      # foo_test.py, App.test.tsx
  | [_.]spec\.[a-z]+$      # App.spec.ts
  | ^conftest\.py$
    """,
    re.IGNORECASE | re.VERBOSE,
)

#: A symbol longer than this is summarised rather than included whole. A 600-line function
#: would eat the entire budget and is exactly the kind of code a reviewer skims anyway.
MAX_SYMBOL_LINES = 120
MAX_CALLERS_PER_SYMBOL = 8
MAX_CALLEE_SIGNATURES = 10
CALLER_SNIPPET_LINES = 3


def is_test_path(path: str) -> bool:
    """Is this file a test? Judged on path segments, never on substrings."""
    parts = PurePosixPath(path.replace("\\", "/")).parts
    if any(part.lower() in _TEST_DIRS for part in parts[:-1]):
        return True
    return bool(parts) and bool(_TEST_FILENAME.search(parts[-1]))


@dataclass
class ChangedSymbol:
    """A symbol this diff touches, and what the repo knows about it."""

    symbol: Symbol
    file_path: str
    language: str
    source: str
    fan_in: int = 0
    ambiguous: bool = False


@dataclass
class RepoContextBuilder:
    """Builds context from a checkout plus a prebuilt symbol index."""

    root: Path
    index: SymbolIndex
    conventions: ConventionPack | None = None
    #: Optional semantic layer. Absent unless the `semantic` extra is installed AND
    #: enabled — its value is measured in the Phase 4 ablation rather than assumed.
    neighbours: object | None = None
    _parsed_cache: dict[str, ParsedFile] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if self.conventions is None:
            self.conventions = load_conventions(self.root)

    # --- public API ----------------------------------------------------------

    def build(self, files: list[FileDiff], budget_tokens: int) -> ContextBundle:
        if budget_tokens <= 0:
            return ContextBundle(dropped=[("all", "no context budget")])

        changed = self.changed_symbols(files)
        sections: list[ContextSection] = []

        enclosing = self._render_enclosing(changed)
        if enclosing:
            sections.append(
                ContextSection(
                    label="ENCLOSING_SYMBOLS",
                    content=enclosing,
                    priority=Priority.ENCLOSING_SYMBOL,
                    provenance="tree-sitter, head revision",
                )
            )

        callers = self._render_callers(changed)
        if callers:
            sections.append(
                ContextSection(
                    label="CALLERS_OF_CHANGED_SYMBOLS",
                    content=callers,
                    priority=Priority.CALLERS,
                    provenance="symbol index (name-based resolution)",
                )
            )

        callees = self._render_callees(files, changed)
        if callees:
            sections.append(
                ContextSection(
                    label="CALLEE_SIGNATURES",
                    content=callees,
                    priority=Priority.CALLEES,
                    provenance="symbol index",
                )
            )

        tests = self._render_tests(changed)
        if tests:
            sections.append(
                ContextSection(
                    label="RELATED_TESTS",
                    content=tests,
                    priority=Priority.RELATED_TESTS,
                    provenance="symbol index, test-path heuristic",
                )
            )

        assert self.conventions is not None
        conventions = self.conventions.render()
        if conventions:
            sections.append(
                ContextSection(
                    label="PROJECT_CONVENTIONS",
                    content=conventions,
                    priority=Priority.CONVENTIONS,
                    provenance="repository configuration",
                )
            )

        similar = self._render_similar(changed)
        if similar:
            sections.append(
                ContextSection(
                    label="SIMILAR_CODE_IN_THIS_REPO",
                    content=similar,
                    priority=Priority.SIMILAR_CODE,
                    provenance="embedding neighbours",
                )
            )

        return assemble(sections, budget_tokens)

    def changed_symbols(self, files: list[FileDiff]) -> list[ChangedSymbol]:
        """Resolve every changed line to the symbol that encloses it, deduplicated."""
        found: dict[tuple[str, str, int], ChangedSymbol] = {}

        for file_diff in files:
            language = file_diff.language or language_for(file_diff.path)
            if language is None:
                continue
            parsed = self._parse(file_diff.path, language)
            if parsed is None:
                continue

            for line in sorted(file_diff.changed_line_numbers):
                symbol = parsed.enclosing_symbol(line)
                if symbol is None:
                    continue
                key = (file_diff.path, symbol.name, symbol.start_line)
                if key in found:
                    continue
                found[key] = ChangedSymbol(
                    symbol=symbol,
                    file_path=file_diff.path,
                    language=language,
                    source=parsed.text_of(symbol),
                    fan_in=self.index.fan_in(
                        symbol.name, defining_path=file_diff.path, language=language
                    ),
                    ambiguous=self.index.references_to(
                        symbol.name, defining_path=file_diff.path, language=language, limit=1
                    ).is_ambiguous,
                )

        # Highest fan-in first: the symbol forty places depend on is the one whose change
        # matters most, and it should survive truncation.
        return sorted(found.values(), key=lambda c: (-c.fan_in, c.file_path, c.symbol.start_line))

    def risk_multiplier(self, file_diff: FileDiff) -> float:
        """Blast radius of a file's changes, for prioritising which files get reviewed."""
        symbols = self.changed_symbols([file_diff])
        if not symbols:
            return 1.0
        return 1.0 + max(c.fan_in for c in symbols) / 10.0

    # --- section renderers ---------------------------------------------------

    def _render_enclosing(self, changed: list[ChangedSymbol]) -> str:
        blocks: list[str] = []
        for item in changed:
            header = (
                f"# {item.file_path}:{item.symbol.start_line}-{item.symbol.end_line} "
                f"{item.symbol.qualified_name} ({item.symbol.kind})"
            )
            body = item.source
            if item.symbol.line_count > MAX_SYMBOL_LINES:
                lines = body.splitlines()
                head = "\n".join(lines[: MAX_SYMBOL_LINES // 2])
                tail = "\n".join(lines[-(MAX_SYMBOL_LINES // 4) :])
                body = f"{head}\n… [{item.symbol.line_count - MAX_SYMBOL_LINES} lines elided] …\n{tail}"
            blocks.append(f"{header}\n{body}")
        return "\n\n".join(blocks)

    def _render_callers(self, changed: list[ChangedSymbol]) -> str:
        blocks: list[str] = []
        for item in changed:
            result = self.index.references_to(
                item.symbol.name,
                defining_path=item.file_path,
                language=item.language,
                limit=MAX_CALLERS_PER_SYMBOL * 3,
            )
            if not result.references:
                continue

            # Import-supported callers first: they are the ones a finding can be asserted
            # about without hedging.
            ordered = result.supported + [r for r in result.references if not r.import_supported]
            shown = ordered[:MAX_CALLERS_PER_SYMBOL]

            lines = [f"# callers of {item.symbol.qualified_name} (defined in {item.file_path})"]
            if result.is_ambiguous:
                lines.append(
                    f"# CAUTION: {result.definition_count} symbols in this repository are named "
                    f"'{item.symbol.name}'. Resolution is name-based, so some of these call "
                    f"sites may belong to a different one. Do not assert a breakage you "
                    f"cannot see in the snippet."
                )
            for reference in shown:
                snippet = self._snippet(reference.path, reference.line)
                support = "" if reference.import_supported else "  [no import of this symbol found]"
                lines.append(f"\n{reference.path}:{reference.line}{support}\n{snippet}")
            if len(ordered) > len(shown):
                lines.append(f"\n… and {len(ordered) - len(shown)} more call site(s)")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    def _render_callees(self, files: list[FileDiff], changed: list[ChangedSymbol]) -> str:
        """Signatures of repo-local functions the changed code calls."""
        wanted: dict[str, str] = {}
        changed_names = {c.symbol.name for c in changed}

        for file_diff in files:
            language = file_diff.language or language_for(file_diff.path)
            if language is None:
                continue
            for hunk in file_diff.hunks:
                for line in hunk.added_lines:
                    for name in _identifiers_called(line.text):
                        if name in changed_names or name in wanted:
                            continue
                        definitions = [
                            d
                            for d in self.index.definitions_of(name)
                            if d.path != file_diff.path and _same_family(d.language, language)
                        ]
                        if len(definitions) != 1:
                            # Zero means not repo-local (a stdlib or package call, which
                            # we have nothing useful to say about); more than one means
                            # ambiguous, and a guessed signature is worse than none.
                            continue
                        definition = definitions[0]
                        signature = self._signature(definition.path, definition.start_line)
                        if signature:
                            wanted[name] = f"{definition.path}:{definition.start_line}  {signature}"
                    if len(wanted) >= MAX_CALLEE_SIGNATURES:
                        break

        if not wanted:
            return ""
        header = "# signatures of repository functions called by the changed lines"
        return header + "\n" + "\n".join(wanted[name] for name in sorted(wanted))

    def _render_tests(self, changed: list[ChangedSymbol]) -> str:
        lines: list[str] = []
        for item in changed:
            result = self.index.references_to(
                item.symbol.name, defining_path=item.file_path, language=item.language, limit=50
            )
            test_files = sorted({r.path for r in result.references if is_test_path(r.path)})
            if test_files:
                lines.append(f"{item.symbol.qualified_name}: exercised by {', '.join(test_files)}")
            else:
                lines.append(f"{item.symbol.qualified_name}: NO test file references this symbol")
        if not lines:
            return ""
        return "# test coverage of the changed symbols, by reference\n" + "\n".join(lines)

    def _render_similar(self, changed: list[ChangedSymbol]) -> str:
        if self.neighbours is None:
            return ""
        search = getattr(self.neighbours, "search", None)
        if search is None:
            return ""
        blocks: list[str] = []
        for item in changed[:3]:
            for hit in search(item.source, k=2, exclude_path=item.file_path):
                blocks.append(f"# {hit.path}:{hit.start_line} {hit.name}\n{hit.text}")
        if not blocks:
            return ""
        return (
            "# how this repository solves similar problems elsewhere\n"
            "# (use to judge consistency, not as evidence of a defect)\n" + "\n\n".join(blocks)
        )

    # --- file access ---------------------------------------------------------

    def _parse(self, path: str, language: str) -> ParsedFile | None:
        if path in self._parsed_cache:
            return self._parsed_cache[path]
        full = self.root / path
        try:
            source = full.read_bytes()
        except OSError:
            # The file exists in the diff but not in the checkout: a rename we did not
            # follow, or a shallow clone. Degrade rather than fail the review.
            log.info("context.file_unreadable", path=path)
            return None
        parsed = parse_file(path, source, language)
        self._parsed_cache[path] = parsed
        return parsed

    def _snippet(self, path: str, line: int, radius: int = CALLER_SNIPPET_LINES) -> str:
        try:
            text = (self.root / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return "    [file unavailable]"
        lines = text.splitlines()
        start = max(0, line - 1 - radius)
        end = min(len(lines), line + radius)
        return "\n".join(f"{n + 1:>5} | {lines[n]}" for n in range(start, end))

    def _signature(self, path: str, line: int) -> str:
        try:
            text = (self.root / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        lines = text.splitlines()
        if not 1 <= line <= len(lines):
            return ""
        # A signature can wrap across lines; take up to three and stop at the body.
        collected: list[str] = []
        for offset in range(3):
            if line - 1 + offset >= len(lines):
                break
            current = lines[line - 1 + offset].strip()
            collected.append(current)
            if current.endswith((":", "{")) or "=>" in current:
                break
        return " ".join(collected)[:300]


def _same_family(a: str, b: str) -> bool:
    js = {"typescript", "tsx", "javascript"}
    return a == b or ({a, b} <= js)


_CALL_PATTERN = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_CALL_NOISE = frozenset(
    {
        "if",
        "for",
        "while",
        "switch",
        "catch",
        "return",
        "print",
        "len",
        "str",
        "int",
        "float",
        "bool",
        "list",
        "dict",
        "set",
        "tuple",
        "range",
        "super",
        "type",
        "isinstance",
        "function",
        "await",
        "typeof",
        "require",
        "console",
    }
)


def _identifiers_called(text: str) -> list[str]:
    """Names that look like calls on a changed line.

    A regex rather than a parse: this runs on a single diff line, which is frequently not
    a valid statement on its own. Over-matching is harmless — every candidate is then
    looked up in the index, and anything not defined in this repository is discarded.
    """
    return [name for name in _CALL_PATTERN.findall(text) if name not in _CALL_NOISE]


def estimate_context_cost(bundle: ContextBundle) -> int:
    return sum(estimate_tokens(section.content) for section in bundle.sections)


def relative_to_root(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return PurePosixPath(path.as_posix()).name
