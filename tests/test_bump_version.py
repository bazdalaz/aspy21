"""Tests for the version computation in scripts/bump_version.py (no git involved)."""

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "bump_version", Path(__file__).parent.parent / "scripts" / "bump_version.py"
)
assert _spec is not None and _spec.loader is not None
bump_version = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bump_version)
next_version = bump_version.next_version


@pytest.mark.parametrize(
    ("last_tag", "part", "expected"),
    [
        ("v0.1.0", "major", "v1.0.0"),
        ("v0.1.0", "minor", "v0.2.0"),
        ("v0.1.0", "patch", "v0.1.1"),  # not v0.1.2: starts from the tag, not a dev version
        ("v0.1.0", "beta", "v0.1.1b1"),
        ("v0.1.0", "rc", "v0.1.1rc1"),
        ("v0.1.0", "release", "v0.1.0"),
        ("v0.2.0b1", "beta", "v0.2.0b2"),
        ("v0.2.0b1", "rc", "v0.2.0rc1"),
        ("v0.2.0b1", "release", "v0.2.0"),
        ("v0.2.0a2", "beta", "v0.2.0b1"),
        ("v0.2.0rc1", "rc", "v0.2.0rc2"),
        ("v0.2.0rc1", "release", "v0.2.0"),
        ("v0.2.0rc1", "minor", "v0.3.0"),
    ],
)
def test_next_version(last_tag, part, expected):
    assert next_version(last_tag, part) == expected


def test_patch_from_prerelease_skips_the_release():
    """patch counts from the prerelease's base version; use release to get v0.2.0."""
    assert next_version("v0.2.0b1", "patch") == "v0.2.1"
    assert next_version("v0.2.0b1", "release") == "v0.2.0"


def test_beta_after_rc_is_refused():
    with pytest.raises(ValueError, match="back to a beta"):
        next_version("v0.2.0rc1", "beta")


@pytest.mark.parametrize("tag", ["", "v1", "v0.1", "0.1.0.dev1+gabc", "v0.1.1.dev1+gabc", "latest"])
def test_unparsable_tag(tag):
    with pytest.raises(ValueError, match="Cannot parse"):
        next_version(tag, "patch")


def test_invalid_part():
    with pytest.raises(ValueError, match="Invalid part"):
        next_version("v0.1.0", "huge")
