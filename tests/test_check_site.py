"""Tests for scripts/check_site.py, the check of the built documentation website."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
_spec = importlib.util.spec_from_file_location("check_site", ROOT / "scripts" / "check_site.py")
assert _spec is not None and _spec.loader is not None
check_site = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_site)


@pytest.fixture
def dirs(tmp_path):
    """A website/ folder with two pages, and the site built from it."""
    source, site = tmp_path / "website", tmp_path / "site"
    (source / "guide").mkdir(parents=True)
    (site / "guide" / "read").mkdir(parents=True)
    (source / "index.md").write_text("# Start")
    (source / "guide" / "read.md").write_text("# Read")
    (site / "index.html").write_text(
        '<link rel="canonical" href="https://example.com/"><link rel="stylesheet" href="a.css">'
        '<a href="https://example.com/">link</a><script src="a.js"></script>'
    )
    (site / "guide" / "read" / "index.html").write_text("Read")
    (site / "404.html").write_text("Not found")
    (site / "search.json").write_text("{}")
    (site / "assets").mkdir()
    (site / "assets" / "main.css").write_text("")
    (source / "logo.svg").write_text("<svg/>")
    (site / "logo.svg").write_text("<svg/>")
    return source, site


def test_good_site(dirs):
    assert check_site.check(*dirs) == []


def test_page_from_elsewhere(dirs):
    source, site = dirs
    (site / "plans").mkdir()
    (site / "plans" / "index.html").write_text("Plans")
    for name in (".env", "data.json", "notes.md"):
        (site / name).write_text("Notes")
    assert check_site.check(source, site) == [
        "plans/index.html: does not come from website/",
        ".env: does not come from website/",
        "data.json: does not come from website/",
        "notes.md: does not come from website/",
    ]


def test_missing_page(dirs):
    source, site = dirs
    (source / "new.md").write_text("# New")
    assert check_site.check(source, site) == ["new/index.html: was not built"]


def test_symbolic_link(dirs, tmp_path):
    source, site = dirs
    try:
        (source / "private").symlink_to(tmp_path)
    except OSError:
        pytest.skip("no permission to create symbolic links")
    assert "private: is a symbolic link" in check_site.check(source, site)


@pytest.mark.parametrize(
    "html",
    [
        '<link rel="stylesheet" href="https://fonts.example.com/css">',
        '<link rel="preconnect" href="https://fonts.example.com/css">',
        '<script src="https://fonts.example.com/css"></script>',
        '<img src="https://fonts.example.com/css">',
    ],
)
def test_page_loads_from_another_server(dirs, html):
    source, site = dirs
    (site / "index.html").write_text(html)
    assert check_site.check(source, site) == ["index.html: loads https://fonts.example.com/css"]


def test_no_symbolic_links_in_website():
    assert [path for path in (ROOT / "website").rglob("*") if path.is_symlink()] == []


def test_config_builds_only_website():
    """docs/ can hold files that are not public."""
    config = (ROOT / "mkdocs.yml").read_text(encoding="utf-8").splitlines()
    assert "docs_dir: website" in config
    assert "      base_path: [CHANGELOG.md]" in config
