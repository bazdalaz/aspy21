"""Shared by the scripts that check a live IP.21 server: settings, results and exit code."""

from __future__ import annotations

import base64
import os
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from dotenv import load_dotenv

import aspy21.client as client_module
from aspy21 import AspenClient
from aspy21.readers import base_reader

ROOT = Path(__file__).resolve().parent.parent
MAX_DETAIL = 1500
# Set for the scripts that check_release.py runs: their settings are complete
SETTINGS_COMPLETE = "ASPEN_SETTINGS_COMPLETE"


# --- Results ----------------------------------------------------------------------------


class Report:
    """Prints check results with secrets removed and counts them."""

    def __init__(self, secrets: Sequence[str] = ()) -> None:
        # Longest first, so a password inside the user:password pair is not replaced alone
        self.secrets = sorted({s for s in secrets if s}, key=len, reverse=True)
        self.counts: Counter[str] = Counter()
        self.failed: list[str] = []

    def redact(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "***")
        return text

    def emit(self, line: str = "") -> None:
        print(self.redact(line), flush=True)

    def _line(self, status: str, name: str, detail: object = "") -> None:
        self.counts[status] += 1
        text = str(detail)
        if len(text) > MAX_DETAIL:
            text = text[:MAX_DETAIL] + f"... ({len(text)} chars)"
        self.emit(f"  [{status}] {name}" + (f": {text}" if text != "" else ""))

    def check(self, name: str, ok: bool, detail: object = "") -> bool:
        self._line("PASS" if ok else "FAIL", name, detail)
        if not ok:
            self.failed.append(name)
        return ok

    def info(self, name: str, detail: object = "") -> None:
        self._line("INFO", name, detail)

    def skip(self, name: str, reason: str) -> None:
        self._line("SKIP", name, reason)

    @contextmanager
    def guard(self, name: str) -> Iterator[None]:
        """Run a block of checks; an exception is reported as a failed check `name`."""
        try:
            yield
        except Exception as e:
            self.check(name, False, f"{type(e).__name__}: {e}")

    @property
    def ok(self) -> bool:
        """True if something was checked and nothing failed."""
        return self.counts["PASS"] > 0 and not self.failed

    def finish(self) -> int:
        """Print the result of the run and return the exit code."""
        passed, failed = self.counts["PASS"], len(self.failed)
        skipped = f", {self.counts['SKIP']} skipped" if self.counts["SKIP"] else ""
        if self.ok:
            self.emit(f"\nAll {passed} checks passed{skipped}")
        elif failed:
            self.emit(f"\n{failed} of {passed + failed} checks failed{skipped}")
        else:
            self.emit(f"\nFAILED: nothing was checked{skipped}")
        return 0 if self.ok else 1


# --- Settings ---------------------------------------------------------------------------

SETTING_NAMES = (
    "ASPEN_BASE_URL",
    "ASPEN_USERNAME",
    "ASPEN_PASSWORD",
    "ASPEN_DATASOURCE",
    "ASPEN_TEST_TAGS",
    "ASPEN_SERVER_TIMEZONE",
    "ASPEN_VERIFY_SSL",
    "ASPEN_TIMEOUT",
)


@dataclass
class Settings:
    base_url: str  # without credentials
    username: str
    password: str
    datasource: str
    tags: list[str]
    server_timezone: str | None
    verify_ssl: bool
    timeout: float

    @property
    def host(self) -> str:
        return urlsplit(self.base_url).hostname or "?"

    @property
    def auth(self) -> tuple[str, str] | None:
        return (self.username, self.password) if self.username and self.password else None

    def secrets(self) -> list[str]:
        if not self.password:
            return []
        pair = f"{self.username}:{self.password}"
        encoded = base64.b64encode(pair.encode()).decode()
        return [self.password, quote(self.password, safe=""), pair, encoded]

    def client(self, **kwargs: Any) -> AspenClient:
        """A new client with these settings; keyword arguments override them."""
        settings: dict[str, Any] = {
            "base_url": self.base_url,
            "auth": self.auth,
            "datasource": self.datasource,
            "timeout": self.timeout,
            "verify_ssl": self.verify_ssl,
            "server_timezone": self.server_timezone,
        }
        return AspenClient(**(settings | kwargs))


def load_env(env_file: Path = ROOT / ".env") -> None:
    """Add the settings of env_file to the environment, which takes precedence.

    A script started by check_release.py has all settings of that run already, so it reads
    no file.
    """
    if not os.getenv(SETTINGS_COMPLETE):
        load_dotenv(env_file)


def child_environment() -> dict[str, str]:
    """The environment for a script that must use exactly the settings of this process."""
    # Empty and not left out, so that a setting that is missing here is not looked up elsewhere
    unset = {name: "" for name in SETTING_NAMES if name not in os.environ}
    return {**os.environ, **unset, SETTINGS_COMPLETE: "1"}


def load_settings(env_file: Path = ROOT / ".env") -> Settings | str:
    """Read the settings from the environment and env_file; a string is an error message."""
    load_env(env_file)
    raw_url = os.getenv("ASPEN_BASE_URL", "")
    username = os.getenv("ASPEN_USERNAME", "")
    password = os.getenv("ASPEN_PASSWORD", "")
    parts = urlsplit(raw_url)
    if parts.username is not None:
        # Credentials in the URL: use them unless given separately, and keep them out of output
        # Percent-encoded in the URL; the library decodes them the same way
        username = username or unquote(parts.username)
        password = password or unquote(parts.password or "")
        netloc = parts.netloc.rsplit("@", 1)[1]
        raw_url = urlunsplit(parts._replace(netloc=netloc))
    tags = [t.strip() for t in os.getenv("ASPEN_TEST_TAGS", "").split(",") if t.strip()]
    datasource = os.getenv("ASPEN_DATASOURCE", "")
    if not raw_url or not datasource or not tags:
        return (
            "set ASPEN_BASE_URL, ASPEN_DATASOURCE and ASPEN_TEST_TAGS "
            f"(and ASPEN_USERNAME, ASPEN_PASSWORD) in {env_file}"
        )
    return Settings(
        base_url=raw_url,
        username=username,
        password=password,
        datasource=datasource,
        tags=tags,
        server_timezone=os.getenv("ASPEN_SERVER_TIMEZONE") or None,
        verify_ssl=(os.getenv("ASPEN_VERIFY_SSL") or "True").lower() == "true",
        timeout=float(os.getenv("ASPEN_TIMEOUT") or "60"),
    )


# --- Requests ---------------------------------------------------------------------------


@contextmanager
def server_timer() -> Iterator[list[float]]:
    """Add the time of each request, body included, to the yielded list."""
    seconds: list[float] = []

    def timed(original: Callable[..., Any]) -> Callable[..., Any]:
        def timed_send(*args: Any, **kwargs: Any) -> Any:
            started = time.perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                seconds.append(time.perf_counter() - started)

        return timed_send

    # Readers send the data requests, the client the ones for definitions
    modules = (base_reader, client_module)
    originals = [module.send for module in modules]
    for module, original in zip(modules, originals, strict=True):
        module.send = timed(original)  # type: ignore[assignment]
    try:
        yield seconds
    finally:
        for module, original in zip(modules, originals, strict=True):
            module.send = original  # type: ignore[assignment]
