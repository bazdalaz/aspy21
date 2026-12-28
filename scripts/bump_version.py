#!/usr/bin/env python3
"""Version bumping script for aspy21.

Computes the next version from the last v* git tag and creates the tag. With --push it
pushes the new tag only (a pushed v* tag publishes the release to PyPI), and only when HEAD
is main, the tree is clean and HEAD equals origin/main after a fetch.
"""

import re
import subprocess
import sys
from collections.abc import Callable

PARTS = ("major", "minor", "patch", "beta", "rc", "release")
OPTIONS = ("--push", "--yes")
USAGE = "Usage: bump_version.py <major|minor|patch|beta|rc|release> [--push] [--yes]"


def next_version(last_tag: str, part: str) -> str:
    """Return the tag that follows `last_tag` (e.g. "v0.1.0") for the given bump part."""
    if part not in PARTS:
        raise ValueError(f"Invalid part '{part}'. Use: {', '.join(PARTS)}")

    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:(a|b|rc)(\d+))?", last_tag)
    if not match:
        raise ValueError(f"Cannot parse version: {last_tag}")

    major, minor, patch = (int(n) for n in match.groups()[:3])
    pre_type = match.group(4)  # 'a', 'b', 'rc' or None
    pre_num = int(match.group(5)) if pre_type else 0

    if part == "major":
        return f"v{major + 1}.0.0"
    if part == "minor":
        return f"v{major}.{minor + 1}.0"
    if part == "patch":
        return f"v{major}.{minor}.{patch + 1}"
    if part == "beta":
        if pre_type == "b":
            return f"v{major}.{minor}.{patch}b{pre_num + 1}"
        if pre_type == "a":
            return f"v{major}.{minor}.{patch}b1"
        if pre_type == "rc":
            raise ValueError(f"Cannot go from {last_tag} back to a beta")
        return f"v{major}.{minor}.{patch + 1}b1"
    if part == "rc":
        if pre_type == "rc":
            return f"v{major}.{minor}.{patch}rc{pre_num + 1}"
        if pre_type in ("a", "b"):
            return f"v{major}.{minor}.{patch}rc1"
        return f"v{major}.{minor}.{patch + 1}rc1"
    # release: drop the prerelease suffix
    return f"v{major}.{minor}.{patch}"


def last_tag() -> str:
    """Return the most recent v* tag reachable from HEAD."""
    result = subprocess.run(
        ["git", "describe", "--tags", "--abbrev=0", "--match", "v*"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        print("Error: no v* tag found in the history of HEAD", file=sys.stderr)
        sys.exit(1)
    return result.stdout.strip()


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False)


def check_push_allowed(
    git: Callable[..., subprocess.CompletedProcess[str]] = _git,
) -> str | None:
    """Return why the release may not be pushed, or None if it may.

    A pushed tag publishes HEAD, so HEAD must be the published main: on branch main,
    with a clean tree, and equal to origin/main after a fetch.
    """
    branch = git("symbolic-ref", "--quiet", "--short", "HEAD")
    if branch.returncode != 0:
        return "HEAD is detached; check out main"
    if branch.stdout.strip() != "main":
        return f"HEAD is on {branch.stdout.strip()!r}, not main"

    status = git("status", "--porcelain")
    if status.returncode != 0:
        return f"git status failed: {status.stderr.strip()}"
    if status.stdout.strip():
        return "the working tree has uncommitted changes"

    fetch = git("fetch", "origin", "main")
    if fetch.returncode != 0:
        return f"git fetch origin main failed: {fetch.stderr.strip()}"

    head = git("rev-parse", "HEAD")
    remote = git("rev-parse", "origin/main")
    if head.returncode != 0 or remote.returncode != 0:
        return "cannot resolve HEAD or origin/main"
    if head.stdout.strip() != remote.stdout.strip():
        return "HEAD is not origin/main; pull or push main first"
    return None


def main():
    if len(sys.argv) < 2:
        print(USAGE)
        sys.exit(1)

    part = sys.argv[1]
    unknown = [arg for arg in sys.argv[2:] if arg not in OPTIONS]
    if unknown:
        print(f"Error: unknown option: {' '.join(unknown)}\n{USAGE}", file=sys.stderr)
        sys.exit(1)
    push = "--push" in sys.argv[2:]
    auto_yes = "--yes" in sys.argv[2:]

    current = last_tag()
    try:
        new_version = next_version(current, part)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"Last tag:    {current}")
    print(f"New version: {new_version}")

    # Check if tag already exists
    result = subprocess.run(
        ["git", "tag", "-l", new_version], capture_output=True, text=True, check=False
    )
    if result.stdout.strip():
        print(f"\nError: Tag {new_version} already exists!", file=sys.stderr)
        sys.exit(1)

    # Checked before the tag is created, so a refused push leaves no tag behind
    if push:
        reason = check_push_allowed()
        if reason is not None:
            print(f"\nError: refusing --push: {reason}", file=sys.stderr)
            sys.exit(1)

    print()
    if not auto_yes:
        response = input("Create tag? [y/N]: ")
        if response.lower() != "y":
            print("Aborted.")
            sys.exit(0)

    # Create tag
    subprocess.run(["git", "tag", "-a", new_version, "-m", f"Release {new_version}"], check=True)
    print(f"✓ Created tag {new_version}")

    # Push if --push flag provided
    if push:
        print("\nPushing the tag...")
        subprocess.run(["git", "push", "origin", new_version], check=True)
        print(f"✓ Pushed {new_version}")
    else:
        print(f"\nPush with: git push origin {new_version}")


if __name__ == "__main__":
    main()
