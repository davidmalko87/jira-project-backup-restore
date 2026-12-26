# tests/test_repository.py — Rules for the source code as a whole
# Author: David Malko

"""What no other test would notice: output that isn't ASCII, versions that differ."""

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from jira_tool import __version__

ROOT = Path(__file__).parent.parent


def _strings(source: str) -> Iterator[tuple[int, str]]:
    """Yield the line and the text of every string except the docstrings."""
    tree = ast.parse(source)
    docstrings = {
        id(node.body[0].value) for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and ast.get_docstring(node, clean=False) is not None
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstrings:
                yield node.lineno, node.value


@pytest.mark.parametrize(
    "path", [ROOT / "main.py", *sorted((ROOT / "jira_tool").glob("*.py"))], ids=lambda p: p.name,
)
def test_messages_are_plain_ascii(path: Path) -> None:
    """Windows writes redirected output in its code page, which has no such dash
    or line, or has them as bytes that a UTF-8 log viewer can't read.
    """
    source = path.read_text(encoding="utf-8")
    assert [(line, text) for line, text in _strings(source) if not text.isascii()] == []


def test_every_place_has_the_same_version() -> None:
    package = re.search(r'^version = "(.+)"$', _read("pyproject.toml"), re.MULTILINE)
    newest = re.search(r"^## \[(.+?)\]", _read("CHANGELOG.md"), re.MULTILINE)
    menu = re.search(r"Jira Backup & Restore Tool v(\S+)", _read("README.md"))
    assert [match[1] for match in (package, newest, menu)] == [__version__] * 3


def test_every_package_is_named() -> None:
    """setuptools refuses to look for them itself next to a folder like backups/."""
    named = re.search(r"^packages = \[(.+)\]$", _read("pyproject.toml"), re.MULTILINE)
    assert re.findall(r'"(.+?)"', named[1]) == sorted(
        path.parent.relative_to(ROOT).as_posix().replace("/", ".")
        for path in ROOT.glob("jira_tool/**/__init__.py")
    )


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")
