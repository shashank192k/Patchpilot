"""Mutation operators: seeding known defects into healthy code.

The benchmark's credibility rests entirely on this module, in two ways.

**The answer key must be exact.** Every mutation is applied through tree-sitter, so the
operator knows precisely which node it changed and therefore which line the defect is on.
A regex-based injector would produce an approximate answer key, and scoring recall against
an approximate key is how a benchmark quietly measures something other than what it claims.

**The operators must not be the prompt.** These twelve classes were chosen to cover the
ways real changes go wrong, and the review prompts in `patchpilot/passes/library.py` are
forbidden from naming any of them — there is a test asserting it. If the prompt listed
"look for inverted conditions", recall on inverted conditions would measure the prompt's
memory of the answer key rather than the reviewer's ability, and the number would be worth
nothing.

Every operator is *semantically* damaging and *syntactically* valid. A mutation that does
not parse would be caught by a compiler, not a reviewer, and including it would inflate
the score with defects nobody needs an LLM to find.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass

from tree_sitter import Node

from patchpilot.context.parser import get_parser, run_query


@dataclass(frozen=True)
class Mutation:
    """One seeded defect, and everything needed to score a finding against it."""

    operator: str
    path: str
    #: 1-based line in the MUTATED file. This is the answer key.
    line: int
    original: str
    mutated: str
    #: What a reviewer would have to notice. Used for manual audit, never shown to a model.
    description: str
    #: Words a finding must contain to count as detecting THIS defect rather than merely
    #: landing near it. See `bench.score.finding_hits`.
    hit_keywords: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return f"{self.path}:{self.line}:{self.operator}"


@dataclass
class MutationResult:
    source: str
    mutation: Mutation


#: An operator takes parsed source and returns candidate edits.
#: Each candidate is (start_byte, end_byte, replacement, operator, description).
Candidate = tuple[int, int, str, str, str]
Operator = Callable[[bytes, str], list[Candidate]]

_OPERATORS: dict[str, Operator] = {}


def operator(name: str) -> Callable[[Operator], Operator]:
    def register(func: Operator) -> Operator:
        _OPERATORS[name] = func
        return func

    return register


def _text(source: bytes, node: Node) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _query(source: bytes, language: str, query: str) -> dict[str, list[Node]]:
    tree = get_parser(language).parse(source)
    return run_query(language, query, tree.root_node)


# --- comparison and boolean logic --------------------------------------------------------

_COMPARISON_FLIPS = {">": ">=", ">=": ">", "<": "<=", "<=": "<"}


@operator("flip_comparison_boundary")
def flip_comparison_boundary(source: bytes, language: str) -> list[Candidate]:
    """`>` becomes `>=`. An off-by-one at a threshold — the classic silent boundary bug."""
    query = (
        "(comparison_operator) @cmp"
        if language == "python"
        else "(binary_expression) @cmp"
    )
    out: list[Candidate] = []
    for node in _query(source, language, query).get("cmp", []):
        for child in node.children:
            symbol = _text(source, child)
            if symbol in _COMPARISON_FLIPS:
                out.append(
                    (
                        child.start_byte,
                        child.end_byte,
                        _COMPARISON_FLIPS[symbol],
                        "flip_comparison_boundary",
                        f"comparison `{symbol}` widened to `{_COMPARISON_FLIPS[symbol]}`, "
                        "changing behaviour exactly at the boundary",
                    )
                )
                break
    return out


_EQUALITY_FLIPS = {"==": "!=", "!=": "==", "===": "!==", "!==": "==="}


@operator("invert_equality")
def invert_equality(source: bytes, language: str) -> list[Candidate]:
    """`==` becomes `!=`. Inverts a branch entirely."""
    query = (
        "(comparison_operator) @cmp"
        if language == "python"
        else "(binary_expression) @cmp"
    )
    out: list[Candidate] = []
    for node in _query(source, language, query).get("cmp", []):
        for child in node.children:
            symbol = _text(source, child)
            if symbol in _EQUALITY_FLIPS:
                out.append(
                    (
                        child.start_byte,
                        child.end_byte,
                        _EQUALITY_FLIPS[symbol],
                        "invert_equality",
                        f"equality `{symbol}` inverted to `{_EQUALITY_FLIPS[symbol]}`, "
                        "taking the opposite branch in every case",
                    )
                )
                break
    return out


_LOGIC_FLIPS_PY = {"and": "or", "or": "and"}
_LOGIC_FLIPS_JS = {"&&": "||", "||": "&&"}


@operator("swap_boolean_operator")
def swap_boolean_operator(source: bytes, language: str) -> list[Candidate]:
    """`and` becomes `or`. Widens or narrows a guard silently."""
    flips = _LOGIC_FLIPS_PY if language == "python" else _LOGIC_FLIPS_JS
    query = (
        "(boolean_operator) @op"
        if language == "python"
        else "(binary_expression) @op"
    )
    out: list[Candidate] = []
    for node in _query(source, language, query).get("op", []):
        for child in node.children:
            symbol = _text(source, child)
            if symbol in flips:
                out.append(
                    (
                        child.start_byte,
                        child.end_byte,
                        flips[symbol],
                        "swap_boolean_operator",
                        f"`{symbol}` swapped for `{flips[symbol]}`, changing which "
                        "combinations of conditions pass",
                    )
                )
                break
    return out


# --- arithmetic ---------------------------------------------------------------------------

_ARITHMETIC_FLIPS = {"+": "-", "-": "+", "*": "/", "/": "*"}


@operator("swap_arithmetic_operator")
def swap_arithmetic_operator(source: bytes, language: str) -> list[Candidate]:
    """`+` becomes `-`. Wrong result, no error."""
    query = "(binary_operator) @op" if language == "python" else "(binary_expression) @op"
    out: list[Candidate] = []
    for node in _query(source, language, query).get("op", []):
        for child in node.children:
            symbol = _text(source, child)
            if symbol in _ARITHMETIC_FLIPS:
                out.append(
                    (
                        child.start_byte,
                        child.end_byte,
                        _ARITHMETIC_FLIPS[symbol],
                        "swap_arithmetic_operator",
                        f"arithmetic `{symbol}` replaced with `{_ARITHMETIC_FLIPS[symbol]}`",
                    )
                )
                break
    return out


# --- control flow removal -----------------------------------------------------------------


@operator("remove_guard_clause")
def remove_guard_clause(source: bytes, language: str) -> list[Candidate]:
    """Delete an `if ...: raise/return` guard.

    A PURE DELETION: the mutated file has no added line at all. This is the operator that
    exposed a structural blind spot in the reviewer — an added-lines-only comment policy
    cannot report it, and it silently scored zero until deletions became anchorable.
    """
    # Both grammars call it `if_statement`, so one query covers python and the JS family.
    query = "(if_statement) @if"
    out: list[Candidate] = []
    for node in _query(source, language, query).get("if", []):
        body = node.child_by_field_name("consequence")
        if body is None:
            continue
        body_text = _text(source, body)
        if not any(keyword in body_text for keyword in ("raise", "return", "throw")):
            continue
        if node.child_by_field_name("alternative") is not None:
            continue  # removing one arm of if/else changes the shape, not just the guard
        if len(body_text.splitlines()) > 3:
            continue  # keep the deletion small and unambiguous
        # Swallow the whole statement plus its trailing newline.
        end = node.end_byte
        while end < len(source) and source[end : end + 1] in (b" ", b"\t"):
            end += 1
        if source[end : end + 1] == b"\n":
            end += 1
        # Also swallow the leading indentation so no blank stub is left behind.
        start = node.start_byte
        while start > 0 and source[start - 1 : start] in (b" ", b"\t"):
            start -= 1
        out.append(
            (
                start,
                end,
                "",
                "remove_guard_clause",
                "a guard clause that raised or returned early was deleted, so the "
                "invalid input it rejected now flows into the body",
            )
        )
    return out


@operator("remove_none_check")
def remove_none_check(source: bytes, language: str) -> list[Candidate]:
    """Delete a null/None check, so a missing value reaches code that dereferences it."""
    query = "(if_statement) @if"
    out: list[Candidate] = []
    for node in _query(source, language, query).get("if", []):
        condition = node.child_by_field_name("condition")
        if condition is None:
            continue
        condition_text = _text(source, condition)
        markers = ("is None", "is not None", "== null", "!= null", "=== null", "!== null")
        if not any(marker in condition_text for marker in markers):
            continue
        if node.child_by_field_name("alternative") is not None:
            continue
        body = node.child_by_field_name("consequence")
        if body is None or len(_text(source, body).splitlines()) > 3:
            continue
        start, end = node.start_byte, node.end_byte
        while start > 0 and source[start - 1 : start] in (b" ", b"\t"):
            start -= 1
        while end < len(source) and source[end : end + 1] in (b" ", b"\t"):
            end += 1
        if source[end : end + 1] == b"\n":
            end += 1
        out.append(
            (
                start,
                end,
                "",
                "remove_none_check",
                "a null check was deleted, so an absent value now reaches code that "
                "assumes it is present",
            )
        )
    return out


# --- async -------------------------------------------------------------------------------


@operator("drop_await")
def drop_await(source: bytes, language: str) -> list[Candidate]:
    """Remove `await`. Returns a pending promise/coroutine where a value was expected."""
    query = "(await) @await" if language == "python" else "(await_expression) @await"
    out: list[Candidate] = []
    for node in _query(source, language, query).get("await", []):
        text = _text(source, node)
        if not text.startswith("await "):
            continue
        out.append(
            (
                node.start_byte,
                node.start_byte + len("await "),
                "",
                "drop_await",
                "`await` was removed, so the caller receives an unresolved "
                "promise/coroutine instead of the value",
            )
        )
    return out


# --- signatures --------------------------------------------------------------------------


@operator("remove_parameter_default")
def remove_parameter_default(source: bytes, language: str) -> list[Candidate]:
    """Strip a parameter's default, breaking every caller that relied on it.

    The API-contract case: the damage is entirely outside the changed file.
    """
    # Python spells a defaulted parameter TWO ways, and the annotated form is the one
    # modern code actually uses: `y=1` is a `default_parameter`, but `y: str = "z"` is a
    # `typed_default_parameter`. Matching only the first made this operator — the one that
    # produces the API-contract case, the headline of the whole benchmark — fire on
    # almost nothing in any typed codebase.
    query = (
        "[(default_parameter) (typed_default_parameter)] @param"
        if language == "python"
        else "(required_parameter) @param"
    )
    out: list[Candidate] = []
    for node in _query(source, language, query).get("param", []):
        text = _text(source, node)
        if "=" not in text:
            continue
        # Everything before `=`, which preserves any type annotation: `y: str = "z"`
        # becomes `y: str`, not `y`.
        name = text.split("=", 1)[0].strip()
        if not name:
            continue
        out.append(
            (
                node.start_byte,
                node.end_byte,
                name,
                "remove_parameter_default",
                f"the default for parameter `{name}` was removed, so every existing "
                "call site that omitted it now fails",
            )
        )
    return out


# --- exceptions ---------------------------------------------------------------------------


@operator("widen_exception_handler")
def widen_exception_handler(source: bytes, language: str) -> list[Candidate]:
    """`except ValueError` becomes `except Exception`, swallowing unrelated failures."""
    if language != "python":
        return []
    out: list[Candidate] = []
    for node in _query(source, language, "(except_clause) @except").get("except", []):
        children = [c for c in node.children if c.type not in {"except", ":", "block"}]
        if not children:
            continue
        target = children[0]
        text = _text(source, target)
        if text in {"Exception", "BaseException"} or " as " in text:
            continue
        if "(" in text:
            continue
        out.append(
            (
                target.start_byte,
                target.end_byte,
                "Exception",
                "widen_exception_handler",
                f"`except {text}` widened to `except Exception`, so unrelated failures "
                "are now silently swallowed",
            )
        )
    return out


# --- literals -----------------------------------------------------------------------------


@operator("change_numeric_literal")
def change_numeric_literal(source: bytes, language: str) -> list[Candidate]:
    """Nudge a constant by one. The kind of edit that reads as intentional."""
    query = "(integer) @num" if language == "python" else "(number) @num"
    out: list[Candidate] = []
    for node in _query(source, language, query).get("num", []):
        text = _text(source, node)
        if not text.isdigit():
            continue
        value = int(text)
        if value in (0, 1) or value > 100_000:
            continue  # 0 and 1 are usually structural, not tunable constants
        out.append(
            (
                node.start_byte,
                node.end_byte,
                str(value + 1),
                "change_numeric_literal",
                f"constant `{value}` changed to `{value + 1}`",
            )
        )
    return out


@operator("invert_boolean_literal")
def invert_boolean_literal(source: bytes, language: str) -> list[Candidate]:
    """`return True` becomes `return False`."""
    if language == "python":
        query = "(return_statement (true) @bool) (return_statement (false) @bool)"
    else:
        query = "(return_statement (true) @bool) (return_statement (false) @bool)"
    out: list[Candidate] = []
    for node in _query(source, language, query).get("bool", []):
        text = _text(source, node)
        flipped = {"True": "False", "False": "True", "true": "false", "false": "true"}.get(text)
        if flipped is None:
            continue
        out.append(
            (
                node.start_byte,
                node.end_byte,
                flipped,
                "invert_boolean_literal",
                f"returned `{text}` inverted to `{flipped}`",
            )
        )
    return out


# --- indexing -----------------------------------------------------------------------------


@operator("off_by_one_slice")
def off_by_one_slice(source: bytes, language: str) -> list[Candidate]:
    """`items[1:]` becomes `items[2:]`, skipping an element."""
    if language != "python":
        return []
    out: list[Candidate] = []
    for node in _query(source, language, "(slice) @slice").get("slice", []):
        text = _text(source, node)
        if not text.startswith(("1:", "0:")) or ":" not in text:
            continue
        head = text.split(":", 1)[0]
        if not head.isdigit():
            continue
        replacement = f"{int(head) + 1}:" + text.split(":", 1)[1]
        out.append(
            (
                node.start_byte,
                node.end_byte,
                replacement,
                "off_by_one_slice",
                f"slice start moved from {head} to {int(head) + 1}, skipping an element",
            )
        )
    return out


@operator("weaken_loop_bound")
def weaken_loop_bound(source: bytes, language: str) -> list[Candidate]:
    """`i < n` becomes `i < n - 1`, so the last element is never visited."""
    if language == "python":
        return []
    out: list[Candidate] = []
    for node in _query(source, language, "(for_statement) @for").get("for", []):
        condition = node.child_by_field_name("condition")
        if condition is None:
            continue
        text = _text(source, condition).rstrip(";")
        if "<" not in text or "-" in text:
            continue
        right = text.split("<", 1)[1].strip()
        if not right or right.endswith(")"):
            continue
        start = condition.start_byte + text.index("<") + 1
        out.append(
            (
                start,
                condition.start_byte + len(text),
                f" {right} - 1",
                "weaken_loop_bound",
                "loop bound reduced by one, so the final element is never processed",
            )
        )
    return out


#: What a finding must say to count as detecting each operator's defect.
#:
#: Position alone is not enough, and assuming otherwise inflated every recall number in
#: this project. On the added-call corpus the diff-only arm scored 16/16 while saying
#: things like "added with unclear purpose" and "does not check for None input values" —
#: not one of which is the seeded missing-argument defect. Any comment within the line
#: tolerance counted, so the arm was credited for noticing that *something* was there.
#:
#: Matching is deliberately generous within a class (any one keyword suffices) and strict
#: across classes, so a reviewer that describes the right defect in its own words still
#: scores, while one that changes the subject does not.
HIT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "flip_comparison_boundary": (
        "boundary", "comparison", "off-by-one", "off by one", "edge case", "inclusive",
        "exclusive", "equal", ">=", "<=", "condition",
    ),
    "invert_equality": ("equality", "inverted", "opposite", "negat", "!=", "==", "condition"),
    "swap_boolean_operator": ("boolean", "logical", " and ", " or ", "&&", "||", "condition"),
    "swap_arithmetic_operator": (
        "arithmetic", "operator", "subtract", "add", "multipl", "divi", "sign", "calculation",
    ),
    "remove_guard_clause": (
        "guard", "check", "validation", "removed", "deleted", "no longer", "raise", "early return",
    ),
    "remove_none_check": ("none", "null", "check", "removed", "deleted", "missing", "attributeerror"),
    "drop_await": ("await", "async", "promise", "coroutine", "unresolved", "pending"),
    "remove_parameter_default": (
        "default", "argument", "parameter", "signature", "caller", "required", "typeerror",
    ),
    "widen_exception_handler": ("exception", "except", "broad", "swallow", "catch", "mask"),
    "change_numeric_literal": ("constant", "value", "literal", "magic number", "changed", "threshold"),
    "invert_boolean_literal": ("true", "false", "boolean", "inverted", "return value", "opposite"),
    "off_by_one_slice": ("slice", "index", "off-by-one", "off by one", "skip", "element", "range"),
    "weaken_loop_bound": ("loop", "bound", "off-by-one", "off by one", "last element", "skip", "length"),
    "drop_required_call_argument": (
        "argument", "parameter", "signature", "arity", "too few", "missing", "typeerror",
        "requires", "expects", "removed",
    ),
    "added_call_missing_argument": (
        "argument", "parameter", "signature", "arity", "too few", "missing", "typeerror",
        "requires", "expects",
    ),
}


def keywords_for(operator: str) -> tuple[str, ...]:
    return HIT_KEYWORDS.get(operator, ())


OPERATOR_NAMES = sorted(_OPERATORS)


def candidates_for(source: bytes, language: str, operators: list[str] | None = None) -> list[Candidate]:
    """Every mutation that could be applied to this file."""
    wanted = sorted(operators or OPERATOR_NAMES)
    out: list[Candidate] = []
    for name in wanted:
        func = _OPERATORS.get(name)
        if func is None:
            continue
        try:
            out.extend(func(source, language))
        except Exception:  # a grammar quirk must not abort corpus generation
            continue
    # Sorted into a total order before returning. Candidate order otherwise depends on
    # tree-sitter's capture iteration, which is not a documented guarantee — and it does
    # vary: two runs with the same seed picked different guard clauses to delete. A
    # benchmark that cannot reproduce its own corpus cannot detect its own regressions,
    # so the ordering is imposed here rather than assumed.
    out.sort(key=lambda candidate: (candidate[3], candidate[0], candidate[1]))
    return out


def apply_candidate(source: bytes, candidate: Candidate, path: str) -> MutationResult:
    start, end, replacement, name, description = candidate
    mutated = source[:start] + replacement.encode("utf-8") + source[end:]
    # Line number of the edit in the MUTATED file. For an in-place replacement that is
    # simply the original line. For a deletion it is also correct, and usefully so: the
    # deleted lines are gone, so whatever followed them now occupies this number — which
    # is exactly the line a reviewer's comment anchors to for removed code.
    line = source[:start].decode("utf-8", errors="replace").count("\n") + 1
    return MutationResult(
        source=mutated.decode("utf-8", errors="replace"),
        mutation=Mutation(
            operator=name,
            path=path,
            line=line,
            original=source[start:end].decode("utf-8", errors="replace")[:200],
            mutated=replacement[:200],
            description=description,
            hit_keywords=keywords_for(name),
        ),
    )


def mutate(
    source: bytes,
    language: str,
    path: str,
    *,
    operators: list[str] | None = None,
    rng: random.Random | None = None,
) -> MutationResult | None:
    """Apply one randomly-chosen valid mutation, or `None` if none apply.

    The choice is seeded so a benchmark run is reproducible: an unreproducible benchmark
    cannot be compared against its own previous result, which is the only comparison that
    detects a regression.
    """
    options = candidates_for(source, language, operators)
    if not options:
        return None
    chooser = rng or random.Random(0)
    return apply_candidate(source, chooser.choice(options), path)
