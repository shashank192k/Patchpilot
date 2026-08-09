"""The context builder, against a real checkout on disk.

These are the "golden context" tests from the plan: a fixture repository is written out,
indexed and diffed, and the assembled bundle is asserted section by section. They are the
regression net for the one thing that cannot be unit-tested in pieces — whether the
reviewer actually gets told the things a diff cannot tell it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from patchpilot.context.builder import RepoContextBuilder, is_test_path
from patchpilot.context.conventions import load_conventions
from patchpilot.context.index import build_index
from patchpilot.vcs.diff import parse_diff

PRICING = '''"""Fee computation."""

from decimal import Decimal

TAX = Decimal("0.18")


def compute_fee(amount, rate):
    """Fee for an order."""
    if amount < 0:
        raise ValueError("negative amount")
    return amount * rate


def describe_fee(fee):
    return f"fee is {fee}"
'''

PRICING_CHANGED = '''"""Fee computation."""

from decimal import Decimal

TAX = Decimal("0.18")


def compute_fee(amount, rate, currency):
    """Fee for an order."""
    if amount < 0:
        raise ValueError("negative amount")
    return amount * rate


def describe_fee(fee):
    return f"fee is {fee}"
'''

CHECKOUT = """from lib.pricing import compute_fee, describe_fee


def checkout(order):
    fee = compute_fee(order.total, 0.05)
    return describe_fee(fee)
"""

BILLING = """from lib import pricing


def invoice(order):
    return pricing.compute_fee(order.total, 0.02)
"""

TEST_PRICING = """from lib.pricing import compute_fee


def test_compute_fee():
    assert compute_fee(100, 0.1) == 10
"""

PYPROJECT = """[tool.ruff]
line-length = 100

[tool.mypy]
strict = true
"""

CONTRIBUTING = """# Contributing

## Reporting issues
Open an issue with a reproduction. Be kind.

## Code style
Use type annotations on every public function. Prefer explicit over clever.

## Conduct
Be excellent to each other.
"""

DIFF = """diff --git a/lib/pricing.py b/lib/pricing.py
index 1111111..2222222 100644
--- a/lib/pricing.py
+++ b/lib/pricing.py
@@ -8,1 +8,1 @@ from decimal import Decimal
-def compute_fee(amount, rate):
+def compute_fee(amount, rate, currency):
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "lib").mkdir()
    (tmp_path / "svc").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "lib" / "pricing.py").write_text(PRICING_CHANGED, encoding="utf-8")
    (tmp_path / "svc" / "checkout.py").write_text(CHECKOUT, encoding="utf-8")
    (tmp_path / "svc" / "billing.py").write_text(BILLING, encoding="utf-8")
    (tmp_path / "tests" / "test_pricing.py").write_text(TEST_PRICING, encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    (tmp_path / "CONTRIBUTING.md").write_text(CONTRIBUTING, encoding="utf-8")
    return tmp_path


@pytest.fixture
def builder(repo: Path) -> RepoContextBuilder:
    return RepoContextBuilder(root=repo, index=build_index(repo))


def _files(diff_text: str = DIFF):
    return parse_diff(diff_text).reviewable


class TestChangedSymbols:
    def test_resolves_the_hunk_to_its_enclosing_function(self, builder: RepoContextBuilder) -> None:
        changed = builder.changed_symbols(_files())
        assert [c.symbol.qualified_name for c in changed] == ["compute_fee"]

    def test_attaches_fan_in_from_the_index(self, builder: RepoContextBuilder) -> None:
        # checkout.py, billing.py and test_pricing.py all call it.
        changed = builder.changed_symbols(_files())
        assert changed[0].fan_in == 3

    def test_risk_multiplier_grows_with_blast_radius(self, builder: RepoContextBuilder) -> None:
        # A three-line change to a widely-called function outranks a large change to a leaf.
        assert builder.risk_multiplier(_files()[0]) > 1.0


class TestEnclosingSymbolSection:
    def test_includes_the_whole_function_not_just_the_hunk(self, builder: RepoContextBuilder) -> None:
        bundle = builder.build(_files(), budget_tokens=20_000)
        section = next(s for s in bundle.sections if s.label == "ENCLOSING_SYMBOLS")
        # The diff shows one line; the context shows the body the line belongs to.
        assert 'raise ValueError("negative amount")' in section.content
        assert "lib/pricing.py:8" in section.content

    def test_long_symbols_are_elided_not_dropped(self, repo: Path) -> None:
        body = "\n".join(f"    step_{i}()" for i in range(400))
        (repo / "lib" / "huge.py").write_text(f"def huge():\n{body}\n", encoding="utf-8")
        diff = """diff --git a/lib/huge.py b/lib/huge.py
index 1..2 100644
--- a/lib/huge.py
+++ b/lib/huge.py
@@ -50,1 +50,1 @@ def huge():
-    step_49()
+    step_49_renamed()
"""
        builder = RepoContextBuilder(root=repo, index=build_index(repo))
        bundle = builder.build(parse_diff(diff).reviewable, budget_tokens=20_000)
        section = next(s for s in bundle.sections if s.label == "ENCLOSING_SYMBOLS")
        assert "lines elided" in section.content


class TestCallersSection:
    def test_lists_call_sites_with_exact_locations(self, builder: RepoContextBuilder) -> None:
        # THE capability a diff-only reviewer structurally lacks.
        bundle = builder.build(_files(), budget_tokens=20_000)
        section = next(s for s in bundle.sections if s.label == "CALLERS_OF_CHANGED_SYMBOLS")
        assert "svc/checkout.py:5" in section.content
        assert "svc/billing.py:5" in section.content

    def test_caller_snippets_show_the_actual_call(self, builder: RepoContextBuilder) -> None:
        bundle = builder.build(_files(), budget_tokens=20_000)
        section = next(s for s in bundle.sections if s.label == "CALLERS_OF_CHANGED_SYMBOLS")
        assert "compute_fee(order.total, 0.05)" in section.content

    def test_defining_file_is_not_listed_as_its_own_caller(self, builder: RepoContextBuilder) -> None:
        bundle = builder.build(_files(), budget_tokens=20_000)
        section = next(s for s in bundle.sections if s.label == "CALLERS_OF_CHANGED_SYMBOLS")
        assert "lib/pricing.py:" not in section.content.split("defined in")[1]

    def test_ambiguity_warning_is_included_when_the_name_collides(self, repo: Path) -> None:
        # Name-based resolution is honest about its limits in the prompt itself, so the
        # model can hedge instead of citing a call site with false confidence.
        (repo / "svc" / "other.py").write_text(
            "def compute_fee(x):\n    return x\n", encoding="utf-8"
        )
        builder = RepoContextBuilder(root=repo, index=build_index(repo))
        bundle = builder.build(_files(), budget_tokens=20_000)
        section = next(s for s in bundle.sections if s.label == "CALLERS_OF_CHANGED_SYMBOLS")
        assert "CAUTION" in section.content
        assert "name-based" in section.content

    def test_unsupported_callers_are_marked(self, repo: Path) -> None:
        (repo / "svc" / "noimport.py").write_text(
            "def go(order):\n    return compute_fee(order.total, 1)\n", encoding="utf-8"
        )
        builder = RepoContextBuilder(root=repo, index=build_index(repo))
        bundle = builder.build(_files(), budget_tokens=20_000)
        section = next(s for s in bundle.sections if s.label == "CALLERS_OF_CHANGED_SYMBOLS")
        assert "[no import of this symbol found]" in section.content


class TestCalleesSection:
    def test_signatures_of_repo_local_callees_are_included(self, repo: Path) -> None:
        diff = """diff --git a/svc/checkout.py b/svc/checkout.py
index 1..2 100644
--- a/svc/checkout.py
+++ b/svc/checkout.py
@@ -5,1 +5,1 @@ def checkout(order):
-    fee = compute_fee(order.total, 0.05)
+    fee = compute_fee(order.total, 0.05, "INR")
"""
        builder = RepoContextBuilder(root=repo, index=build_index(repo))
        bundle = builder.build(parse_diff(diff).reviewable, budget_tokens=20_000)
        section = next(s for s in bundle.sections if s.label == "CALLEE_SIGNATURES")
        assert "def compute_fee(amount, rate, currency):" in section.content

    def test_stdlib_and_third_party_calls_are_not_guessed_at(self, repo: Path) -> None:
        diff = """diff --git a/svc/checkout.py b/svc/checkout.py
index 1..2 100644
--- a/svc/checkout.py
+++ b/svc/checkout.py
@@ -5,1 +5,1 @@ def checkout(order):
-    fee = compute_fee(order.total, 0.05)
+    fee = json.dumps(compute_fee(order.total, 0.05))
"""
        builder = RepoContextBuilder(root=repo, index=build_index(repo))
        bundle = builder.build(parse_diff(diff).reviewable, budget_tokens=20_000)
        section = next((s for s in bundle.sections if s.label == "CALLEE_SIGNATURES"), None)
        if section is not None:
            assert "dumps" not in section.content


class TestTestsSection:
    def test_reports_which_tests_exercise_a_changed_symbol(self, builder: RepoContextBuilder) -> None:
        bundle = builder.build(_files(), budget_tokens=20_000)
        section = next(s for s in bundle.sections if s.label == "RELATED_TESTS")
        assert "tests/test_pricing.py" in section.content

    def test_says_so_explicitly_when_nothing_tests_it(self, repo: Path) -> None:
        # An absence the tests pass can act on. Silence would be indistinguishable from
        # "we did not look".
        (repo / "tests" / "test_pricing.py").unlink()
        builder = RepoContextBuilder(root=repo, index=build_index(repo))
        bundle = builder.build(_files(), budget_tokens=20_000)
        section = next(s for s in bundle.sections if s.label == "RELATED_TESTS")
        assert "NO test file references this symbol" in section.content

    @pytest.mark.parametrize(
        "path",
        [
            "tests/test_x.py",
            "src/foo_test.py",
            "web/App.test.tsx",
            "web/App.spec.ts",
            "web/__tests__/App.tsx",
        ],
    )
    def test_recognises_test_paths_across_ecosystems(self, path: str) -> None:
        assert is_test_path(path)

    @pytest.mark.parametrize(
        "path",
        [
            "src/latest_prices.py",  # "la-test_-prices": substring matching fails here
            "lib/contest.py",
            "app/protest_handler.ts",
            "src/testing_utils.py",
            "lib/attestation.py",
        ],
    )
    def test_does_not_mistake_ordinary_files_for_tests(self, path: str) -> None:
        # A source file misread as a test would be reported as its own test coverage,
        # which turns a missing-tests finding into a silently wrong one.
        assert not is_test_path(path)

    def test_conftest_counts_as_a_test_file(self) -> None:
        assert is_test_path("tests/conftest.py")


class TestConventions:
    def test_reads_linters_and_line_length_from_pyproject(self, repo: Path) -> None:
        pack = load_conventions(repo)
        assert pack.line_length == 100
        assert {"ruff", "mypy"} <= set(pack.linters)

    def test_keeps_only_the_code_sections_of_a_contributing_guide(self, repo: Path) -> None:
        pack = load_conventions(repo)
        assert "type annotations on every public function" in pack.guide_excerpt
        assert "Be excellent to each other" not in pack.guide_excerpt

    def test_tells_the_model_not_to_restate_linter_findings(self, repo: Path) -> None:
        assert "subtracted from yours" in load_conventions(repo).render()

    def test_repo_with_no_config_yields_nothing(self, tmp_path: Path) -> None:
        # No config means no conventions to enforce, which is the correct outcome rather
        # than an invitation to apply generic style opinions.
        pack = load_conventions(tmp_path)
        assert pack.is_empty and pack.render() == ""

    def test_broken_pyproject_does_not_break_the_review(self, repo: Path) -> None:
        (repo / "pyproject.toml").write_text("[tool.ruff\nline-length = ", encoding="utf-8")
        pack = load_conventions(repo)
        assert pack.line_length is None  # unparseable, but no exception


class TestBudgeting:
    def test_sections_are_priority_ordered(self, builder: RepoContextBuilder) -> None:
        bundle = builder.build(_files(), budget_tokens=20_000)
        labels = bundle.labels()
        assert labels[0] == "ENCLOSING_SYMBOLS"
        assert labels.index("CALLERS_OF_CHANGED_SYMBOLS") < labels.index("PROJECT_CONVENTIONS")

    def test_tight_budget_keeps_the_enclosing_symbol(self, builder: RepoContextBuilder) -> None:
        bundle = builder.build(_files(), budget_tokens=120)
        assert bundle.labels()[0] == "ENCLOSING_SYMBOLS"
        assert bundle.dropped

    def test_zero_budget_produces_an_empty_bundle(self, builder: RepoContextBuilder) -> None:
        bundle = builder.build(_files(), budget_tokens=0)
        assert bundle.sections == []
        assert bundle.dropped == [("all", "no context budget")]

    def test_bundle_never_exceeds_its_budget(self, builder: RepoContextBuilder) -> None:
        for budget in (100, 250, 500, 1000, 5000):
            assert builder.build(_files(), budget_tokens=budget).total_tokens <= budget


class TestDegradation:
    def test_file_missing_from_the_checkout_is_survivable(self, repo: Path) -> None:
        # A rename we did not follow, or a shallow clone. The review must still run.
        builder = RepoContextBuilder(root=repo, index=build_index(repo))
        (repo / "lib" / "pricing.py").unlink()
        bundle = builder.build(_files(), budget_tokens=20_000)
        assert not any(s.label == "ENCLOSING_SYMBOLS" for s in bundle.sections)

    def test_no_semantic_layer_means_no_similar_code_section(self, builder: RepoContextBuilder) -> None:
        bundle = builder.build(_files(), budget_tokens=20_000)
        assert not any(s.label == "SIMILAR_CODE_IN_THIS_REPO" for s in bundle.sections)
