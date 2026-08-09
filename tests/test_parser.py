"""tree-sitter symbol extraction across python / typescript / tsx / javascript."""

from __future__ import annotations

import pytest

from patchpilot.context.parser import Symbol, get_language, parse_file

PY = b'''"""Banking."""

import os

CONSTANT = 1


class Account:
    """An account."""

    def __init__(self, balance):
        self.balance = balance

    def withdraw(self, amount):
        if amount > self.balance:
            raise ValueError("insufficient")
        self.balance -= amount
        return self.balance


def transfer(src, dst, amount):
    def validate(value):
        return value > 0

    if not validate(amount):
        raise ValueError
    src.withdraw(amount)
'''

TS = b"""export interface User {
  id: string;
}

type Handler = (req: Request) => Response;

export class Repo {
  private db: Db;

  async findUser(id: string): Promise<User | null> {
    return this.db.query(id);
  }

  static build(): Repo {
    return new Repo();
  }
}

export function greet(user: User): string {
  return `hello ${user.id}`;
}

export const handleRequest = async (req: Request) => {
  return new Response("ok");
};

const helper = function (x: number) {
  return x * 2;
};
"""

TSX = b"""export const Button = ({ label }: { label: string }) => {
  return <button>{label}</button>;
};

export function Panel() {
  return <div><Button label="go" /></div>;
}
"""


class TestGrammarsLoad:
    @pytest.mark.parametrize("language", ["python", "typescript", "tsx", "javascript"])
    def test_every_supported_grammar_loads(self, language: str) -> None:
        # ABI drift between the core and a grammar wheel is the failure that takes the
        # whole context builder offline, so it is asserted rather than assumed.
        assert get_language(language).node_kind_count > 0

    def test_unknown_language_is_rejected_clearly(self) -> None:
        with pytest.raises(ValueError, match="unsupported language"):
            get_language("cobol")


class TestPythonSymbols:
    def _parsed(self):
        return parse_file("bank.py", PY, "python")

    def test_finds_classes_methods_and_functions(self) -> None:
        names = {s.qualified_name for s in self._parsed().symbols}
        assert {"Account", "Account.withdraw", "Account.__init__", "transfer"} <= names

    def test_methods_are_qualified_by_their_class(self) -> None:
        withdraw = next(s for s in self._parsed().symbols if s.name == "withdraw")
        assert withdraw.parent == "Account"
        assert withdraw.qualified_name == "Account.withdraw"

    def test_nested_function_is_not_qualified_by_its_enclosing_function(self) -> None:
        # A closure is not a member. Calling it `transfer.validate` implies an access
        # path callers do not have.
        validate = next(s for s in self._parsed().symbols if s.name == "validate")
        assert validate.parent is None

    def test_enclosing_symbol_is_the_innermost_match(self) -> None:
        parsed = self._parsed()
        line = PY.decode().splitlines().index("        self.balance -= amount") + 1
        enclosing = parsed.enclosing_symbol(line)
        assert enclosing is not None
        assert enclosing.qualified_name == "Account.withdraw"

    def test_enclosing_symbol_of_module_level_code_is_none(self) -> None:
        parsed = self._parsed()
        line = PY.decode().splitlines().index("CONSTANT = 1") + 1
        assert parsed.enclosing_symbol(line) is None

    def test_symbol_text_round_trips(self) -> None:
        parsed = self._parsed()
        withdraw = next(s for s in parsed.symbols if s.name == "withdraw")
        text = parsed.text_of(withdraw)
        assert text.startswith("def withdraw(self, amount):")
        assert "return self.balance" in text


class TestTypeScriptSymbols:
    def _parsed(self):
        return parse_file("repo.ts", TS, "typescript")

    def test_finds_classes_methods_interfaces_and_functions(self) -> None:
        names = {s.qualified_name for s in self._parsed().symbols}
        assert {"User", "Repo", "Repo.findUser", "Repo.build", "greet"} <= names

    def test_finds_arrow_functions_bound_to_a_const(self) -> None:
        # The common form in modern TS. Missing it would leave most of a React or Express
        # codebase with no resolvable enclosing symbol at all.
        names = {s.name for s in self._parsed().symbols}
        assert "handleRequest" in names
        assert "helper" in names

    def test_finds_type_aliases(self) -> None:
        assert "Handler" in {s.name for s in self._parsed().symbols}

    def test_enclosing_symbol_inside_a_method(self) -> None:
        parsed = self._parsed()
        line = TS.decode().splitlines().index("    return this.db.query(id);") + 1
        enclosing = parsed.enclosing_symbol(line)
        assert enclosing is not None and enclosing.qualified_name == "Repo.findUser"

    def test_enclosing_symbol_inside_an_arrow_function(self) -> None:
        parsed = self._parsed()
        line = TS.decode().splitlines().index('  return new Response("ok");') + 1
        enclosing = parsed.enclosing_symbol(line)
        assert enclosing is not None and enclosing.name == "handleRequest"


class TestTsxSymbols:
    def test_jsx_components_are_found(self) -> None:
        parsed = parse_file("Button.tsx", TSX, "tsx")
        names = {s.name for s in parsed.symbols}
        assert {"Button", "Panel"} <= names

    def test_tsx_grammar_handles_jsx_without_errors(self) -> None:
        # The typescript grammar cannot parse JSX; using it here would produce a tree of
        # ERROR nodes and no usable symbols.
        assert parse_file("Button.tsx", TSX, "tsx").has_errors is False


class TestErrorTolerance:
    def test_broken_python_still_yields_symbols(self) -> None:
        # Files arrive mid-edit. The one that will not parse is often the one that most
        # needs reviewing.
        source = b"def good():\n    return 1\n\ndef broken(:\n    return 2\n"
        parsed = parse_file("x.py", source, "python")
        assert parsed.has_errors is True
        assert "good" in {s.name for s in parsed.symbols}

    def test_empty_file_is_handled(self) -> None:
        parsed = parse_file("empty.py", b"", "python")
        assert parsed.symbols == []
        assert parsed.enclosing_symbol(1) is None

    def test_invalid_utf8_does_not_crash(self) -> None:
        parsed = parse_file("x.py", b"def f():\n    return '\xff\xfe'\n", "python")
        assert "f" in {s.name for s in parsed.symbols}
        assert parsed.text_of(parsed.symbols[0])

    def test_wrong_language_for_content_degrades_quietly(self) -> None:
        # A .py file containing TypeScript is unusual but must not take the run down.
        parsed = parse_file("mislabelled.py", TS, "python")
        assert isinstance(parsed.symbols, list)


class TestSymbolGeometry:
    def test_lines_are_one_based_inclusive(self) -> None:
        parsed = parse_file("bank.py", PY, "python")
        account = next(s for s in parsed.symbols if s.name == "Account")
        lines = PY.decode().splitlines()
        assert lines[account.start_line - 1].startswith("class Account:")
        assert account.contains_line(account.start_line)
        assert account.contains_line(account.end_line)
        assert not account.contains_line(account.end_line + 1)

    def test_line_count(self) -> None:
        symbol = Symbol("f", "function_definition", 10, 14, 0, 0)
        assert symbol.line_count == 5
