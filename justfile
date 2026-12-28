# justfile for aspy21 project automation
# Install just: https://just.systems/

# List all available commands
default:
    @just --list

# Install the versions in uv.lock (fails if uv.lock is out of date with pyproject.toml)
install:
    uv sync --locked --all-extras

# Install pre-commit hooks
setup-hooks:
    uv run pre-commit install

# Run all tests; fails when less than 97 percent of the code is covered, as in CI
test:
    uv run pytest --cov-fail-under=97

# Run tests with verbose output
test-verbose:
    uv run pytest -vv

# Run specific test file
test-file file:
    uv run pytest {{file}} -v

# Run linter (ruff check)
lint:
    uv run ruff check .

# Run linter and auto-fix issues
lint-fix:
    uv run ruff check --fix .

# Format code with ruff
format:
    uv run ruff format .

# Check formatting without making changes
format-check:
    uv run ruff format --check .

# Run type checking with pyright
typecheck:
    uv run pyright

# Run all quality checks (lint, format, typecheck)
check: lint format-check typecheck

# Run all checks and tests
ci: check test

# The docs group needs Python 3.12 and .venv may have 3.11, so the docs have their own environment
# Build the documentation website into site/ and check it
docs:
    UV_PROJECT_ENVIRONMENT=.venv-docs uv run --locked --only-group docs zensical build --clean --strict
    UV_PROJECT_ENVIRONMENT=.venv-docs uv run --locked --only-group docs python scripts/check_site.py

# Preview the documentation website on http://localhost:8000/aspy21/
docs-serve:
    UV_PROJECT_ENVIRONMENT=.venv-docs uv run --locked --only-group docs zensical serve

# Clean build artifacts and cache
clean:
    rm -rf build/ dist/ site/ .cache/ *.egg-info/ .pytest_cache/ .ruff_cache/ .mypy_cache/ htmlcov/ .coverage coverage.xml
    find . -type d -name __pycache__ -exec rm -rf {} +

# Build distribution packages with the build tools pinned in requirements-build.txt
build: clean
    uv build --build-constraints requirements-build.txt --require-hashes

# Update the pinned build tools and their hashes to the newest releases
lock-build:
    uv pip compile --generate-hashes --universal --python-version 3.11 --upgrade requirements-build.in -o requirements-build.txt

# Build and check distribution
build-check: build
    uv run twine check dist/*

# Run pre-commit on all files
pre-commit:
    uv run pre-commit run --all-files

# Update pre-commit hooks
update-hooks:
    uv run pre-commit autoupdate

# Install development dependencies with uv
dev-install: install setup-hooks
    @echo "Development environment ready!"

# Show current version (from git tags)
version:
    @uv run python -c "from setuptools_scm import get_version; print(get_version())"

# Show next version for different bump types
version-next:
    #!/usr/bin/env -S uv run python
    import sys

    sys.path.insert(0, "scripts")
    from bump_version import last_tag, next_version

    current = last_tag()
    print(f"Last tag: {current}\n")
    print("Next versions:")
    for part in ("major", "minor", "patch", "beta", "rc", "release"):
        try:
            print(f"  {part + ':':9}{next_version(current, part)}")
        except ValueError:
            pass

# Bump version (create git tag)
# Usage: just bump <major|minor|patch|beta|rc|release> [--yes] [--push]
bump PART *ARGS:
    uv run python scripts/bump_version.py {{PART}} {{ARGS}}

# Create a git tag manually
# Usage: just tag v0.1.0b9
tag TAG:
    #!/usr/bin/env bash
    set -euo pipefail
    echo "Creating tag: {{TAG}}"
    git tag -a {{TAG}} -m "Release {{TAG}}"
    echo "✓ Tag created"
    echo "Push with: git push && git push origin {{TAG}}"
