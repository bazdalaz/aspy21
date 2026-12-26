"""Check the built documentation website before it is published.

Every page must come from a Markdown file in website/, so that a changed setting or a link in
the folder cannot publish other files of the working copy. Pages must load nothing from other
servers, such as fonts or analytics.

Usage: python scripts/check_site.py (after `zensical build`)
"""

from __future__ import annotations

import sys
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).parent.parent

# Written by the build itself, without a file in website/. So is everything in assets/
GENERATED_PAGES = {Path("404.html")}
GENERATED_FILES = {Path("objects.inv"), Path("search.json"), Path("sitemap.xml")}
# <link> elements with these relations only name a page, the browser does not load it
LINK_ONLY = {"canonical", "alternate", "next", "prev", "author", "license", "edit"}


class _Loads(HTMLParser):
    """Collects the addresses that a page loads by itself."""

    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "link" and not LINK_ONLY.intersection((values.get("rel") or "").split()):
            self.urls.append(values.get("href") or "")
        if tag in {"script", "img", "iframe", "source", "video", "audio", "embed"}:
            self.urls.append(values.get("src") or "")


def page_for(source: Path) -> Path:
    """Return the built page of a Markdown file; both paths are relative."""
    if source.stem in {"index", "README"}:
        return source.parent / "index.html"
    return source.with_suffix("") / "index.html"


def check(source_dir: Path, site_dir: Path) -> list[str]:
    """Return the problems found in a built site."""
    problems = [
        f"{path.relative_to(source_dir)}: is a symbolic link"
        for path in sorted(source_dir.rglob("*"))
        if path.is_symlink()
    ]
    if source_dir.is_symlink():
        problems.append(f"{source_dir.name}: is a symbolic link")

    expected = {page_for(path.relative_to(source_dir)) for path in source_dir.rglob("*.md")}
    built = {path.relative_to(site_dir) for path in site_dir.rglob("*.html")}
    problems += [
        f"{page.as_posix()}: does not come from {source_dir.name}/"
        for page in sorted(built - expected - GENERATED_PAGES)
    ]
    problems += [f"{page.as_posix()}: was not built" for page in sorted(expected - built)]

    # Other files are copied as they are, so each must be in the source folder
    others = {
        path.relative_to(site_dir)
        for path in site_dir.rglob("*")
        if path.is_file() and path.suffix != ".html"
    }
    problems += [
        f"{path.as_posix()}: does not come from {source_dir.name}/"
        for path in sorted(others - GENERATED_FILES)
        if path.parts[0] != "assets" and not (source_dir / path).is_file()
    ]

    for page in sorted(built):
        loads = _Loads()
        loads.feed((site_dir / page).read_text(encoding="utf-8"))
        problems += [
            f"{page.as_posix()}: loads {url}"
            for url in loads.urls
            if url.startswith(("http://", "https://", "//"))
        ]
    return problems


def main() -> int:
    site_dir = ROOT / "site"
    if not (site_dir / "index.html").is_file():
        print("No website in site/: build it first", file=sys.stderr)
        return 1
    problems = check(ROOT / "website", site_dir)
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print(f"{len(list(site_dir.rglob('*.html')))} pages checked")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
