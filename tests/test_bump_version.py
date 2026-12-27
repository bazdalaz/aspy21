"""Tests for scripts/bump_version.py: version computation and the --push guard.

No git command runs: the guard and main() are tested with a fake git.
"""

import importlib.util
import subprocess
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


# --- --push guard -------------------------------------------------------------------

HEAD_SHA = "a" * 40


def _fake_git(
    *,
    branch: str | None = "main",
    status: str = "",
    fetch_ok: bool = True,
    origin: str = HEAD_SHA,
):
    """Return a fake git runner and the list of commands it was called with."""
    calls: list[tuple[str, ...]] = []

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        out, code, err = "", 0, ""
        if args[:1] == ("symbolic-ref",):
            if branch is None:
                code = 1
            else:
                out = branch + "\n"
        elif args[:1] == ("status",):
            out = status
        elif args[:1] == ("fetch",):
            if not fetch_ok:
                code, err = 128, "fatal: unable to access remote"
        elif args == ("rev-parse", "HEAD"):
            out = HEAD_SHA + "\n"
        elif args == ("rev-parse", "origin/main"):
            out = origin + "\n"
        return subprocess.CompletedProcess(["git", *args], code, out, err)

    return git, calls


def test_push_allowed_on_published_main():
    git, calls = _fake_git()
    assert bump_version.check_push_allowed(git) is None
    assert ("fetch", "origin", "main") in calls
    # Fetched before comparing with origin/main
    assert calls.index(("fetch", "origin", "main")) < calls.index(("rev-parse", "origin/main"))


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"branch": "fix/review-fixes"}, "not main"),
        ({"branch": None}, "detached"),
        ({"status": " M src/aspy21/client.py\n"}, "uncommitted"),
        ({"status": "?? notes.txt\n"}, "uncommitted"),
        ({"fetch_ok": False}, "fetch origin main failed"),
        ({"origin": "b" * 40}, "not origin/main"),
    ],
)
def test_push_refused(kwargs, match):
    git, _ = _fake_git(**kwargs)
    reason = bump_version.check_push_allowed(git)
    assert reason is not None
    assert match in reason


class _Recorder:
    """Stands in for subprocess.run in main(): answers git queries, records the rest."""

    def __init__(self, git):
        self.git = git
        self.commands: list[list[str]] = []

    def __call__(self, cmd, *args, **kwargs):
        self.commands.append(cmd)
        if cmd[:2] == ["git", "describe"]:
            return subprocess.CompletedProcess(cmd, 0, "v0.1.0\n", "")
        if cmd[:3] == ["git", "tag", "-l"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] in (["git", "tag"], ["git", "push"]):
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return self.git(*cmd[1:])


def _run_main(monkeypatch, argv, git):
    recorder = _Recorder(git)
    monkeypatch.setattr(bump_version.subprocess, "run", recorder)
    monkeypatch.setattr(bump_version.sys, "argv", ["bump_version.py", *argv])
    return recorder


def test_main_refused_push_creates_no_tag(monkeypatch, capsys):
    git, _ = _fake_git(branch="feature")
    recorder = _run_main(monkeypatch, ["patch", "--push", "--yes"], git)
    with pytest.raises(SystemExit) as exc:
        bump_version.main()
    assert exc.value.code == 1
    assert "refusing --push" in capsys.readouterr().err
    assert not [c for c in recorder.commands if c[:3] == ["git", "tag", "-a"]]
    assert not [c for c in recorder.commands if c[:2] == ["git", "push"]]


def test_main_push_sends_only_the_tag(monkeypatch):
    git, _ = _fake_git()
    recorder = _run_main(monkeypatch, ["patch", "--push", "--yes"], git)
    bump_version.main()
    assert ["git", "tag", "-a", "v0.1.1", "-m", "Release v0.1.1"] in recorder.commands
    pushes = [c for c in recorder.commands if c[:2] == ["git", "push"]]
    assert pushes == [["git", "push", "origin", "v0.1.1"]]


def test_main_without_push_skips_checks(monkeypatch):
    git, calls = _fake_git(branch="feature", status=" M x\n")
    recorder = _run_main(monkeypatch, ["patch", "--yes"], git)
    bump_version.main()
    assert calls == []
    assert not [c for c in recorder.commands if c[:2] == ["git", "push"]]


@pytest.mark.parametrize(
    "options",
    [
        ["--dry-run"],
        ["--yes", "--dry-run"],
        ["--dry-run", "--yes", "--push"],
        ["--yes", "--pus"],
        ["--yes", "--push=no"],
        ["--yes", "minor"],
        ["--yes", ""],
    ],
)
def test_main_unknown_option_runs_nothing(monkeypatch, capsys, options):
    git, _ = _fake_git()
    recorder = _run_main(monkeypatch, ["patch", *options], git)
    with pytest.raises(SystemExit) as exc:
        bump_version.main()
    assert exc.value.code == 1
    assert "unknown option" in capsys.readouterr().err
    assert recorder.commands == []
