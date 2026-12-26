"""Checks of the code examples in the public Markdown files and in public docstrings."""

from __future__ import annotations

import ast
import doctest
import inspect
import re
import textwrap
from pathlib import Path

import pytest

import aspy21

ROOT = Path(__file__).parent.parent
# The Markdown files users read; CHANGELOG describes past versions. Listed by name, so
# untracked local files are not checked
MARKDOWN = [
    ROOT / name
    for name in (
        "README.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "docs/BENCHMARKS.md",
        "examples/README.md",
    )
]
# Every page of the website, so that a new one is checked as well
WEBSITE = sorted((ROOT / "website").rglob("*.md"))
MARKDOWN += WEBSITE
ENUMS = (aspy21.IncludeFields, aspy21.OutputFormat, aspy21.ReaderType)


def markdown_blocks() -> list[tuple[str, str]]:
    """Return ("file:line", code) for each ```python block in the Markdown files."""
    blocks = []
    for path in MARKDOWN:
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(
            r"^([ \t]*)```(?:python|py)\n(.*?)^\1```", text, re.DOTALL | re.MULTILINE
        ):
            line = text.count("\n", 0, match.start()) + 2
            name = f"{path.relative_to(ROOT).as_posix()}:{line}"
            blocks.append((name, textwrap.dedent(match.group(2))))
    return blocks


def docstring_examples() -> list[tuple[str, str]]:
    """Return (qualified name, code) for each docstring with >>> examples."""
    parser = doctest.DocTestParser()
    examples = []
    for name in aspy21.__all__:
        obj = getattr(aspy21, name)
        members = [(name, obj)]
        if inspect.isclass(obj):
            members += [(f"{name}.{attr}", value) for attr, value in vars(obj).items()]
        for qualname, member in members:
            doc = inspect.getdoc(member) if callable(member) else None
            if doc and ">>>" in doc:
                code = "".join(example.source for example in parser.get_examples(doc))
                examples.append((qualname, code))
    return examples


def calls(tree: ast.AST, name: str) -> list[ast.Call]:
    """Return calls of a function or method with this name."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if called == name:
                found.append(node)
    return found


def check_example(code: str, where: str) -> None:
    tree = ast.parse(code, filename=where)

    for call in calls(tree, "AspenClient"):
        keywords = {k.arg for k in call.keywords}
        assert "datasource" in keywords, f"{where}: AspenClient() without datasource"

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            for enum in ENUMS:
                if node.value.id == enum.__name__:
                    assert node.attr in enum.__members__, f"{where}: no {enum.__name__}.{node.attr}"

    for method in ("read", "search"):
        parameters = inspect.signature(getattr(aspy21.AspenClient, method)).parameters
        for call in calls(tree, method):
            unknown = {k.arg for k in call.keywords if k.arg} - set(parameters)
            assert not unknown, f"{where}: {method}() has no {sorted(unknown)}"
            # start, end and the other options are keyword-only
            assert len(call.args) <= 1, f"{where}: {method}() with positional options"


def test_markdown_files_have_examples():
    names = [name.split(":")[0] for name, _ in markdown_blocks()]
    assert names.count("README.md") >= 4
    assert "website/index.md" in names
    assert sum(name.startswith("website/") for name in names) > 30
    assert "examples/README.md" in names


def test_readme_has_only_absolute_links():
    """The README is also the page on PyPI, where relative links are broken."""
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    targets = re.findall(r"\]\(([^)]*)\)", text)
    assert targets
    assert [target for target in targets if not target.startswith("https://")] == []


@pytest.mark.parametrize(
    ("where", "code"), markdown_blocks(), ids=[name for name, _ in markdown_blocks()]
)
def test_markdown_example(where, code):
    check_example(code, where)


def test_docstrings_have_examples():
    names = [name for name, _ in docstring_examples()]
    assert "AspenClient.read" in names
    assert "AspenClient.__init__" in names


@pytest.mark.parametrize(("name", "code"), docstring_examples(), ids=lambda v: str(v)[:30])
def test_docstring_example(name, code):
    check_example(code, name)


def test_package_is_typed():
    """PEP 561 marker, so type checkers use the package's annotations."""
    assert (Path(aspy21.__file__).parent / "py.typed").is_file()
