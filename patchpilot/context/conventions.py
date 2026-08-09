"""What this repository's own rules are.

The conventions pass is the one most likely to generate noise, because "good style" in the
abstract is an opinion and every reviewer has a different one. The fix is to stop reviewing
against an abstraction: a convention is only reportable here if it is written down in the
repo's own configuration, or demonstrated by the repo's own code.

So this module reads what the project already declares — linter configs, formatter line
lengths, contributor guidelines — rather than asserting anything. If a repo has no config
at all, the conventions pass gets nothing and should say nothing, which is the correct
behaviour and not a gap to be filled with defaults.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from patchpilot.logging import get_logger

log = get_logger(__name__)

#: Config files worth reading, and how much of one is worth including.
_CONFIG_FILES = (
    "pyproject.toml",
    "setup.cfg",
    "ruff.toml",
    ".ruff.toml",
    ".flake8",
    ".eslintrc.json",
    ".eslintrc",
    "eslint.config.js",
    "eslint.config.mjs",
    ".prettierrc",
    ".prettierrc.json",
    "tsconfig.json",
    ".editorconfig",
)

_GUIDE_FILES = ("CONTRIBUTING.md", "CONTRIBUTING.rst", "docs/CONTRIBUTING.md", ".github/CONTRIBUTING.md")

#: Only the parts of a contributing guide that are about code. A guide is mostly about
#: how to open an issue, sign a CLA and behave in comments — none of which a reviewer can
#: check on a diff, and all of which would crowd out the context that matters.
_GUIDE_HEADING = re.compile(
    r"^#{1,4}\s*.*(cod(e|ing)|style|convention|lint|format|test|type|naming|commit)",
    re.IGNORECASE,
)

MAX_GUIDE_CHARS = 2500
MAX_CONFIG_CHARS = 1500


@dataclass
class ConventionPack:
    """Everything the repository says about how it wants to be written."""

    configs: dict[str, str] = field(default_factory=dict)
    guide_excerpt: str = ""
    line_length: int | None = None
    #: Linters this repo already runs. Their findings are subtracted from ours, so knowing
    #: which exist is also a precision control.
    linters: list[str] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not self.configs and not self.guide_excerpt

    def render(self) -> str:
        if self.is_empty:
            return ""
        parts: list[str] = []
        if self.linters:
            parts.append(f"Linters configured in this repository: {', '.join(sorted(self.linters))}.")
            parts.append(
                "Their output is produced separately and subtracted from yours. Do not report "
                "anything one of them already catches."
            )
        if self.line_length:
            parts.append(f"Configured maximum line length: {self.line_length}.")
        for name, body in sorted(self.configs.items()):
            parts.append(f"\n--- {name} ---\n{body}")
        if self.guide_excerpt:
            parts.append(f"\n--- contributing guide (code sections) ---\n{self.guide_excerpt}")
        return "\n".join(parts)


def load_conventions(root: Path) -> ConventionPack:
    pack = ConventionPack()

    for name in _CONFIG_FILES:
        path = root / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        pack.configs[name] = text[:MAX_CONFIG_CHARS]

        lowered = text.lower()
        if name == "pyproject.toml":
            _read_pyproject(text, pack)
        if "eslint" in name or "eslint" in lowered:
            pack.linters.append("eslint")
        if "prettier" in name:
            pack.linters.append("prettier")

    for name in _GUIDE_FILES:
        path = root / name
        if path.is_file():
            pack.guide_excerpt = _code_sections(path.read_text(encoding="utf-8", errors="replace"))
            break

    pack.linters = sorted(set(pack.linters))
    return pack


def _read_pyproject(text: str, pack: ConventionPack) -> None:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        # A repo with a broken pyproject.toml still deserves a review.
        log.info("conventions.unparseable_pyproject")
        return

    tools = data.get("tool", {})
    if not isinstance(tools, dict):
        return
    for tool_name in ("ruff", "flake8", "black", "mypy", "pylint"):
        if tool_name in tools:
            pack.linters.append(tool_name)

    for section in (tools.get("ruff"), tools.get("black")):
        if isinstance(section, dict):
            length = section.get("line-length") or section.get("line_length")
            if isinstance(length, int):
                pack.line_length = length


def _code_sections(markdown: str) -> str:
    """Keep only the sections of a contributing guide that describe code."""
    lines = markdown.splitlines()
    kept: list[str] = []
    capturing = False

    for line in lines:
        if line.startswith("#"):
            capturing = bool(_GUIDE_HEADING.match(line))
        if capturing:
            kept.append(line)
        if sum(len(k) for k in kept) > MAX_GUIDE_CHARS:
            break

    return "\n".join(kept)[:MAX_GUIDE_CHARS].strip()
