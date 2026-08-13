"""The cross-file corpus, and the arity counter its answer key depends on."""

from __future__ import annotations

import pytest

from bench.crossfile import signature_of

PY = b'''
def two_required(x, y): ...
def one_default(x, y=1): ...
def method_like(self, x, y): ...
def annotated(x: int, y: str = "z"): ...
def variadic(*args): ...
def variadic_mixed(x, *rest): ...
def kwargs_only(method, url, **kwargs): ...
def keyword_only(x, *, y): ...
def both_splats(x, *args, **kwargs): ...
'''

TS = """
export function twoRequired(x: number, y: number) {}
export function oneDefault(x: number, y = 1) {}
export function restParam(x: number, ...rest: number[]) {}
"""


class TestArityCounting:
    @pytest.mark.parametrize(
        ("name", "line", "required", "optional", "variadic"),
        [
            ("two_required", 2, 2, 0, False),
            ("one_default", 3, 1, 1, False),
            # `self` is bound by the call, not passed by the caller.
            ("method_like", 4, 2, 0, False),
            ("annotated", 5, 1, 1, False),
            ("variadic", 6, 0, 0, True),
            ("variadic_mixed", 7, 1, 0, True),
            # `**kwargs` absorbs keyword arguments and does NOT change positional arity,
            # so a call with too few positional arguments still breaks.
            ("kwargs_only", 8, 2, 0, False),
            # A bare `*` is a keyword-only marker, not a variadic parameter.
            ("keyword_only", 9, 1, 0, False),
            ("both_splats", 10, 1, 0, True),
        ],
    )
    def test_python_signatures(
        self, name: str, line: int, required: int, optional: int, variadic: bool
    ) -> None:
        signature = signature_of(PY, "python", line, name)
        assert signature is not None, name
        assert (signature.required, signature.optional, signature.variadic_positional) == (
            required,
            optional,
            variadic,
        )

    @pytest.mark.parametrize(
        ("name", "line", "required", "optional", "variadic"),
        [
            ("twoRequired", 2, 2, 0, False),
            ("oneDefault", 3, 1, 1, False),
            ("restParam", 4, 1, 0, True),
        ],
    )
    def test_typescript_signatures(
        self, name: str, line: int, required: int, optional: int, variadic: bool
    ) -> None:
        signature = signature_of(TS.encode(), "typescript", line, name)
        assert signature is not None, name
        assert (signature.required, signature.optional, signature.variadic_positional) == (
            required,
            optional,
            variadic,
        )

    def test_unknown_symbol_returns_none(self) -> None:
        assert signature_of(PY, "python", 2, "no_such_function") is None

    def test_wrong_line_returns_none(self) -> None:
        assert signature_of(PY, "python", 999, "two_required") is None


class TestCaseConstruction:
    """The answer key must describe the mutation that was actually applied."""

    @pytest.fixture
    def repo(self, tmp_path):
        lib = tmp_path / "lib"
        lib.mkdir()
        # `source_files` skips anything under 400 bytes as too trivial to be worth
        # reviewing, so the fixture has to look like real code, not a snippet.
        (lib / "pricing.py").write_text(
            '"""Fee computation for the orders service."""\n'
            "\n"
            "from decimal import Decimal\n"
            "\n"
            'DEFAULT_RATE = Decimal("0.05")\n'
            "\n"
            "\n"
            "def compute_fee(amount, rate):\n"
            '    """Fee charged on an order of `amount` at `rate`."""\n'
            "    if amount < 0:\n"
            '        raise ValueError("negative amount")\n'
            "    return amount * rate\n"
            "\n"
            "\n"
            "def describe(fee, currency):\n"
            '    """Render a fee for display in the given currency."""\n'
            "    return f'{fee} {currency}'\n",
            encoding="utf-8",
        )
        svc = tmp_path / "svc"
        svc.mkdir()
        # Two calls in one file, deliberately: the original bug paired one call's name
        # with another call's arguments, which only shows up with more than one.
        (svc / "checkout.py").write_text(
            '"""Checkout pipeline."""\n'
            "\n"
            "from lib.pricing import compute_fee, describe\n"
            "\n"
            "\n"
            "def run(order):\n"
            '    """Price an order and produce a display label."""\n'
            "    values = []\n"
            "    values.append(order.total)\n"
            "    fee = compute_fee(order.total, 0.05)\n"
            "    label = describe(fee, 'INR')\n"
            "    return label\n"
            "\n"
            "\n"
            "def summarise(orders):\n"
            '    """Summarise a batch of orders."""\n'
            "    return [run(order) for order in orders]\n",
            encoding="utf-8",
        )
        return tmp_path

    def _cases(self, repo):
        import random

        from bench.corpus import RepoSpec
        from bench.crossfile import build_cross_file_cases
        from patchpilot.context.index import build_index

        spec = RepoSpec("fixture", "", "", "python", "MIT")
        return build_cross_file_cases(
            spec, repo, build_index(repo), target=5, rng=random.Random(1)
        )

    def test_finds_the_cross_file_calls(self, repo) -> None:
        cases = self._cases(repo)
        assert cases
        assert {c.mutation.original.split("(")[0] for c in cases} <= {"compute_fee", "describe"}

    def test_answer_key_line_is_the_line_the_diff_changes(self, repo) -> None:
        # THE regression. Captures from a multi-pattern query are independent lists, so
        # zipping `@name` with `@args` paired one call's name with another call's
        # arguments: the mutation landed on line 99 while the answer key said line 73,
        # and the corpus silently measured nothing.
        from patchpilot.vcs.diff import parse_diff

        for case in self._cases(repo):
            file_diff = parse_diff(case.diff).by_path(case.path)
            assert file_diff is not None
            assert case.mutation.line in file_diff.changed_line_numbers, case.case_id

            callee = case.mutation.original.split("(")[0]
            changed_text = " ".join(
                line.text
                for hunk in file_diff.hunks
                for line in hunk.added_lines
            )
            assert callee in changed_text, f"{case.case_id}: mutated a different call"

    def test_mutation_actually_removes_an_argument(self, repo) -> None:
        from patchpilot.vcs.diff import parse_diff

        for case in self._cases(repo):
            file_diff = parse_diff(case.diff).by_path(case.path)
            assert file_diff is not None
            before = " ".join(line.text for h in file_diff.hunks for line in h.removed_lines)
            after = " ".join(line.text for h in file_diff.hunks for line in h.added_lines)
            assert before.count(",") > after.count(","), case.case_id


class TestAnswerKeyValidity:
    def test_variadic_callee_can_never_be_a_case(self) -> None:
        # An audit of the first cross-file corpus found 4 of 15 answer keys wrong for
        # exactly this reason: `click.option(*param_decls, ...)` takes any number of
        # arguments, so "this call is now missing a required argument" was false and the
        # reviewer would have been scored on a bug that did not exist.
        for name, line in (("variadic", 6), ("variadic_mixed", 7), ("both_splats", 10)):
            signature = signature_of(PY, "python", line, name)
            assert signature is not None
            assert signature.variadic_positional is True

    def test_kwargs_callee_is_still_a_valid_case(self) -> None:
        # The opposite error: rejecting `**kwargs` callees would throw away real cases.
        signature = signature_of(PY, "python", 8, "kwargs_only")
        assert signature is not None
        assert signature.variadic_positional is False
        assert signature.required == 2
