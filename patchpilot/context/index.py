"""Repo-wide symbol index: definitions and references, in SQLite.

This is the thing that makes the API-contract pass possible. When a diff changes
`def compute_fee(amount, rate)` into `def compute_fee(amount, rate, currency)`, a
diff-only reviewer can observe that a parameter was added and nothing more. With an index
it becomes mechanical: look up every reference to `compute_fee`, read the call sites, and
report the ones that now pass too few arguments — citing exact `file:line`.

**Resolution here is name-based, and that is a deliberate, documented limitation.** Real
resolution means import graphs, module systems, re-exports, `__init__.py` shims, TypeScript
path aliases and dynamic dispatch — a language server per language. Name matching costs one
tree-sitter query and gets the common case right; it is wrong in two directions:

- *false callers*: two unrelated functions share a name (`get`, `run`, `handle`), so a
  reference to one looks like a reference to the other.
- *missed callers*: aliased imports (`from pricing import compute_fee as fee`) and dynamic
  dispatch are invisible.

Both are mitigated rather than solved. Every reference carries an `import_supported` flag —
whether the referencing file actually mentions the defining module — and the pass is told
to treat unsupported references as weaker evidence. Ambiguity is *reported*, not hidden:
`references_to` returns how many distinct definitions share the name, so a finding about a
symbol named `run` can be de-rated instead of asserted with false confidence.
"""

from __future__ import annotations

import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from patchpilot.context.parser import ParsedFile, parse_file, run_query
from patchpilot.logging import get_logger
from patchpilot.vcs.diff import language_for, skip_reason

log = get_logger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS symbols (
    name           TEXT NOT NULL,
    qualified_name TEXT NOT NULL,
    kind           TEXT NOT NULL,
    path           TEXT NOT NULL,
    language       TEXT NOT NULL,
    parent         TEXT,
    start_line     INTEGER NOT NULL,
    end_line       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_symbols_path ON symbols(path);

CREATE TABLE IF NOT EXISTS refs (
    name     TEXT NOT NULL,
    path     TEXT NOT NULL,
    line     INTEGER NOT NULL,
    kind     TEXT NOT NULL,
    language TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_refs_name ON refs(name);

CREATE TABLE IF NOT EXISTS file_tokens (
    path  TEXT NOT NULL,
    token TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tokens_path ON file_tokens(path);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

#: Reference-extraction queries. Calls and constructions only — a bare mention of a name
#: in a type annotation is not a caller and would flood the results.
_REFERENCE_QUERIES: dict[str, str] = {
    "python": """
    (call function: (identifier) @call)
    (call function: (attribute attribute: (identifier) @call))
    (decorator (identifier) @call)
    """,
    "typescript": """
    (call_expression function: (identifier) @call)
    (call_expression function: (member_expression property: (property_identifier) @call))
    (new_expression constructor: (identifier) @call)
    """,
    "javascript": """
    (call_expression function: (identifier) @call)
    (call_expression function: (member_expression property: (property_identifier) @call))
    (new_expression constructor: (identifier) @call)
    """,
}
_REFERENCE_QUERIES["tsx"] = _REFERENCE_QUERIES["typescript"]

#: Module-ish tokens per file, used only to judge whether a reference is import-supported.
_IMPORT_QUERIES: dict[str, str] = {
    "python": """
    (import_statement name: (dotted_name) @module)
    (import_from_statement module_name: (dotted_name) @module)
    (import_from_statement name: (dotted_name) @symbol)
    (aliased_import alias: (identifier) @symbol)
    """,
    "typescript": """
    (import_statement source: (string) @module)
    (import_specifier name: (identifier) @symbol)
    (import_clause (identifier) @symbol)
    """,
    "javascript": """
    (import_statement source: (string) @module)
    (import_specifier name: (identifier) @symbol)
    (import_clause (identifier) @symbol)
    """,
}
_IMPORT_QUERIES["tsx"] = _IMPORT_QUERIES["typescript"]


#: TypeScript, TSX and JavaScript call each other freely, so they resolve as one family.
#: Python does not participate in that, and a Python/TS name collision is guaranteed noise.
_LANGUAGE_FAMILIES: dict[str, tuple[str, ...]] = {
    "python": ("python",),
    "typescript": ("typescript", "tsx", "javascript"),
    "tsx": ("typescript", "tsx", "javascript"),
    "javascript": ("typescript", "tsx", "javascript"),
}


def _language_family(language: str | None) -> tuple[str, ...]:
    if language is None:
        return ()
    return _LANGUAGE_FAMILIES.get(language, (language,))


@dataclass(frozen=True)
class Definition:
    name: str
    qualified_name: str
    kind: str
    path: str
    language: str
    start_line: int
    end_line: int
    parent: str | None


@dataclass(frozen=True)
class Reference:
    name: str
    path: str
    line: int
    kind: str
    #: The referencing file mentions the defining module or imports this name. A reference
    #: without support is weaker evidence, not proof of absence — a same-package call
    #: needs no import at all.
    import_supported: bool = False


@dataclass
class ReferenceResult:
    """References to a name, plus how ambiguous that name is.

    `definition_count` is the honest part. Three definitions named `run` means a caller
    list that cannot be trusted, and the pass should say so rather than cite a file:line
    with false precision.
    """

    name: str
    references: list[Reference]
    definition_count: int

    @property
    def is_ambiguous(self) -> bool:
        return self.definition_count > 1

    @property
    def supported(self) -> list[Reference]:
        return [r for r in self.references if r.import_supported]


class SymbolIndex:
    def __init__(self, database: str | Path = ":memory:") -> None:
        self.database = str(database)
        self.conn = sqlite3.connect(self.database, check_same_thread=False)
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> SymbolIndex:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- building ------------------------------------------------------------

    def add_file(self, parsed: ParsedFile) -> None:
        self.conn.executemany(
            "INSERT INTO symbols (name, qualified_name, kind, path, language, parent, "
            "start_line, end_line) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    s.name,
                    s.qualified_name,
                    s.kind,
                    parsed.path,
                    parsed.language,
                    s.parent,
                    s.start_line,
                    s.end_line,
                )
                for s in parsed.symbols
            ],
        )

        references = extract_references(parsed)
        self.conn.executemany(
            "INSERT INTO refs (name, path, line, kind, language) VALUES (?, ?, ?, ?, ?)",
            [(r.name, r.path, r.line, r.kind, parsed.language) for r in references],
        )

        tokens = extract_import_tokens(parsed)
        self.conn.executemany(
            "INSERT INTO file_tokens (path, token) VALUES (?, ?)",
            [(parsed.path, token) for token in tokens],
        )

    def commit(self) -> None:
        self.conn.commit()

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))
        self.conn.commit()

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])

    # --- querying ------------------------------------------------------------

    @property
    def symbol_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0])

    @property
    def reference_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM refs").fetchone()[0])

    @property
    def file_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(DISTINCT path) FROM symbols").fetchone()[0])

    def definitions_of(self, name: str) -> list[Definition]:
        rows = self.conn.execute(
            "SELECT name, qualified_name, kind, path, language, start_line, end_line, parent "
            "FROM symbols WHERE name = ? ORDER BY path, start_line",
            (name,),
        ).fetchall()
        return [
            Definition(
                name=r[0],
                qualified_name=r[1],
                kind=r[2],
                path=r[3],
                language=r[4],
                start_line=r[5],
                end_line=r[6],
                parent=r[7],
            )
            for r in rows
        ]

    def references_to(
        self,
        name: str,
        *,
        defining_path: str | None = None,
        language: str | None = None,
        limit: int = 50,
    ) -> ReferenceResult:
        """Call sites of `name`, excluding the file that defines it.

        `language` narrows both the callers and the ambiguity count to one language
        family. Without it a Python `checkout()` collides with a TypeScript `checkout()`
        in the same repo — a collision that cannot possibly be a real caller, and which
        would otherwise inflate `definition_count` and de-rate a perfectly good finding.
        TS/TSX/JS are treated as one family because they genuinely do call each other.
        """
        family = _language_family(language)

        definition_query = "SELECT COUNT(*) FROM symbols WHERE name = ?"
        definition_params: list[object] = [name]
        if family:
            definition_query += f" AND language IN ({','.join('?' * len(family))})"
            definition_params.extend(family)
        definition_count = int(self.conn.execute(definition_query, definition_params).fetchone()[0])

        query = "SELECT name, path, line, kind FROM refs WHERE name = ?"
        params: list[object] = [name]
        if defining_path is not None:
            query += " AND path != ?"
            params.append(defining_path)
        if family:
            query += f" AND language IN ({','.join('?' * len(family))})"
            params.extend(family)
        query += " ORDER BY path, line LIMIT ?"
        params.append(limit)

        rows = self.conn.execute(query, params).fetchall()
        support = self._import_support(name, defining_path, {r[1] for r in rows})
        references = [
            Reference(name=r[0], path=r[1], line=r[2], kind=r[3], import_supported=r[1] in support)
            for r in rows
        ]
        return ReferenceResult(name=name, references=references, definition_count=definition_count)

    def fan_in(self, name: str, *, defining_path: str | None = None, language: str | None = None) -> int:
        """How many places reference this name. Feeds the per-hunk risk score."""
        query = "SELECT COUNT(*) FROM refs WHERE name = ?"
        params: list[object] = [name]
        if defining_path is not None:
            query += " AND path != ?"
            params.append(defining_path)
        family = _language_family(language)
        if family:
            query += f" AND language IN ({','.join('?' * len(family))})"
            params.extend(family)
        return int(self.conn.execute(query, params).fetchone()[0])

    def imports_name(self, path: str, name: str) -> bool:
        """Does this file actually import `name`?

        Stronger than "references it": a method call `self.handle(x)` records a reference
        to `handle`, but `handle` is not in scope as a bare name. Anything generating code
        into a file needs the stricter question.
        """
        row = self.conn.execute(
            "SELECT 1 FROM file_tokens WHERE path = ? AND token = ? LIMIT 1", (path, name)
        ).fetchone()
        return row is not None

    def _import_support(
        self, name: str, defining_path: str | None, candidate_paths: set[str]
    ) -> set[str]:
        """Which candidate files plausibly import `name` or its defining module."""
        if not candidate_paths:
            return set()

        tokens = {name}
        if defining_path is not None:
            stem = PurePosixPath(defining_path).stem
            tokens.add(stem)
            tokens.add(PurePosixPath(defining_path).with_suffix("").as_posix())

        placeholders = ",".join("?" * len(candidate_paths))
        token_places = ",".join("?" * len(tokens))
        rows = self.conn.execute(
            # Interpolation here is placeholder COUNT only; every value is still bound.
            f"SELECT DISTINCT path FROM file_tokens WHERE path IN ({placeholders}) "
            f"AND token IN ({token_places})",
            [*candidate_paths, *tokens],
        ).fetchall()
        return {str(r[0]) for r in rows}


def extract_references(parsed: ParsedFile) -> list[Reference]:
    query_source = _REFERENCE_QUERIES.get(parsed.language)
    if query_source is None or not parsed.source:
        return []
    try:
        from patchpilot.context.parser import get_parser

        tree = get_parser(parsed.language).parse(parsed.source)
        captures = run_query(parsed.language, query_source, tree.root_node)
    except (ValueError, RecursionError) as exc:
        log.warning("index.reference_query_failed", path=parsed.path, error=str(exc)[:160])
        return []

    references: list[Reference] = []
    for capture_name, nodes in captures.items():
        for node in nodes:
            text = parsed.source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")
            if text:
                references.append(
                    Reference(
                        name=text,
                        path=parsed.path,
                        line=node.start_point[0] + 1,
                        kind=capture_name,
                    )
                )
    return references


def extract_import_tokens(parsed: ParsedFile) -> set[str]:
    """Module and symbol names this file imports, for the import-support check."""
    query_source = _IMPORT_QUERIES.get(parsed.language)
    if query_source is None or not parsed.source:
        return set()
    try:
        from patchpilot.context.parser import get_parser

        tree = get_parser(parsed.language).parse(parsed.source)
        captures = run_query(parsed.language, query_source, tree.root_node)
    except (ValueError, RecursionError):
        return set()

    tokens: set[str] = set()
    for nodes in captures.values():
        for node in nodes:
            raw = parsed.source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")
            raw = raw.strip("\"'")
            if not raw:
                continue
            tokens.add(raw)
            # `a.b.c` and `../lib/pricing` both contribute their leaf, which is what a
            # name-based match can actually use.
            tokens.update(part for part in raw.replace("\\", "/").split("/") if part)
            tokens.update(part for part in raw.split(".") if part)
    return tokens


def tracked_files(root: Path) -> list[Path] | None:
    """Files git tracks, or `None` when this is not a git checkout.

    Enumerating with `git ls-files` rather than `rglob` is what keeps the index to the
    repository's *own* code. The static skip-list catches `node_modules` and friends, but
    it cannot know about whatever a project has chosen to ignore — and the consequences
    are not merely cosmetic. Indexing this project's own checkout with rglob picked up
    the benchmark's cloned corpora: 339 files instead of 40, 37 seconds instead of 4, and
    `requests`' symbols competing with the repository's own in every name lookup, which
    silently makes real symbols look ambiguous and de-rates findings about them.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "--cached", "--other", "--exclude-standard"],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
            encoding="utf-8",
            errors="replace",
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return None
    # `--other --exclude-standard` also picks up new, not-yet-added files, which are
    # exactly the ones a pull request is about.
    return [root / line for line in result.stdout.splitlines() if line.strip()]


def build_index(
    root: Path,
    *,
    database: str | Path = ":memory:",
    max_files: int = 5000,
    max_file_bytes: int = 1_000_000,
) -> SymbolIndex:
    """Walk a checkout and index every source file we can parse.

    Bounded on purpose. A monorepo would otherwise turn a 90-second review into a
    multi-minute one, and the caps are logged so a partial index is never mistaken for a
    complete one.
    """
    index = SymbolIndex(database)
    indexed = 0
    skipped = 0

    candidates = tracked_files(root)
    if candidates is None:
        candidates = sorted(root.rglob("*"))

    for path in candidates:
        if indexed >= max_files:
            log.warning("index.file_cap_reached", cap=max_files)
            break
        if not path.is_file():
            continue

        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            continue
        if skip_reason(relative) is not None:
            continue
        language = language_for(relative)
        if language is None:
            continue
        if path.stat().st_size > max_file_bytes:
            skipped += 1
            continue

        try:
            source = path.read_bytes()
        except OSError:
            skipped += 1
            continue

        index.add_file(parse_file(relative, source, language))
        indexed += 1

    index.commit()
    index.set_meta("indexed_files", str(indexed))
    index.set_meta("skipped_files", str(skipped))
    log.info(
        "index.built",
        files=indexed,
        skipped=skipped,
        symbols=index.symbol_count,
        references=index.reference_count,
    )
    return index
