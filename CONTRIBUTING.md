# Contributing to aspy21

Thank you for your interest in contributing to aspy21! This guide will help you get started.

## Table of Contents

- [Code of Conduct](#code-of-conduct)
- [Getting Started](#getting-started)
- [Development Setup](#development-setup)
- [Making Changes](#making-changes)
- [Testing](#testing)
- [Code Quality](#code-quality)
- [Documentation](#documentation)
- [Submitting Changes](#submitting-changes)
- [Release Process](#release-process)

## Code of Conduct

This project adheres to a [Code of Conduct](CODE_OF_CONDUCT.md). By participating, you are expected to uphold this code.

## Getting Started

### Ways to Contribute

- **Report bugs**: Open an issue using the bug report template
- **Suggest features**: Open an issue using the feature request template
- **Improve documentation**: Help us make our docs clearer
- **Fix issues**: Check our [issue tracker](https://github.com/bazdalaz/aspy21/issues)
- **Write tests**: Improve our test coverage
- **Code improvements**: Refactoring, performance optimizations

### First Time Contributors

Look for issues labeled `good first issue` or `help wanted` in our [issue tracker](https://github.com/bazdalaz/aspy21/issues).

## Development Setup

### Prerequisites

- Python 3.11 or higher
- [uv](https://github.com/astral-sh/uv) package manager (recommended)
- [just](https://just.systems/) task runner (optional but recommended)
- Git

### Setup Steps

1. **Fork and clone the repository**

   ```bash
   git clone https://github.com/YOUR_USERNAME/aspy21.git
   cd aspy21
   ```

2. **Install uv (if not already installed)**

   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

3. **Create a virtual environment and install dependencies**

   ```bash
   # Using uv (recommended): creates .venv with the versions in uv.lock
   uv sync --all-extras

   # Or using standard pip (25.1 or newer, for --group)
   python -m venv .venv
   source .venv/bin/activate  # On Windows: .venv\Scripts\activate
   pip install -e ".[examples]" --group dev
   ```

4. **Install pre-commit hooks**

   ```bash
   pre-commit install
   ```

   This will automatically run code quality checks before each commit.

## Making Changes

### Branch Naming

Create a branch with a descriptive name:

- `feature/add-caching-support` - for new features
- `fix/connection-timeout` - for bug fixes
- `docs/update-readme` - for documentation
- `refactor/reader-classes` - for refactoring
- `test/add-utils-tests` - for test improvements

```bash
git checkout -b feature/your-feature-name
```

### Code Style

This project uses modern Python tooling:

- **Formatter**: [Ruff](https://docs.astral.sh/ruff/) (replaces Black)
- **Linter**: Ruff (replaces flake8, isort, etc.)
- **Type Checker**: [Pyright](https://github.com/microsoft/pyright)

#### Style Guidelines

- Use type hints for all function signatures
- Write descriptive docstrings (Google style)
- Keep functions focused and under 50 lines when possible
- Use descriptive variable names
- Follow PEP 8 conventions
- Maximum line length: 100 characters

#### Example

```python
def read_tags(
    tags: list[str],
    start: str | None = None,
    end: str | None = None,
) -> pd.DataFrame:
    """Read process data for multiple tags.

    Args:
        tags: List of tag names to retrieve
        start: Start timestamp in ISO format
        end: End timestamp in ISO format

    Returns:
        DataFrame with timestamp index and tag columns

    Raises:
        ValueError: If tags list is empty
    """
    if not tags:
        raise ValueError("At least one tag is required")
    ...
```

## Testing

### Running Tests

```bash
# Run all tests
pytest

# Run with coverage
pytest --cov=aspy21 --cov-report=html

# Run specific test file
pytest tests/test_client.py

# Run specific test
pytest tests/test_client.py::test_read_basic

# Run in verbose mode
pytest -vv
```

### Writing Tests

- Write tests for all new features
- Keep the code coverage at 97% or more: `just test` and CI fail below it
- Use descriptive test names: `test_<method>_<scenario>_<expected_result>`
- Use fixtures for common setup
- Mock external dependencies (HTTP calls, etc.)

#### Example Test

```python
def test_read_without_tags_raises_error() -> None:
    """read() raises ValueError for an empty list of tags."""
    with (
        AspenClient("https://aspen.example.com/api", datasource="IP21") as client,
        pytest.raises(ValueError, match="At least one tag is required"),
    ):
        client.read([])
```

## Code Quality

### Pre-commit Checks

Pre-commit hooks run automatically on `git commit`. To run manually:

```bash
pre-commit run --all-files
```

### Manual Checks

```bash
# Format code
ruff format .

# Lint and auto-fix
ruff check --fix .

# Type checking (src and tests, as in the pre-commit hook and in CI)
pyright

# Run all checks and tests
just ci  # If using just; `just --list` shows the other commands
```

GitHub Actions runs the linter, the format check, pyright and the tests on Python 3.11 to 3.15
with the versions in `uv.lock`, and on 3.11 with the oldest versions `pyproject.toml` allows.
Two more jobs run the tests on Windows and with pyarrow installed.
Coverage is reported to Codecov.

### Quality Standards

All contributions must:

- Pass all tests
- Pass Ruff formatting and linting
- Pass Pyright type checking
- Maintain or improve code coverage
- Include docstrings for public APIs
- Update relevant documentation

## Documentation

The [website](https://bazdalaz.github.io/aspy21/) is built with [Zensical](https://zensical.org/)
from the Markdown files in `website/`, the docstrings (API reference) and `CHANGELOG.md`. The
settings are in `mkdocs.yml`. It needs Python 3.12 or newer, so it is built in an environment of
its own, `.venv-docs`.

```bash
just docs        # build into site/, stop on broken links, check the result
just docs-serve  # preview on http://localhost:8000/aspy21/, updated as you edit
```

Without `just`:

```bash
UV_PROJECT_ENVIRONMENT=.venv-docs uv run --only-group docs zensical build --clean --strict
UV_PROJECT_ENVIRONMENT=.venv-docs uv run --only-group docs python scripts/check_site.py
```

- Pages belong in `website/`; list a new one under `nav` in `mkdocs.yml`
- The README is also the page on PyPI: keep it short and use absolute links
- The tests check the code examples of the README, the website and the docstrings
- In docstrings, leave a blank line before a list, and put `>>>` code in an `Examples:` section

Pull requests build the website, and a push to `main` publishes it.

## Submitting Changes

### Commit Messages

Write clear, descriptive commit messages:

```
type: Brief summary (50 chars or less)

More detailed explanation if needed (wrap at 72 chars).
Explain what changed and why, not how.

- Bullet points are okay
- Use present tense ("Add feature" not "Added feature")
- Reference issues: "Fixes #123"
```

**Types:**
- `feat`: New feature
- `fix`: Bug fix
- `docs`: Documentation changes
- `test`: Test additions/updates
- `refactor`: Code refactoring
- `perf`: Performance improvements
- `chore`: Maintenance tasks
- `style`: Code style changes (formatting)

### Pull Request Process

1. **Update your branch**

   ```bash
   git fetch upstream
   git rebase upstream/main
   ```

2. **Push your changes**

   ```bash
   git push origin your-branch-name
   ```

3. **Open a Pull Request**

   - Use the PR template
   - Link related issues
   - Describe your changes clearly
   - Add screenshots/examples if relevant

4. **Code Review**

   - Address reviewer feedback
   - Keep discussions constructive
   - Update your PR as needed

5. **Merge**

   - Squash commits if requested
   - Ensure CI passes
   - Wait for maintainer approval

### Review Checklist

Before requesting review, ensure:

- [ ] All tests pass locally
- [ ] Code follows style guidelines
- [ ] Documentation is updated
- [ ] CHANGELOG.md is updated
- [ ] Commit messages are clear
- [ ] PR description is complete

## Versioning

aspy21 follows [Semantic Versioning](https://semver.org/) for a 0.x project:

- **0.MINOR** (0.1.0 -> 0.2.0): breaking changes and new features
- **PATCH** (0.1.0 -> 0.1.1): fixes only; safe to take with `aspy21~=0.1.0`
- **1.0.0**: once the public API is frozen; after that, breaking changes need a major version

## Release Process

The version comes from the git tag (setuptools-scm); there is no version to edit in files.

1. Move the `[Unreleased]` entries in `CHANGELOG.md` under the new version and update the
   compare links at the bottom
2. Merge to `main` with CI passing (the release workflow runs the tests again)
3. Create and push a tag:
   ```bash
   git tag -a v0.2.0 -m "Release v0.2.0"
   git push origin v0.2.0
   ```
4. GitHub Actions runs the full test matrix, then builds the distribution packages and publishes
   them to PyPI from the `pypi` environment. Pushing the tag publishes the release (after the
   tests pass); a version cannot be uploaded to PyPI twice

The build tools (setuptools, setuptools-scm, wheel and what they depend on) are pinned with
hashes in `requirements-build.txt`, used by the release workflow and by `just build`. Source
builds by users keep the open ranges in `pyproject.toml`. Dependabot is expected to propose
updates to the file; to update it by hand, run `just lock-build` and commit the result.

The workflows pin the version of uv, and Dependabot does not update it. To raise it, change all
places in one commit:

- `version` in every `setup-uv` step of `tests.yml`, `docs.yml` and `release.yml`
- `checksum` in the `build` jobs of `tests.yml` and `release.yml`: the SHA-256 of
  `uv-x86_64-unknown-linux-gnu.tar.gz`, shown on the
  [release page of uv](https://github.com/astral-sh/uv/releases)

## Getting Help

- Check our [documentation](https://bazdalaz.github.io/aspy21/)
- Report bugs and ask questions in [Issues](https://github.com/bazdalaz/aspy21/issues)
- Contact maintainers (see [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md))

## Recognition

Contributors are recognized in:
- GitHub contributors page
- CHANGELOG.md (for significant contributions)
- Release notes

Thank you for contributing to aspy21!
