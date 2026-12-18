#!/usr/bin/env python3
"""Version bumping script for aspy21.

Computes the next version from the last v* git tag and creates the tag. With --push it
pushes the branch and the new tag only (a pushed v* tag publishes the release to PyPI).
"""

import re
import subprocess
import sys

PARTS = ("major", "minor", "patch", "beta", "rc", "release")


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


def main():
    if len(sys.argv) < 2:
        print("Usage: bump_version.py <major|minor|patch|beta|rc|release> [--push] [--yes]")
        sys.exit(1)

    part = sys.argv[1]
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
        print("\nPushing to remote...")
        subprocess.run(["git", "push"], check=True)
        subprocess.run(["git", "push", "origin", new_version], check=True)
        print("✓ Pushed to remote")
    else:
        print(f"\nPush with: git push && git push origin {new_version}")


if __name__ == "__main__":
    main()
