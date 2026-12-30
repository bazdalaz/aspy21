"""Shared by the scripts that check a live IP.21 server: settings, results and exit code."""

from __future__ import annotations

import base64
import html
import json
import logging
import os
import re
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx
import pandas as pd
from dotenv import load_dotenv

import aspy21.client as client_module
from aspy21 import AspenClient, AspenError, configure_logging, query_builder
from aspy21.readers import base_reader
from aspy21.retry import send
from aspy21.utils import check_timezone, tag_key

ROOT = Path(__file__).resolve().parent.parent
MAX_DETAIL = 1500
# SQL words that error texts may show
SAFE_WORDS = frozenset(
    [
        "SQL",
        "API",
        "SQLPLUS",
        "HTTP",
        "SELECT",
        "FROM",
        "WHERE",
        "AND",
        "OR",
        "IN",
        "NOT",
        "AS",
        "UNION",
        "ALL",
        "BETWEEN",
        "CAST",
        "INTEGER",
        "NAME",
        "TS",
        "VALUE",
        "STATUS",
        "AVG",
        "PERIOD",
        "REQUEST",
        "HISTORY",
        "AGGREGATES",
        "ALL_RECORDS",
        "DEFINITION",
        "NULL",
        "ID",
        "IP_INPUT_VALUE",
        "IP_INPUT_QUALITY",
        "IP_DESCRIPTION",
        "IP_ANALOGDEF",
        "IP_DISCRETEDEF",
        "IP_TEXTDEF",
    ]
)
# Words with a capital letter that start a sentence in error texts
SENTENCE_WORDS = frozenset(
    [
        "A",
        "An",
        "At",
        "Bad",
        "Browse",
        "Cannot",
        "Column",
        "Could",
        "Data",
        "Database",
        "Error",
        "Expected",
        "Expression",
        "Failed",
        "Field",
        "Function",
        "Group",
        "Illegal",
        "Incorrect",
        "Internal",
        "Invalid",
        "Line",
        "Missing",
        "No",
        "Not",
        "Number",
        "Object",
        "Operation",
        "Query",
        "Record",
        "Server",
        "Syntax",
        "Table",
        "Tag",
        "The",
        "This",
        "Timeout",
        "Too",
        "Type",
        "Unable",
        "Unexpected",
        "Unknown",
        "Unsupported",
        "Value",
    ]
)

# Set for the scripts that check_release.py runs: their settings are complete
SETTINGS_COMPLETE = "ASPEN_SETTINGS_COMPLETE"


# --- Refused login ----------------------------------------------------------------------

REFUSED = 3  # exit code of a script that ended at a refused login


class LoginRefused(BaseException):
    """The server answered 401 or 403. Ends the run: more tries can lock the account.

    No Exception, so that a check that expects or reports errors does not go on after it.
    """


def stop_at_refused_login(response: httpx.Response) -> None:
    """httpx response hook of every client that is used against the server."""
    if response.status_code in (401, 403):
        raise LoginRefused(
            f"the server refused the login or the access (HTTP {response.status_code}). Stopped "
            "at once, as more tries can lock the account: check ASPEN_USERNAME, ASPEN_PASSWORD "
            "and the rights of the user"
        )


# --- Results ----------------------------------------------------------------------------


# What Masker puts around the T1, T2, ... it wrote itself, until the text is finished
_MARKED = "\ue000T\\d+\ue001"


def shorten(text: str, limit: int = 120) -> str:
    return text if len(text) <= limit else text[:limit] + "..."


class Masker:
    """Replaces tag names by T1, T2, ... and hides the server, datasource and user."""

    def __init__(self, secrets: Iterable[str | None] = ()) -> None:
        self.secrets = {secret for secret in secrets if secret}
        self.numbers: dict[str, int] = {}
        # Spellings that ignoring case does not match with the tag key: "Maße" is "MASSE"
        self.spellings: dict[str, str] = {}
        for secret in self.secrets:
            self._add_spellings(secret)
        self._pattern: re.Pattern[str] | None = None

    def add(self, names: Iterable[str]) -> None:
        for name in names:
            self.numbers.setdefault(tag_key(name), len(self.numbers) + 1)
            self._add_spellings(name)
        self._pattern = None

    def _add_spellings(self, name: str) -> None:
        if not name.isascii():
            self.spellings |= {name: tag_key(name), name.lower(): tag_key(name)}

    def tag(self, name: str) -> str:
        self.add([name])
        return f"T{self.numbers[tag_key(name)]}"

    def text(self, text: str, limit: int = 120) -> str:
        """Return text with every known name replaced, and other quoted text left out."""
        return shorten(self._unmark(self._marked(text)), limit)

    def _marked(self, text: str) -> str:
        """The work of text(). T1, T2, ... are marked, to tell them from a tag named T1."""
        replace = {tag_key(secret): "***" for secret in self.secrets}
        for key, number in self.numbers.items():
            replace.setdefault(key, f"\ue000T{number}\ue001")
        for spelling, key in self.spellings.items():
            replace.setdefault(spelling, replace[key])
        for key in list(replace):
            replace.setdefault(key.replace("'", "''"), replace[key])  # as quoted in SQL
        if replace:
            if self._pattern is None:
                self._pattern = re.compile(
                    "|".join(self._regex(key) for key in sorted(replace, key=len, reverse=True)),
                    re.IGNORECASE,
                )
            text = self._pattern.sub(lambda m: replace.get(tag_key(m[0]), "***"), text)
        # A name the server cut short matches nothing above, but it is quoted in the query
        text = re.sub(
            r"(?<!\w)(['\"])((?:\\.|\1\1|(?!\1).)*)(\1|$)",  # an escaped quote does not end it
            lambda m: m[0] if re.fullmatch(rf"\s*({_MARKED}|\*\*\*)\s*", m[2]) else "'...'",
            text,
            flags=re.DOTALL,
        )
        return " ".join(text.split())

    @staticmethod
    def _unmark(text: str) -> str:
        return text.replace("\ue000", "").replace("\ue001", "")

    def error(self, text: str) -> str:
        """Return an error text of the server with unknown names left out as well.

        Hides text in parentheses ("Failed to connect to server ( HOST )") and every word
        that can be a name: all but words in lower case, known words and short numbers.
        """

        def hide(match: re.Match[str]) -> str:
            word = match[0].rstrip(".!?")
            known = word.upper() in SAFE_WORDS or word in SENTENCE_WORDS
            plain = word.isalpha() and word.islower()
            other = re.fullmatch(rf"\d{{1,3}}|{_MARKED}|\W*", word)
            return match[0] if known or plain or other else "..."

        text = re.sub(r"\([^()]*(\)|$)", "(...)", self._marked(text))
        return shorten(self._unmark(re.sub(r"[^\s,;:='\"()*]+", hide, text)))

    @staticmethod
    def _regex(key: str) -> str:
        # Short names ("A", "12") only as whole words, or they would match everywhere
        return re.escape(key) if len(key) > 3 else rf"(?<!\w){re.escape(key)}(?!\w)"


def connection_secrets(settings: Settings) -> set[str]:
    """Return every text about the connection that must not be printed, the host included."""
    url = urlsplit(settings.base_url)
    secrets = {settings.base_url, settings.datasource, url.netloc, *settings.passwords()}
    secrets |= set(settings.names())
    if url.hostname:
        secrets |= {url.hostname, url.hostname.split(".")[0]}
    return {secret for secret in secrets if secret}


def spellings(secret: str) -> str:
    """A pattern for a text in every spelling: each character plain, percent-encoded or
    escaped as in Python, JSON, SQL and HTML."""
    pattern = ""
    for char in secret:
        encoded = "".join(f"%{byte:02X}" for byte in char.encode("utf-8", "surrogatepass"))
        forms = {char, encoded, html.escape(char), json.dumps(char)[1:-1], repr(char)[1:-1]}
        forms |= {ascii(char)[1:-1], f"&#{ord(char)};", f"&#x{ord(char):x};"}
        if ord(char) < 0x10000:
            forms.add(f"\\u{ord(char):04x}")  # JSON allows it for every character
        if char == "/":
            forms.add("\\/")
        if char in "'\"":
            forms |= {char * 2, f"\\{char}"}
        if char == " ":
            forms.add("+")
        longest_first = sorted(forms, key=len, reverse=True)
        pattern += f"(?:{'|'.join(map(re.escape, longest_first))})"
    return pattern


def short_path(path: str | Path) -> str:
    """A path without the folders of this machine: from the project or site-packages on."""
    path = Path(path)
    if path.is_relative_to(ROOT):
        return path.relative_to(ROOT).as_posix()
    parts = path.parts
    start = parts.index("site-packages") if "site-packages" in parts else -2
    return "/".join(("...", *parts[start:]))


def folder_pattern(folder: str) -> str:
    """A pattern for a folder with / or \\ between its parts, also mixed or escaped."""
    parts = re.split(r"[\\/]+", folder)
    names = [spellings(part) for part in parts]
    if re.fullmatch(r"[A-Za-z]:", parts[0]):
        names[0] = rf"(?:{names[0]}|[\\/]{parts[0][0]})"  # C:, or /c in Git Bash
    return r"(?:[\\/]|%5C|%2F)+".join(names) + r"(?!\w)"


def machine_paths() -> dict[str, str]:
    """Folders that can hold a user name, with what is printed instead."""
    folders = {str(ROOT): "<project>"}
    with suppress(RuntimeError):
        home = Path.home()
        if len(home.parts) > 1:
            folders[str(home)] = "~"
    return folders


def describe_error(error: BaseException, masker: Masker | None = None) -> str:
    """The type of an error, and of its text only what names no server, user or tag.

    httpx quotes the whole URL, and the library can quote the start of a reply that is not
    from IP.21, such as a login page.
    """
    name = type(error).__name__
    if isinstance(error, httpx.HTTPStatusError):
        return f"{name}: HTTP {error.response.status_code}"
    if isinstance(error, (httpx.HTTPError, httpx.InvalidURL, OSError)):
        return name
    if isinstance(error, AspenError):
        # An error with a cause is about the form of the reply, and may quote it
        text = "unexpected response" if error.__cause__ else (masker or Masker()).error(str(error))
        return f"{name}: {text}"
    return f"{name}: {masker.error(str(error)) if masker else error}"


def outline(text: str) -> str:
    """The structure of a reply without its content: field names and types of values."""

    def render(value: Any) -> str:
        if isinstance(value, dict):
            return "{" + ", ".join(f"{key}: {render(item)}" for key, item in value.items()) + "}"
        if isinstance(value, list):
            more = f", ... {len(value)} items" if len(value) > 1 else ""
            return f"[{render(value[0])}{more}]" if value else "[]"
        return "null" if value is None else type(value).__name__

    if not text:
        return "empty"
    try:
        return shorten(render(json.loads(text)), 300)
    except ValueError:
        return f"not JSON, {len(text)} characters"


def plain(text: str) -> str:
    """ASCII only: other characters can end a run when the output goes to a file on Windows."""
    return text.encode("ascii", "backslashreplace").decode()


class Report:
    """Prints check results without secrets and counts them; finish() gives the exit code.

    Shown are the host of the server, and names and values of the tags in ASPEN_TEST_TAGS.
    """

    def __init__(self, settings: Settings | None = None, secrets: Sequence[str] = ()) -> None:
        passwords = {*secrets, *(settings.passwords() if settings else [])}
        names = {*settings.names(), settings.datasource} if settings else set()
        # Longest first, so a password inside the user:password pair is not replaced alone
        patterns = [(s, spellings(s)) for s in passwords if s]
        patterns += [(s, rf"(?<!\w){spellings(s)}(?!\w)") for s in names if s]
        patterns.sort(key=lambda item: len(item[0]), reverse=True)
        joined = "|".join(pattern for _, pattern in patterns)
        self._secrets = re.compile(joined, re.IGNORECASE) if joined else None
        self._paths = [
            (re.compile(folder_pattern(folder), re.IGNORECASE), shown)
            for folder, shown in machine_paths().items()
        ]
        self._test_tags = {tag_key(tag) for tag in settings.tags} if settings else set()
        self._found_tags: dict[str, int] = {}
        self._found_pattern: re.Pattern[str] | None = None
        self.refused = False
        self.counts: Counter[str] = Counter()
        self.failed: list[str] = []

    def redact(self, text: str) -> str:
        if self._secrets:
            text = self._secrets.sub("***", text)
        text = re.sub(r"(?i)\bhttps?:(?:\\?/){2}(?!,)[^\s'\"<>]+", "<url>", text)
        # The library quotes the start of such a reply, which can be any page
        text = re.sub(r"(?s)(non-JSON response:).*", r"\1 ...", text)
        for folder, shown in self._paths:
            text = folder.sub(lambda _, shown=shown: shown, text)
        if self._found_pattern:
            text = self._found_pattern.sub(
                lambda m: f"found tag {self._found_tags.get(tag_key(m[0]), '?')}", text
            )
        return text

    def hide_tags(self, names: Iterable[str]) -> None:
        """Print tags found by a search as "found tag 1", unless they are in ASPEN_TEST_TAGS."""
        for name in names:
            if tag_key(name) not in self._test_tags:
                self._found_tags.setdefault(tag_key(name), len(self._found_tags) + 1)
        longest_first = sorted(self._found_tags, key=len, reverse=True)
        joined = "|".join(map(re.escape, longest_first))
        # Not a part of a longer name
        pattern = rf"(?<!\w)(?<!\w\.)(?:{joined})(?!\.?\w)"
        self._found_pattern = re.compile(pattern, re.IGNORECASE) if joined else None

    def start_logging(self, level: str | None = None, *, default: str = "WARNING") -> None:
        """Print the messages of the library, without secrets as well.

        Without a level, ASPEN_LOG_LEVEL decides, or the default if it is empty. DEBUG
        messages are left out: they hold whole replies.
        """
        if level is None and not os.getenv("ASPEN_LOG_LEVEL", "").strip():
            level = default
        configure_logging(level)
        logger = logging.getLogger("aspy21")
        for handler in logger.handlers:
            # A level of its own: a check can lower the level of the logger to collect messages
            handler.setLevel(max(logger.level, logging.INFO))
            if not isinstance(handler.formatter, RedactingFormatter):
                handler.setFormatter(RedactingFormatter(handler.formatter, self.redact))

    def emit(self, line: str = "") -> None:
        print(plain(self.redact(line)), flush=True)

    def _line(self, status: str, name: str, detail: object = "") -> None:
        self.counts[status] += 1
        text = self.redact(str(detail))  # before it is cut, or half a secret could stay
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
            self.check(name, False, describe_error(e))

    @contextmanager
    def run(self) -> Iterator[None]:
        """Run a whole script; an exception ends it as a failed check, without a traceback."""
        try:
            yield
        except LoginRefused as e:
            self.refused = True
            self.check("login", False, e)
        except Exception as e:
            frames = traceback.extract_tb(e.__traceback__)
            here = [f for f in frames if Path(f.filename).parent == Path(__file__).parent]
            place = f" at {Path(here[-1].filename).name}:{here[-1].lineno}" if here else ""
            self.check("the script ran to its end", False, f"{describe_error(e)}{place}")

    @property
    def ok(self) -> bool:
        """True if something was checked and nothing failed."""
        return self.counts["PASS"] > 0 and not self.failed

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else REFUSED if self.refused else 1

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
        return self.exit_code


class RedactingFormatter(logging.Formatter):
    """Formats a log message with another formatter and removes secrets from it."""

    def __init__(self, inner: logging.Formatter | None, redact: Callable[[str], str]) -> None:
        super().__init__()
        self.inner = inner or logging.Formatter()
        self.redact = redact

    def format(self, record: logging.LogRecord) -> str:
        text = self.redact(self.inner.format(record))
        # "e.g." introduces a row of the reply, which can name any tag
        text = re.sub(r"(?s), e\.g\. .*", "", text)
        # After these words comes the text of an error of the server
        text = re.sub(
            r"(?s)(Tag (?:descriptions|definitions) unavailable[^:]*:(?! (?:\w*Error|HTTP \d+)$)"
            r"(?: \w*Error(?=:))?"
            r"|(?:SQL|Browse) API error:).*",
            r"\1 ...",
            text,
        )
        # A value of a tag, which can be any text
        text = re.sub(r"(?s)(values are numbers, but ).* is not a ", r"\1one is not a ", text)
        return plain(text)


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
    # User and password of the environment and of ASPEN_BASE_URL, also if not used
    logins: tuple[tuple[str, str], ...] = ()

    @property
    def host(self) -> str:
        return urlsplit(self.base_url).hostname or "?"

    @property
    def auth(self) -> tuple[str, str] | None:
        return (self.username, self.password) if self.username and self.password else None

    def passwords(self) -> list[str]:
        """Every password, alone and in the forms that are sent with a user."""
        pairs = [f"{user}:{password}" for user, password in self.logins if password]
        encoded = [base64.b64encode(pair.encode()).decode() for pair in pairs]
        return [*(password for _, password in self.logins if password), *pairs, *encoded]

    def names(self) -> list[str]:
        """The users, whole and in parts: DOMAIN\\user, user@domain."""
        users = [user for user, _ in self.logins if user]
        parts = [part for user in users for part in re.split(r"[\\/@]", user) if part]
        return [*users, *parts]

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
        if "http_client" in kwargs:  # brings its own
            del settings["timeout"], settings["verify_ssl"]
        client = AspenClient(**(settings | kwargs))
        client._client.event_hooks["response"].append(stop_at_refused_login)
        return client


def load_env(env_file: Path | None = None) -> None:
    """Add the settings of a file to the environment.

    Without env_file, those of .env in the project, unless the environment has them. A
    script started by check_release.py has all settings of that run, so it reads no file.
    The settings of an env_file replace all ASPEN_* variables; the others count as empty.
    """
    if env_file is not None:
        os.environ.update({name: "" for name in os.environ if name.startswith("ASPEN_")})
        load_dotenv(env_file, override=True)
    elif not os.getenv(SETTINGS_COMPLETE):
        load_dotenv(ROOT / ".env")


def child_environment() -> dict[str, str]:
    """The environment for a script that must use exactly the settings of this process."""
    # Empty and not left out, so that a setting that is missing here is not looked up elsewhere
    unset = {name: "" for name in SETTING_NAMES if name not in os.environ}
    return {**os.environ, **unset, SETTINGS_COMPLETE: "1"}


def verify_ssl_setting(value: str | None) -> bool:
    """Whether certificates are checked: only false, 0, no and off turn the check off.

    Raises:
        ValueError: For any other text, which may be a mistyped "true" as well as "false"
    """
    text = (value or "").strip().lower()
    if text in ("false", "0", "no", "off"):
        return False
    if text in ("", "true", "1", "yes", "on"):
        return True
    raise ValueError("ASPEN_VERIFY_SSL must be true, 1, yes or on, or false, 0, no or off")


def load_settings(env_file: Path | None = None) -> Settings | str:
    """Read the settings as load_env() does; a string is an error message."""
    if env_file is not None and not env_file.is_file():
        return f"no settings file {env_file.name}"
    load_env(env_file)
    raw_url = os.getenv("ASPEN_BASE_URL", "")
    login = (os.getenv("ASPEN_USERNAME", ""), os.getenv("ASPEN_PASSWORD", ""))
    url_login = ("", "")
    try:
        parts = urlsplit(raw_url)
        rest = parts.path + parts.query + parts.fragment
        usable = parts.scheme in ("http", "https") and parts.hostname and "@" not in rest
        _ = parts.port  # raises ValueError for a password with / in it
    except ValueError:
        usable = False
    if raw_url and not usable:
        return (
            "ASPEN_BASE_URL is not a usable URL: it needs http:// or https:// and a host, and "
            "special characters in a password must be percent-encoded"
        )
    if parts.username is not None:
        # Percent-encoded in the URL; the library decodes them the same way
        url_login = (unquote(parts.username), unquote(parts.password or ""))
        netloc = parts.netloc.rsplit("@", 1)[1]
        raw_url = urlunsplit(parts._replace(netloc=netloc))
    tags = [t.strip() for t in os.getenv("ASPEN_TEST_TAGS", "").split(",") if t.strip()]
    datasource = os.getenv("ASPEN_DATASOURCE", "")
    if not raw_url or not datasource or not tags:
        return (
            "set ASPEN_BASE_URL, ASPEN_DATASOURCE and ASPEN_TEST_TAGS "
            f"(and ASPEN_USERNAME, ASPEN_PASSWORD) in {env_file.name if env_file else '.env'}"
        )
    # Never a user of one login with the password of the other
    username, password = next((pair for pair in (login, url_login) if all(pair)), ("", ""))
    server_timezone = os.getenv("ASPEN_SERVER_TIMEZONE") or None
    try:
        check_timezone(server_timezone)
    except ValueError:
        return "ASPEN_SERVER_TIMEZONE must be an IANA name such as Europe/Berlin, or unset"
    try:
        verify_ssl = verify_ssl_setting(os.getenv("ASPEN_VERIFY_SSL"))
    except ValueError as e:
        return str(e)
    try:
        timeout = float(os.getenv("ASPEN_TIMEOUT") or "60")
    except ValueError:
        return "ASPEN_TIMEOUT must be a number of seconds"
    return Settings(
        base_url=raw_url,
        username=username,
        password=password,
        datasource=datasource,
        tags=tags,
        server_timezone=server_timezone,
        verify_ssl=verify_ssl,
        timeout=timeout,
        logins=(login, url_login),
    )


# --- Clock changes ----------------------------------------------------------------------


def day_start(date: pd.Timestamp, tz: str) -> pd.Timestamp:
    """The first instant of a day. Clocks can change at midnight, which is then missing or
    occurs twice, as in Santiago or on the Azores."""
    return date.tz_localize(tz, ambiguous=True, nonexistent="shift_forward")


def last_dst_change(
    tz: str, fall_back: bool = False, now: pd.Timestamp | None = None
) -> pd.Timestamp | None:
    """The start of the most recent past day that has not 24 hours, None if there is none.

    With fall_back, only a day on which clocks went back, which has more.
    """
    now = pd.Timestamp.now(tz=tz) if now is None else now.tz_convert(tz)
    date = now.tz_localize(None).normalize()
    end = day_start(date, tz)
    for _ in range(400):
        date -= pd.Timedelta(days=1)
        start = day_start(date, tz)
        length = end - start
        if length > pd.Timedelta(hours=24) or (length < pd.Timedelta(hours=24) and not fall_back):
            return start
        end = start
    return None


# --- Requests ---------------------------------------------------------------------------


def post_sql(client: AspenClient, xml: str) -> httpx.Response:
    """Send a request to the SQL endpoint as the client does (auth, retries)."""
    return send(
        client._client,
        "POST",
        f"{client.base_url}/SQL",
        retries=client.retries,
        auth=client._call_auth()[0],
        content=xml,
        headers={"Content-Type": "text/xml"},
    )


def raw_sql(client: AspenClient, sql: str, mode: str = "Record") -> httpx.Response:
    """Send a query of its own, for at most 5 rows, and return the reply unread."""
    datasource = query_builder.xml_attr(client.datasource or "")
    return post_sql(
        client,
        f'<SQL g="aspy21_check" t="SQLplus" ds={datasource} '
        f'dso="CHARINT=N;CHARFLOAT=N;CHARTIME=N;CONVERTERRORS=N" '
        f'm="5" to="30" response="{mode}" s="1">{query_builder.cdata(sql)}</SQL>',
    )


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
