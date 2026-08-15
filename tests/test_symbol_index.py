"""The repo-wide symbol index, including the limits of name-based resolution."""

from __future__ import annotations

from pathlib import Path

import pytest

from patchpilot.context.index import SymbolIndex, build_index, extract_import_tokens
from patchpilot.context.parser import parse_file

PRICING = """from decimal import Decimal


def compute_fee(amount, rate):
    return amount * rate


def unused_helper():
    return None
"""

CHECKOUT = """from lib.pricing import compute_fee


def checkout(order):
    fee = compute_fee(order.total, 0.05)
    return order.total + fee
"""

BILLING = """from lib import pricing


def invoice(order):
    return pricing.compute_fee(order.total, 0.02)
"""

UNRELATED = """def compute_fee(x):
    \"\"\"A different compute_fee entirely — same name, different module.\"\"\"
    return x


def run():
    return compute_fee(1)
"""

CART_TS = """import { computeFee } from "../lib/pricing";

export function checkout(order: Order): number {
  const fee = computeFee(order.total, 0.05);
  return order.total + fee;
}
"""

PRICING_TS = """export function computeFee(amount: number, rate: number): number {
  return amount * rate;
}
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "lib").mkdir()
    (tmp_path / "svc").mkdir()
    (tmp_path / "web").mkdir()
    (tmp_path / "node_modules" / "junk").mkdir(parents=True)

    (tmp_path / "lib" / "pricing.py").write_text(PRICING, encoding="utf-8")
    (tmp_path / "svc" / "checkout.py").write_text(CHECKOUT, encoding="utf-8")
    (tmp_path / "svc" / "billing.py").write_text(BILLING, encoding="utf-8")
    (tmp_path / "svc" / "unrelated.py").write_text(UNRELATED, encoding="utf-8")
    (tmp_path / "web" / "pricing.ts").write_text(PRICING_TS, encoding="utf-8")
    (tmp_path / "web" / "cart.ts").write_text(CART_TS, encoding="utf-8")
    (tmp_path / "node_modules" / "junk" / "index.js").write_text("function compute_fee(){}", "utf-8")
    (tmp_path / "package-lock.json").write_text('{"name": "x"}', encoding="utf-8")
    return tmp_path


class TestBuilding:
    def test_indexes_source_and_skips_vendored(self, repo: Path) -> None:
        with build_index(repo) as index:
            paths = {d.path for d in index.definitions_of("compute_fee")}
            assert "lib/pricing.py" in paths
            # node_modules must never be indexed: it is enormous and never actionable.
            assert not any("node_modules" in p for p in paths)

    def test_records_index_size_metadata(self, repo: Path) -> None:
        with build_index(repo) as index:
            assert int(index.get_meta("indexed_files") or 0) == 6
            assert index.symbol_count > 0 and index.reference_count > 0

    def test_file_cap_is_logged_not_silent(self, repo: Path) -> None:
        with build_index(repo, max_files=2) as index:
            assert int(index.get_meta("indexed_files") or 0) == 2


class TestDefinitions:
    def test_finds_a_definition_with_its_span(self, repo: Path) -> None:
        with build_index(repo) as index:
            definitions = [d for d in index.definitions_of("compute_fee") if d.path == "lib/pricing.py"]
            assert len(definitions) == 1
            assert definitions[0].kind == "function_definition"
            assert definitions[0].start_line == 4

    def test_unknown_name_returns_empty(self, repo: Path) -> None:
        with build_index(repo) as index:
            assert index.definitions_of("no_such_symbol") == []


class TestReferences:
    def test_finds_callers_across_files(self, repo: Path) -> None:
        # This is the capability a diff-only reviewer structurally lacks.
        with build_index(repo) as index:
            result = index.references_to("compute_fee", defining_path="lib/pricing.py")
            paths = {r.path for r in result.references}
            assert {"svc/checkout.py", "svc/billing.py"} <= paths

    def test_excludes_the_defining_file(self, repo: Path) -> None:
        with build_index(repo) as index:
            result = index.references_to("compute_fee", defining_path="lib/pricing.py")
            assert all(r.path != "lib/pricing.py" for r in result.references)

    def test_reference_carries_an_exact_line(self, repo: Path) -> None:
        # A finding that says "breaks svc/checkout.py:5" is checkable; "breaks callers"
        # is not.
        with build_index(repo) as index:
            result = index.references_to("compute_fee", defining_path="lib/pricing.py")
            checkout = next(r for r in result.references if r.path == "svc/checkout.py")
            assert checkout.line == 5

    def test_method_call_syntax_is_captured(self, repo: Path) -> None:
        # `pricing.compute_fee(...)` must count as a caller just as much as a bare call.
        with build_index(repo) as index:
            result = index.references_to("compute_fee", defining_path="lib/pricing.py")
            assert any(r.path == "svc/billing.py" for r in result.references)

    def test_typescript_references_are_found(self, repo: Path) -> None:
        with build_index(repo) as index:
            result = index.references_to("computeFee", defining_path="web/pricing.ts")
            assert [r.path for r in result.references] == ["web/cart.ts"]

    def test_fan_in_counts_external_uses(self, repo: Path) -> None:
        with build_index(repo) as index:
            assert index.fan_in("compute_fee", defining_path="lib/pricing.py") >= 3
            assert index.fan_in("unused_helper", defining_path="lib/pricing.py") == 0


class TestNameCollisionHonesty:
    def test_ambiguity_is_reported_not_hidden(self, repo: Path) -> None:
        # `compute_fee` is defined in lib/pricing.py AND svc/unrelated.py. Name-based
        # resolution cannot tell them apart, so the caller is told rather than misled.
        with build_index(repo) as index:
            result = index.references_to("compute_fee", defining_path="lib/pricing.py")
            assert result.definition_count == 2
            assert result.is_ambiguous is True

    def test_unambiguous_name_is_marked_so(self, repo: Path) -> None:
        with build_index(repo) as index:
            assert index.references_to("invoice").is_ambiguous is False

    def test_cross_language_name_collision_is_not_counted(self, repo: Path) -> None:
        # `checkout` exists as a Python function AND a TypeScript function. Without a
        # language filter that reads as an ambiguous symbol with two definitions, which
        # would de-rate a perfectly sound finding for no reason — a Python caller can
        # never be a TypeScript function.
        with build_index(repo) as index:
            assert index.references_to("checkout").definition_count == 2
            scoped = index.references_to("checkout", language="python")
            assert scoped.definition_count == 1
            assert scoped.is_ambiguous is False

    def test_language_filter_excludes_foreign_callers(self, repo: Path) -> None:
        with build_index(repo) as index:
            result = index.references_to("computeFee", defining_path="web/pricing.ts", language="tsx")
            # tsx/ts/js resolve as one family, so a .ts caller is still found from tsx.
            assert [r.path for r in result.references] == ["web/cart.ts"]
            assert index.references_to("computeFee", language="python").references == []

    def test_import_support_separates_likely_from_unlikely_callers(self, repo: Path) -> None:
        # svc/checkout.py imports the name; svc/unrelated.py defines its own. Both appear
        # as references, but only the first is import-supported evidence.
        with build_index(repo) as index:
            result = index.references_to("compute_fee", defining_path="lib/pricing.py")
            supported = {r.path for r in result.supported}
            assert "svc/checkout.py" in supported
            assert "svc/unrelated.py" not in supported


class TestImportTokens:
    def test_python_from_import(self) -> None:
        tokens = extract_import_tokens(parse_file("a.py", CHECKOUT.encode(), "python"))
        assert "compute_fee" in tokens and "pricing" in tokens

    def test_python_module_import(self) -> None:
        tokens = extract_import_tokens(parse_file("a.py", BILLING.encode(), "python"))
        assert "pricing" in tokens

    def test_typescript_relative_import_contributes_its_leaf(self) -> None:
        tokens = extract_import_tokens(parse_file("a.ts", CART_TS.encode(), "typescript"))
        assert "computeFee" in tokens
        assert "pricing" in tokens

    def test_file_with_no_imports(self) -> None:
        source = b"def solo():\n    return 1\n"
        assert extract_import_tokens(parse_file("a.py", source, "python")) == set()

    def test_plain_import_is_captured(self) -> None:
        tokens = extract_import_tokens(parse_file("a.py", PRICING.encode(), "python"))
        assert {"decimal", "Decimal"} <= tokens


class TestFileEnumeration:
    def test_gitignored_trees_are_not_indexed(self, repo: Path) -> None:
        # Found by dogfooding: rglob picked up the benchmark's cloned corpora, so this
        # project indexed 339 files instead of 40 and `requests`' symbols competed with
        # its own in every lookup — making real symbols look ambiguous for no reason.
        import subprocess

        subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
        (repo / ".gitignore").write_text("vendored_corpus/\n", encoding="utf-8")
        corpus = repo / "vendored_corpus"
        corpus.mkdir()
        (corpus / "clash.py").write_text(
            "def compute_fee(a, b, c):\n    return a\n" * 20, encoding="utf-8"
        )

        with build_index(repo) as index:
            paths = {d.path for d in index.definitions_of("compute_fee")}
            assert "lib/pricing.py" in paths
            assert not any("vendored_corpus" in p for p in paths)

    def test_untracked_new_files_are_still_indexed(self, repo: Path) -> None:
        # A pull request is largely about files that are new, so "tracked only" would be
        # exactly the wrong rule.
        import subprocess

        subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
        (repo / "lib" / "brand_new.py").write_text(
            "def freshly_added(x):\n    return x\n" * 20, encoding="utf-8"
        )
        with build_index(repo) as index:
            assert index.definitions_of("freshly_added")

    def test_non_git_directory_still_indexes(self, repo: Path) -> None:
        with build_index(repo) as index:
            assert index.definitions_of("compute_fee")


class TestPersistence:
    def test_index_survives_a_round_trip_to_disk(self, repo: Path, tmp_path: Path) -> None:
        # The Action caches this file between runs, so it has to actually reopen.
        database = tmp_path / "index.sqlite"
        with build_index(repo, database=database) as index:
            expected = index.symbol_count

        with SymbolIndex(database) as reopened:
            assert reopened.symbol_count == expected
            assert reopened.definitions_of("compute_fee")
