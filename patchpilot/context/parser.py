"""tree-sitter parsing: turning a file into symbols, and a hunk into its enclosing symbol.

This is the layer diff-only reviewers do not have. A hunk on its own is a handful of lines
with no indication of what function they belong to, what that function promises, or who
depends on it. Resolving the enclosing symbol is what turns "line 214 changed" into
"`Account.withdraw` changed", which is the unit every other part of the system reasons in.

Two properties matter more than completeness:

**Parsing must never raise.** Files arriving here are mid-edit, in four languages, and
sometimes not the language their extension claims. tree-sitter is error-tolerant by
design — it returns a tree with ERROR nodes rather than refusing — and that is exactly the
behaviour wanted: a syntactically broken file is still worth reviewing, and is arguably
the file that most needs reviewing.

**Queries are per-language, the interface is not.** Python's `function_definition` and
TypeScript's `method_definition` are different node types reached by different field
names, but everything downstream only ever sees a `Symbol`.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from functools import lru_cache

import tree_sitter_javascript as ts_javascript
import tree_sitter_python as ts_python
import tree_sitter_typescript as ts_typescript
from tree_sitter import Language, Node, Parser, Query, QueryCursor

from patchpilot.logging import get_logger

log = get_logger(__name__)

_LANGUAGE_FACTORIES = {
    "python": ts_python.language,
    "typescript": ts_typescript.language_typescript,
    "tsx": ts_typescript.language_tsx,
    "javascript": ts_javascript.language,
}

#: Parsers are not thread-safe and passes run concurrently, so each thread gets its own.
_local = threading.local()


@lru_cache(maxsize=8)
def get_language(name: str) -> Language:
    factory = _LANGUAGE_FACTORIES.get(name)
    if factory is None:
        raise ValueError(f"unsupported language {name!r}; known: {sorted(_LANGUAGE_FACTORIES)}")
    return Language(factory())


def get_parser(name: str) -> Parser:
    parsers: dict[str, Parser] = getattr(_local, "parsers", None) or {}
    if name not in parsers:
        parsers[name] = Parser(get_language(name))
        _local.parsers = parsers
    return parsers[name]


#: Node types that constitute a named, reviewable symbol, per language.
_SYMBOL_NODES: dict[str, frozenset[str]] = {
    "python": frozenset({"function_definition", "class_definition"}),
    "typescript": frozenset(
        {
            "function_declaration",
            "generator_function_declaration",
            "method_definition",
            "class_declaration",
            "interface_declaration",
            "type_alias_declaration",
            "abstract_class_declaration",
        }
    ),
    "javascript": frozenset(
        {"function_declaration", "generator_function_declaration", "method_definition", "class_declaration"}
    ),
}
_SYMBOL_NODES["tsx"] = _SYMBOL_NODES["typescript"]

#: Node types that hold a symbol but take their name from a parent binding, e.g.
#: `const handler = (req) => {...}` — the arrow function itself is anonymous.
_ANONYMOUS_CALLABLES = frozenset({"arrow_function", "function_expression", "function"})


@dataclass(frozen=True)
class Symbol:
    """A named definition in a file."""

    name: str
    kind: str
    #: 1-based, inclusive — matching how diffs and GitHub count.
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    #: Enclosing class or module-level owner, if any. `Account.withdraw` reads better
    #: than `withdraw` when a repo has nine methods with that name.
    parent: str | None = None

    @property
    def qualified_name(self) -> str:
        return f"{self.parent}.{self.name}" if self.parent else self.name

    def contains_line(self, line: int) -> bool:
        return self.start_line <= line <= self.end_line

    @property
    def line_count(self) -> int:
        return self.end_line - self.start_line + 1


@dataclass
class ParsedFile:
    path: str
    language: str
    source: bytes
    symbols: list[Symbol] = field(default_factory=list)
    #: True when tree-sitter recovered from a syntax error. Not fatal — recorded so a
    #: surprising context bundle can be explained.
    has_errors: bool = False

    def text_of(self, symbol: Symbol) -> str:
        return self.source[symbol.start_byte : symbol.end_byte].decode("utf-8", errors="replace")

    def enclosing_symbol(self, line: int) -> Symbol | None:
        """The innermost symbol containing `line`.

        Innermost, not outermost: for a change inside a method of a class, the method is
        the useful unit. The class is usually far too large to include and its name is
        already carried on the method as `parent`.
        """
        candidates = [s for s in self.symbols if s.contains_line(line)]
        if not candidates:
            return None
        return min(candidates, key=lambda s: (s.line_count, s.start_line))

    def symbols_named(self, name: str) -> list[Symbol]:
        return [s for s in self.symbols if s.name == name]


def parse_file(path: str, source: bytes, language: str) -> ParsedFile:
    """Parse and extract symbols. Never raises on malformed input."""
    parsed = ParsedFile(path=path, language=language, source=source)
    try:
        tree = get_parser(language).parse(source)
    except (ValueError, RecursionError) as exc:
        # An unsupported language or pathological nesting: degrade to no symbols rather
        # than losing the file from the review entirely.
        log.warning("parser.failed", path=path, language=language, error=str(exc)[:160])
        return parsed

    parsed.has_errors = tree.root_node.has_error
    parsed.symbols = _collect_symbols(tree.root_node, language, source)
    return parsed


def _collect_symbols(root: Node, language: str, source: bytes) -> list[Symbol]:
    wanted = _SYMBOL_NODES.get(language, frozenset())
    symbols: list[Symbol] = []

    def visit(node: Node, parent_name: str | None) -> None:
        name: str | None = None
        if node.type in wanted:
            name = _name_of(node, source)
            if name:
                symbols.append(
                    Symbol(
                        name=name,
                        kind=node.type,
                        start_line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        start_byte=node.start_byte,
                        end_byte=node.end_byte,
                        parent=parent_name,
                    )
                )
        elif node.type in _ANONYMOUS_CALLABLES:
            bound = _bound_name(node, source)
            if bound:
                symbols.append(
                    Symbol(
                        name=bound,
                        kind=node.type,
                        start_line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                        start_byte=node.start_byte,
                        end_byte=node.end_byte,
                        parent=parent_name,
                    )
                )
                name = bound

        # Only container types become the parent scope. A function nested in a function
        # is a closure, and naming it `outer.inner` implies a relationship that does not
        # exist for callers.
        next_parent = name if node.type in _CONTAINER_NODES else parent_name
        for child in node.children:
            visit(child, next_parent)

    visit(root, None)
    return symbols


_CONTAINER_NODES = frozenset(
    {"class_definition", "class_declaration", "abstract_class_declaration", "interface_declaration"}
)


def _name_of(node: Node, source: bytes) -> str | None:
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return None
    return source[name_node.start_byte : name_node.end_byte].decode("utf-8", errors="replace")


def _bound_name(node: Node, source: bytes) -> str | None:
    """Name of the binding an anonymous callable is assigned to.

    `export const handleRequest = async (req) => {...}` is a symbol every bit as much as a
    `function` declaration, and in modern TypeScript it is the *common* form — missing it
    would leave most of a React or Express codebase with no resolvable enclosing symbol.
    """
    parent = node.parent
    while parent is not None and parent.type in {"parenthesized_expression", "as_expression"}:
        parent = parent.parent
    if parent is None:
        return None

    if parent.type in {"variable_declarator", "assignment", "public_field_definition", "pair"}:
        for field_name in ("name", "left", "key"):
            target = parent.child_by_field_name(field_name)
            if target is not None and target.type in {
                "identifier",
                "property_identifier",
                "shorthand_property_identifier",
            }:
                return source[target.start_byte : target.end_byte].decode("utf-8", errors="replace")
    return None


@lru_cache(maxsize=32)
def _compiled_query(language: str, source: str) -> Query:
    return Query(get_language(language), source)


def run_query(language: str, query_source: str, node: Node) -> dict[str, list[Node]]:
    """Execute a tree-sitter query, returning capture name -> nodes."""
    cursor = QueryCursor(_compiled_query(language, query_source))
    return dict(cursor.captures(node))
