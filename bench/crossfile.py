"""Cross-file mutation: defects whose evidence is NOT in the changed file.

The first benchmark found no recall difference between the context-aware and diff-only
arms, and the per-class table showed why: a single-node mutation is *locally visible*. A
flipped `>` or an inverted `==` is right there in the diff, so repository context has
nothing to add. Every self-contained operator scored ~1.00 in both arms. That is a
limitation of mutation testing as a method, not a property of the reviewer.

This module builds the population that was missing. Each mutation edits a **call site** so
that the changed line, read on its own, is perfectly plausible:

    -    total = compute_fee(order.subtotal, rate)
    +    total = compute_fee(order.subtotal)

Nothing about that diff is suspicious. `compute_fee` might well have a default for its
second parameter. The only way to know it does not is to read the definition — which lives
in another file, and which only the context arm is given.

That makes this the fair test of the claim the whole architecture rests on. Its answer key
is mechanically verified rather than assumed: the callee is resolved through the symbol
index, its parameters are counted from its own AST, and a case is only emitted when
removing the argument provably makes the call invalid.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from bench.corpus import Case, RepoSpec, make_diff, source_files
from bench.mutations import Mutation, keywords_for
from patchpilot.context.index import SymbolIndex
from patchpilot.context.parser import get_parser, parse_file, run_query
from patchpilot.logging import get_logger

log = get_logger(__name__)

#: Whole call nodes only — the name and the argument list are then read off each node by
#: FIELD, never by zipping capture lists.
#:
#: The first version captured `@name` and `@args` from two alternative patterns and zipped
#: them. Captures from a multi-pattern query arrive as independent lists with no guarantee
#: of correspondence, so a name from one call was paired with the arguments of another:
#: the mutation was applied at line 99 while the answer key recorded line 73, and the
#: whole corpus was quietly measuring nothing. Reading fields off one node cannot drift.
_CALL_QUERIES = {
    "python": "(call) @call",
    "typescript": "(call_expression) @call",
}
_CALL_QUERIES["tsx"] = _CALL_QUERIES["typescript"]
_CALL_QUERIES["javascript"] = _CALL_QUERIES["typescript"]

#: More than a handful from one file would concentrate the corpus on whichever module
#: happens to call the most repo-local helpers.
MAX_CASES_PER_FILE = 3


@dataclass(frozen=True)
class Signature:
    """What a callee requires, counted from its own definition."""

    name: str
    path: str
    line: int
    required: int
    optional: int
    #: Accepts variadic POSITIONAL arguments (`*args`, `...rest`). When true, dropping an
    #: argument does not break the call and no case may be built from it.
    #:
    #: An audit of the first cross-file corpus found 4 of 15 answer keys wrong for exactly
    #: this reason: `click.option(*param_decls, ...)` happily takes any number of
    #: arguments, so "this call is now missing a required argument" was simply false, and
    #: the reviewer would have been scored on catching a bug that was not there.
    #:
    #: `**kwargs` is deliberately NOT disqualifying: it absorbs keyword arguments and has
    #: no effect on positional arity, so `request(method, url, **kwargs)` really does
    #: break when called with one argument.
    variadic_positional: bool = False

    @property
    def total(self) -> int:
        return self.required + self.optional


def signature_of(root_source: bytes, language: str, line: int, name: str) -> Signature | None:
    """Count a function's required and defaulted parameters at a known line."""
    parsed = parse_file("x", root_source, language)
    symbol = next(
        (s for s in parsed.symbols if s.name == name and s.start_line == line),
        None,
    )
    if symbol is None:
        return None

    tree = get_parser(language).parse(root_source)
    node = _node_at(tree.root_node, symbol.start_byte, symbol.end_byte)
    if node is None:
        return None
    params = node.child_by_field_name("parameters")
    if params is None:
        return None

    required = optional = 0
    variadic = False
    #: Everything after a bare `*` or a `*args` is keyword-only in Python and cannot be
    #: passed positionally, so it must not count toward positional arity.
    keyword_only_from_here = False

    for child in params.named_children:
        text = root_source[child.start_byte : child.end_byte].decode("utf-8", errors="replace").strip()

        if text.startswith("**"):
            continue  # keyword catch-all: absorbs kwargs, changes nothing positionally
        if text.startswith("*") or text.startswith("..."):
            # `*args` / `...rest` make arity unbounded, so nothing can ever be "missing".
            # A bare `*` is only a keyword-only marker and is NOT variadic.
            if text != "*":
                variadic = True
            keyword_only_from_here = True
            continue
        if text in {"self", "cls"}:
            continue  # bound by the call, not passed by the caller
        if keyword_only_from_here:
            continue

        if "=" in text or child.type in {
            "default_parameter",
            "typed_default_parameter",
            "optional_parameter",
        }:
            optional += 1
        elif child.type in {"identifier", "typed_parameter", "required_parameter"}:
            required += 1

    return Signature(
        name=name,
        path="",
        line=line,
        required=required,
        optional=optional,
        variadic_positional=variadic,
    )


def _callee_name_node(call_node: Node) -> Node | None:
    """The identifier being called: `f(...)` -> `f`, `obj.method(...)` -> `method`."""
    function = call_node.child_by_field_name("function")
    if function is None:
        return None
    if function.type in {"identifier", "property_identifier"}:
        return function
    if function.type in {"attribute", "member_expression"}:
        # The property, not the object: `self.db.query(...)` resolves on `query`.
        attribute = function.child_by_field_name("attribute") or function.child_by_field_name(
            "property"
        )
        if attribute is not None and attribute.type in {"identifier", "property_identifier"}:
            return attribute
    return None


def _node_at(node: Node, start: int, end: int) -> Node | None:
    stack = [node]
    while stack:
        current = stack.pop()
        if current.start_byte == start and current.end_byte == end:
            return current
        stack.extend(current.children)
    return None


def build_cross_file_cases(
    spec: RepoSpec,
    root: Path,
    index: SymbolIndex,
    *,
    target: int,
    rng: random.Random,
) -> list[Case]:
    """Emit cases that drop a required argument from a call to a repo-local function."""
    cases: list[Case] = []
    files = source_files(root, spec.language)
    rng.shuffle(files)

    query = _CALL_QUERIES.get(spec.language)
    if query is None:
        return cases

    for path in files:
        if len(cases) >= target:
            break
        relative = path.relative_to(root).as_posix()
        try:
            source = path.read_bytes()
        except OSError:
            continue

        try:
            tree = get_parser(spec.language).parse(source)
            captures = run_query(spec.language, query, tree.root_node)
        except (ValueError, RecursionError):
            continue

        from_this_file = 0
        for call_node in captures.get("call", []):
            if from_this_file >= MAX_CASES_PER_FILE or len(cases) >= target:
                break

            name_node = _callee_name_node(call_node)
            args_node = call_node.child_by_field_name("arguments")
            if name_node is None or args_node is None:
                continue
            callee = source[name_node.start_byte : name_node.end_byte].decode(
                "utf-8", errors="replace"
            )
            arguments = [c for c in args_node.named_children]
            if len(arguments) < 2:
                continue
            # Keyword arguments make the arity check ambiguous; skip them.
            if any(
                source[a.start_byte : a.end_byte].decode("utf-8", errors="replace").find("=") != -1
                for a in arguments
            ):
                continue

            definitions = [
                d
                for d in index.definitions_of(callee)
                if d.path != relative and d.kind.startswith(("function", "method"))
            ]
            if len(definitions) != 1:
                # Zero means not repo-local; more than one means name-based resolution
                # cannot tell which, and a guessed answer key is worse than no case.
                continue
            definition = definitions[0]

            try:
                callee_source = (root / definition.path).read_bytes()
            except OSError:
                continue
            signature = signature_of(callee_source, spec.language, definition.start_line, callee)
            if signature is None:
                continue

            # Only a case if removing the last argument PROVABLY breaks the call. A
            # variadic callee can never satisfy that, whatever the argument count.
            if signature.variadic_positional:
                continue
            if len(arguments) - 1 >= signature.required:
                continue

            last = arguments[-1]
            previous = arguments[-2]
            mutated = source[: previous.end_byte] + source[last.end_byte :]
            mutated_text = mutated.decode("utf-8", errors="replace")

            parsed_check = parse_file(relative, mutated, spec.language)
            if parsed_check.has_errors:
                continue

            diff = make_diff(relative, source.decode("utf-8", errors="replace"), mutated_text)
            if not diff.strip():
                continue

            line = source[: name_node.start_byte].decode("utf-8", errors="replace").count("\n") + 1
            cases.append(
                Case(
                    case_id=f"{spec.name}-cross-{len(cases):03d}",
                    repo=spec.name,
                    path=relative,
                    language=spec.language,
                    diff=diff,
                    mutation=Mutation(
                        operator="drop_required_call_argument",
                        path=relative,
                        line=line,
                        original=f"{callee}(... {len(arguments)} args)",
                        mutated=f"{callee}(... {len(arguments) - 1} args)",
                        hit_keywords=keywords_for("drop_required_call_argument"),
                        description=(
                            f"a required argument was dropped from a call to `{callee}`, "
                            f"defined at {definition.path}:{definition.start_line} with "
                            f"{signature.required} required parameter(s). The changed line "
                            "is plausible on its own; only the callee's signature shows it "
                            "is wrong."
                        ),
                    ),
                    worktree=str(root),
                )
            )
            from_this_file += 1

    log.info("crossfile.built", repo=spec.name, cases=len(cases))
    return cases
