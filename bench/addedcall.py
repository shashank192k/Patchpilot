"""The third corpus: defects whose changed line carries NO before-state.

Two attempts to measure what repository context adds to *detection* have hit ceilings, for
two different reasons, and both reasons were about the corpus rather than the reviewer:

- **Single-node mutations** (`bench/mutations.py`) edit one node in one file, so the defect
  is visible in the diff by construction. Every self-contained operator scored ~1.00 in both
  arms.
- **Dropped-argument mutations** (`bench/crossfile.py`) edit a *call site*, which sounded
  cross-file — but a modification diff shows both sides. The `-` line already announces that
  an argument was removed, so the callee's signature is never needed. Both arms hit 0.976
  and 1.000.

The common flaw: **a modification diff contains its own before-state.** To need repository
context you need a line with nothing to compare it against.

So this module adds a *new function* that calls an existing repository function with too few
arguments:

```python
+def summarise_order_total(amount):
+    return compute_fee(amount)
```

Every line is an addition. There is no previous version of `summarise_order_total` and no
`-` line anywhere. Read on its own the diff is entirely plausible — someone added a helper.
The *only* way to know it raises `TypeError` is to read `compute_fee`'s signature, which
lives in a different file and is supplied to exactly one of the two arms.

This is the fair test. Its answer key is mechanically verified the same way as the others:
the callee is resolved through the symbol index, its parameters are counted from its own
AST, variadic callees are excluded, and the generated file must still parse.
"""

from __future__ import annotations

import random
from pathlib import Path

from bench.corpus import Case, RepoSpec, make_diff, source_files
from bench.crossfile import signature_of
from bench.mutations import Mutation, keywords_for
from patchpilot.context.index import SymbolIndex, extract_import_tokens
from patchpilot.context.parser import parse_file
from patchpilot.logging import get_logger

log = get_logger(__name__)

#: Only helpers calling a function with at least this many required parameters. With one
#: required parameter the generated call would take zero arguments, which reads as odd on
#: its own and would let the diff-only arm score for the wrong reason.
MIN_REQUIRED_PARAMS = 2

#: Names that must never be chosen as the callee, because the generated call would not
#: reach the function the answer key names.
#:
#: An audit of the first generated corpus found three distinct ways this goes wrong, and
#: each produces a case that looks fine and measures nothing:
#:
#:  - `set(value)` — the index found a repo-local *method* called `set`, but a bare
#:    `set(...)` at module level resolves to the builtin. No error, no defect.
#:  - `visit_FromImport(value)` — a method on a visitor class. Called as a bare name it
#:    raises NameError, not TypeError from wrong arity, so the reviewer would be scored on
#:    a different bug than the one recorded.
#:  - a name the file references but does not import: `self.handle(x)` records a reference
#:    to `handle`, yet `handle` is not in scope as a bare name.
#:
#: The fixes are, respectively: exclude builtins, require a module-level definition, and
#: require a real import.
_JS_GLOBALS = frozenset(
    {
        "set", "get", "map", "filter", "reduce", "then", "catch", "finally", "fetch",
        "require", "define", "parse", "stringify", "test", "exec", "call", "apply", "bind",
        "toString", "valueOf", "push", "pop", "slice", "splice", "concat", "join", "split",
        "timeout", "setTimeout", "clearTimeout", "setInterval", "once", "on", "emit",
    }
)


def _is_unsafe_callee(name: str, language: str) -> bool:
    if language == "python":
        import builtins

        return hasattr(builtins, name)
    return name in _JS_GLOBALS

_PY_TEMPLATE = '''

def {helper}({params}):
    """Convenience wrapper added by this change."""
    return {callee}({args})
'''

_TS_TEMPLATE = """

export function {helper}({params}) {{
  return {callee}({args});
}}
"""


def _helper_name(callee: str, language: str, taken: set[str]) -> str:
    base = f"apply_{callee}" if language == "python" else f"apply{callee[:1].upper()}{callee[1:]}"
    name = base
    suffix = 2
    while name in taken:
        name = f"{base}{suffix}"
        suffix += 1
    return name


def build_added_call_cases(
    spec: RepoSpec,
    root: Path,
    index: SymbolIndex,
    *,
    target: int,
    rng: random.Random,
) -> list[Case]:
    """Append a helper whose single call is missing a required argument."""
    cases: list[Case] = []
    files = source_files(root, spec.language)
    rng.shuffle(files)

    if spec.language == "python":
        template, arg_names = _PY_TEMPLATE, ["value", "other", "third", "fourth"]
    else:
        template, arg_names = _TS_TEMPLATE, ["value", "other", "third", "fourth"]

    for path in files:
        if len(cases) >= target:
            break
        relative = path.relative_to(root).as_posix()
        try:
            source = path.read_bytes()
        except OSError:
            continue

        parsed = parse_file(relative, source, spec.language)
        if parsed.has_errors:
            continue
        existing_names = {s.name for s in parsed.symbols}

        # Candidates are the names this file IMPORTS. That is both the larger set and the
        # correct one: an imported name is guaranteed in scope at module level, which is
        # exactly what the generated helper needs. Using "names this file calls" instead
        # was narrower *and* wrong, because a method call contributes a name that is not
        # bound at module level at all.
        candidates = sorted(extract_import_tokens(parsed))
        rng.shuffle(candidates)

        for callee in candidates:
            if _is_unsafe_callee(callee, spec.language):
                continue
            # The generated helper calls the name at module level, so the file must
            # genuinely import it — merely *referencing* it (as `self.foo(...)` does)
            # would leave the name unbound and produce a NameError rather than the
            # arity error the answer key claims.
            if not index.imports_name(relative, callee):
                continue

            definitions = [
                d
                for d in index.definitions_of(callee)
                if d.path != relative
                # Module-level functions only. A method is not callable as a bare name.
                and d.parent is None
                and d.kind.startswith("function")
            ]
            if len(definitions) != 1:
                continue
            definition = definitions[0]

            try:
                callee_source = (root / definition.path).read_bytes()
            except OSError:
                continue
            signature = signature_of(callee_source, spec.language, definition.start_line, callee)
            if signature is None or signature.variadic_positional:
                continue
            if signature.required < MIN_REQUIRED_PARAMS:
                continue

            # Pass one argument fewer than required: provably a TypeError at runtime.
            supplied = signature.required - 1
            helper = _helper_name(callee, spec.language, existing_names)
            params = ", ".join(arg_names[:supplied])
            args = params

            addition = template.format(helper=helper, params=params, callee=callee, args=args)
            mutated_text = source.decode("utf-8", errors="replace").rstrip("\n") + "\n" + addition

            if parse_file(relative, mutated_text.encode(), spec.language).has_errors:
                continue

            diff = make_diff(relative, source.decode("utf-8", errors="replace"), mutated_text)
            if not diff.strip():
                continue

            call_line = mutated_text.split("\n").index(
                next(line for line in mutated_text.split("\n") if f"{callee}({args})" in line)
            ) + 1

            cases.append(
                Case(
                    case_id=f"{spec.name}-added-{len(cases):03d}",
                    repo=spec.name,
                    path=relative,
                    language=spec.language,
                    diff=diff,
                    mutation=Mutation(
                        operator="added_call_missing_argument",
                        path=relative,
                        line=call_line,
                        original="(no previous version — this code is new)",
                        mutated=f"{callee}({args})",
                        hit_keywords=keywords_for("added_call_missing_argument"),
                        description=(
                            f"a newly added helper calls `{callee}` with {supplied} "
                            f"argument(s), but `{callee}` (defined at {definition.path}:"
                            f"{definition.start_line}) requires {signature.required}. "
                            "Every line of the diff is an addition, so there is no previous "
                            "version to compare against: only the callee's signature, in "
                            "another file, shows the call is wrong."
                        ),
                    ),
                    worktree=str(root),
                )
            )
            break  # one per file, to spread cases across the repository

    log.info("addedcall.built", repo=spec.name, cases=len(cases))
    return cases
