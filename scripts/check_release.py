"""Release check: read-only live check of the whole library against an IP.21 server.

Runs the client through every public feature: construction and settings, every reader
type, time zones, row limits and re-reads, search, the cache, errors and retries, value
types by tag definition, long tag names, and a timed large read. Prints one line per check,
grouped by section, then a summary; exits with 1 if any check failed.

Features that some versions of the library lack are detected from the installed code and
their checks are skipped with a reason, so the same script runs on any branch.

Only queries and Browse requests are sent. The password, the username:password pair and its
Basic-auth encoding are replaced with *** in every printed line, and only the server host is
shown, so the output can be shared. "types", "longnames" and the _ and % checks of "search"
use tags found by a search and print no value, and no name except as T1, T2, ...; the other
checks print names and values.

Reads connection settings from .env in the project root (see .env.example): ASPEN_BASE_URL,
ASPEN_USERNAME, ASPEN_PASSWORD, ASPEN_DATASOURCE, ASPEN_TEST_TAGS, and optionally
ASPEN_SERVER_TIMEZONE, ASPEN_VERIFY_SSL, ASPEN_TIMEOUT. The first test tag is used for
single-tag reads, the first one that returns AVG values for aggregates (found by a short
probe), all of them for multi-tag reads.

Usage:
    python scripts/check_release.py [--quick] [--section NAME ...] [--run-existing]
        [--hours 1] [--days 1] [--limit 10] [--many-tags 20]
"""

from __future__ import annotations

import argparse
import base64
import inspect
import itertools
import logging
import os
import platform
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import httpx
import pandas as pd
from dotenv import load_dotenv

import aspy21
import aspy21.client as client_module
from aspy21 import (
    AspenBrowseError,
    AspenCache,
    AspenClient,
    AspenError,
    AspenSqlError,
    CacheConfig,
    IncludeFields,
    OutputFormat,
    ReaderType,
    configure_logging,
    errors,
    query_builder,
)
from aspy21.readers import base_reader
from aspy21.utils import server_now, tag_key

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from measure_server_limits import Masker, connection_secrets, sendable  # noqa: E402

NO_SUCH_TAG = "ASPY21_NO_SUCH_TAG_7Q"
NO_SUCH_DATASOURCE = "aspy21_no_such_datasource"
PLACEHOLDER_URL = "http://placeholder.invalid/ProcessData/AtProcessDataREST.dll"
AGGREGATES = (ReaderType.AVG, ReaderType.MIN, ReaderType.MAX, ReaderType.RNG)
SECTIONS = (
    "client",
    "reads",
    "timezones",
    "rowlimits",
    "search",
    "cache",
    "errors",
    "types",
    "longnames",
    "perf",
)
SLOW_SECTIONS = ("perf",)
MAX_DETAIL = 1500


# --- Output -----------------------------------------------------------------------------


class Report:
    """Prints check results with secrets removed and keeps the counts for the summary."""

    def __init__(self, secrets: list[str]) -> None:
        # Longest first, so a password inside the user:password pair is not replaced alone
        self.secrets = sorted({s for s in secrets if s}, key=len, reverse=True)
        self.counts: Counter[str] = Counter()
        self.failed: list[str] = []
        self.timings: list[tuple[str, float]] = []
        self.section_name = ""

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
            self.failed.append(f"{self.section_name}: {name}")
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

    @contextmanager
    def section(self, number: int, name: str, title: str) -> Iterator[None]:
        self.section_name = name
        self.emit(f"\n=== {number}. {title} [{name}]")
        started = time.perf_counter()
        with self.guard(f"section {name} stopped"):
            yield
        seconds = time.perf_counter() - started
        self.timings.append((name, seconds))
        self.emit(f"  --- {name}: {seconds:.1f}s")

    def summary(self) -> int:
        self.emit("\n=== Summary")
        self.emit("  " + ", ".join(f"{name} {seconds:.1f}s" for name, seconds in self.timings))
        self.emit(
            "  " + ", ".join(f"{self.counts[s]} {s}" for s in ("PASS", "FAIL", "INFO", "SKIP"))
        )
        for name in self.failed:
            self.emit(f"  FAILED: {name}")
        self.emit("  Result: " + ("FAIL" if self.failed else "PASS"))
        return 1 if self.failed else 0


# --- Settings, features and helpers ------------------------------------------------------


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

    def secrets(self) -> list[str]:
        if not self.password:
            return []
        pair = f"{self.username}:{self.password}"
        encoded = base64.b64encode(pair.encode()).decode()
        return [self.password, quote(self.password, safe=""), pair, encoded]


def load_settings(env_file: Path) -> Settings | str:
    """Read the settings from the environment and env_file; a string is an error message."""
    load_dotenv(env_file)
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
        verify_ssl=os.getenv("ASPEN_VERIFY_SSL", "True").lower() == "true",
        timeout=float(os.getenv("ASPEN_TIMEOUT", "60")),
    )


def has_param(func: Callable[..., Any], name: str) -> bool:
    try:
        return name in inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False


def detect_features() -> dict[str, bool]:
    """Which optional features the installed aspy21 has, from its code."""
    return {
        "search max_tags and exact-first": has_param(AspenClient.search, "max_tags"),
        "search pattern rule (substring)": hasattr(query_builder, "pattern_matcher"),
        "aggregate row limit, response=Record": has_param(
            query_builder.SqlAggregatesQueryBuilder.build, "max_rows"
        ),
        "re-reads in rounds": hasattr(base_reader, "_round_row_limit"),
        "wall-clock aggregate periods": hasattr(query_builder, "wall_clock_period"),
        "empty-body handling": hasattr(errors, "sql_response_json"),
        "value types by definition": hasattr(query_builder, "SqlDefinitionQueryBuilder"),
        "names over 24 characters": hasattr(query_builder, "name_column"),
        "literal _ and % escaped in LIKE": hasattr(query_builder, "like_condition"),
    }


SEARCH_MAX_TAGS = "search max_tags and exact-first"
SEARCH_PATTERNS = "search pattern rule (substring)"
AGG_LIMIT = "aggregate row limit, response=Record"
ROUNDS = "re-reads in rounds"
WALL_CLOCK = "wall-clock aggregate periods"
EMPTY_BODY = "empty-body handling"
TYPES = "value types by definition"
LONG_NAMES = "names over 24 characters"
LIKE_ESCAPE = "literal _ and % escaped in LIKE"


class RequestLog:
    """httpx request hook: counts a client's requests and records each SQL envelope's m."""

    def __init__(self) -> None:
        self.requests: list[dict[str, str]] = []

    def __call__(self, request: httpx.Request) -> None:
        entry = {"method": request.method, "endpoint": request.url.path.rsplit("/", 1)[-1]}
        if request.method == "POST":
            try:
                root = ET.fromstring(request.content.decode("utf-8", "replace"))
                entry["envelope"] = root.tag
                entry["kind"] = root.get("g", "none")
                entry["m"] = root.get("m", "none")
                entry["response"] = root.get("response", "none")
                period = re.search(r"period\s*=\s*(\d+)", "".join(root.itertext()))
                if period:
                    entry["period_s"] = str(int(period.group(1)) // 10)
            except ET.ParseError:
                entry["envelope"] = "?"
        self.requests.append(entry)

    @classmethod
    def attach(cls, client: AspenClient) -> RequestLog:
        log = cls()
        client._client.event_hooks["request"].append(log)
        return log

    @contextmanager
    def capture(self) -> Iterator[list[dict[str, str]]]:
        """Yield the list of requests sent inside the block."""
        captured: list[dict[str, str]] = []
        before = len(self.requests)
        try:
            yield captured
        finally:
            captured.extend(self.requests[before:])


class LogCapture(logging.Handler):
    """Collect aspy21 log messages at `level` and above, without printing them."""

    def __init__(self, level: int = logging.WARNING) -> None:
        super().__init__(level)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())

    def __enter__(self) -> Self:
        self.logger = logging.getLogger("aspy21")
        self.saved = (self.logger.handlers[:], self.logger.level, self.logger.propagate)
        self.logger.handlers = [self]
        self.logger.setLevel(min(self.logger.level or self.level, self.level))
        self.logger.propagate = False
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.logger.handlers, level, self.logger.propagate = self.saved
        self.logger.setLevel(level)


@dataclass
class Context:
    s: Settings
    r: Report
    args: argparse.Namespace
    features: dict[str, bool]
    client: AspenClient
    log: RequestLog
    start: str  # naive server-local times
    end: str
    construction_warnings: list[str] = field(default_factory=list)
    agg_tag: str | None = None  # first test tag that returns AVG values

    @property
    def tag(self) -> str:
        return self.s.tags[0]

    def make_client(self, **kwargs: Any) -> AspenClient:
        """A new client with the .env settings; keyword arguments override them."""
        settings: dict[str, Any] = {
            "auth": (self.s.username, self.s.password) if self.s.username else None,
            "datasource": self.s.datasource,
            "timeout": self.s.timeout,
            "verify_ssl": self.s.verify_ssl,
            "server_timezone": self.s.server_timezone,
        }
        settings.update(kwargs)
        base_url = settings.pop("base_url", self.s.base_url)
        return AspenClient(base_url, **settings)

    def read(self, tags: list[str], client: AspenClient | None = None, **kwargs: Any) -> Any:
        """Read over the default range as a DataFrame unless kwargs say otherwise."""
        params: dict[str, Any] = {
            "start": self.start,
            "end": self.end,
            "read_type": ReaderType.RAW,
            "output": OutputFormat.DATAFRAME,
        }
        params.update(kwargs)
        return (client or self.client).read(tags, **params)


def pick_agg_tag(ctx: Context) -> str | None:
    """The first test tag whose short AVG read returns values, or None."""
    for candidate in ctx.s.tags:
        try:
            df = ctx.read([candidate], read_type=ReaderType.AVG, interval=600)
        except Exception as e:  # a bad tag or a network error must not end the run
            ctx.r.info(f"aggregate probe of {candidate} failed", f"{type(e).__name__}: {e}")
            continue
        if candidate in df.columns and df[candidate].notna().any():
            return candidate
    return None


def counts(df: pd.DataFrame, tags: list[str]) -> dict[str, int]:
    return {tag: int(df[tag].count()) if tag in df.columns else 0 for tag in tags}


def row_counts(df: pd.DataFrame, tags: list[str]) -> dict[str, int]:
    """Rows per tag of a read with include=STATUS, rows with a missing value included.

    A row limit counts rows, and a row can hold a missing value, such as a run of ? or >.
    """
    result = {}
    for tag in tags:
        columns = [name for name in (tag, f"{tag}_status") if name in df.columns]
        result[tag] = int(df[columns].notna().any(axis=1).sum()) if columns else 0
    return result


def wall_clock(index: pd.Index) -> list[pd.Timestamp]:
    """Server local wall-clock times, whether the index is naive or timezone-aware."""
    times = pd.DatetimeIndex(index)
    return list(times.tz_localize(None) if times.tz is not None else times)


def numeric_values(values: pd.Series) -> pd.Series:
    """The numeric values of a column; the server may return padded text like "    52.8"."""
    if not pd.api.types.is_numeric_dtype(values):
        values = values.astype("string").str.strip()
    return pd.to_numeric(values, errors="coerce").dropna().astype(float)


def series(df: pd.DataFrame, tag: str) -> list[tuple[pd.Timestamp, Any]]:
    if tag not in df.columns:
        return []
    column = df[tag].dropna()
    return list(zip(wall_clock(column.index), column.tolist(), strict=True))


def ci_in(name: str, names: list[str]) -> bool:
    return name.lower() in (n.lower() for n in names)


def names_of(results: list[Any]) -> list[str]:
    return [r["name"] if isinstance(r, dict) else str(r) for r in results]


def lookups(requests: list[dict[str, str]]) -> list[dict[str, str]]:
    """The requests for tag definitions, which a read sends for tags it does not know yet."""
    return [r for r in requests if r.get("kind") == "aspy21_definitions"]


def data_requests(requests: list[dict[str, str]]) -> list[dict[str, str]]:
    """The requests without the ones for tag definitions."""
    return [r for r in requests if r.get("kind") != "aspy21_definitions"]


def request_count(requests: list[dict[str, str]]) -> str:
    """How many requests were sent, the ones for tag definitions apart."""
    extra = len(lookups(requests))
    return f"{len(data_requests(requests))} request(s)" + (
        f" and {extra} for definitions" if extra else ""
    )


def m_values(requests: list[dict[str, str]]) -> list[str]:
    return [r.get("m", "-") for r in requests if r["endpoint"] == "SQL"]


def wildcard_regex(pattern: str, case_sensitive: bool) -> re.Pattern[str]:
    body = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.compile(body, re.DOTALL if case_sensitive else re.DOTALL | re.IGNORECASE)


def last_dst_change(tz: str) -> pd.Timestamp | None:
    """Local midnight starting the most recent past day with a UTC offset change."""
    now = pd.Timestamp.now(tz=tz)
    day = now.normalize()
    for _ in range(400):
        next_day = (day.tz_localize(None) + pd.Timedelta(days=1)).tz_localize(tz)
        if day.utcoffset() != next_day.utcoffset() and next_day < now:
            return day
        day = (day.tz_localize(None) - pd.Timedelta(days=1)).tz_localize(
            tz, ambiguous=False, nonexistent="shift_forward"
        )
    return None


def last_fall_back(tz: str) -> tuple[pd.Timestamp, pd.Timedelta] | None:
    """Wall-clock start and length of the most recent past repeated (fall-back) hour."""
    now = pd.Timestamp.now(tz="UTC").floor("h")
    for hours in range(24 * 400):
        later = now - pd.Timedelta(hours=hours)
        earlier = later - pd.Timedelta(hours=1)
        before, after = earlier.tz_convert(tz).utcoffset(), later.tz_convert(tz).utcoffset()
        if before is not None and after is not None and after < before:
            # The change happened in (earlier, later]: find the minute
            for minute in range(61):
                t = earlier + pd.Timedelta(minutes=minute)
                if t.tz_convert(tz).utcoffset() == after:
                    return t.tz_convert(tz).tz_localize(None), before - after
    return None


def post_xml(ctx: Context, xml: str) -> httpx.Response:
    """POST a SQL envelope with the main client's auth (read-only queries only)."""
    response = ctx.client._client.post(
        f"{ctx.client.base_url}/SQL", content=xml, headers={"Content-Type": "text/xml"}
    )
    response.raise_for_status()
    return response


def shape(response: httpx.Response) -> str:
    content_type = response.headers.get("content-type", "?")
    size = len(response.content)
    return f"HTTP {response.status_code}, {content_type}, {size} bytes: {response.text[:200]!r}"


# --- 1. Client ---------------------------------------------------------------------------


def section_client(ctx: Context) -> None:
    r, s = ctx.r, ctx.s
    r.info("aspy21", f"{aspy21.__version__} from {aspy21.__file__}")
    in_checkout = Path(aspy21.__file__).resolve().is_relative_to(ROOT)
    r.check("aspy21 is imported from this checkout", in_checkout, aspy21.__file__)
    for warning in ctx.construction_warnings:
        r.info("warning at construction", warning)

    with r.guard("construction"):
        r.check(
            "construction keeps base_url without a trailing slash",
            ctx.client.base_url == s.base_url.rstrip("/"),
        )
        r.check("datasource set", ctx.client.datasource == s.datasource)

    with r.guard("context manager"):
        with ctx.make_client() as scratch:
            pass
        r.check("context manager closes its own HTTP client", scratch._client.is_closed)
        http = httpx.Client()
        with ctx.make_client(http_client=http, auth=None, timeout=30.0, verify_ssl=True):
            pass
        r.check("context manager leaves a provided HTTP client open", not http.is_closed)
        http.close()

    with r.guard("auth tuple"):
        result = ctx.client.read([ctx.tag])
        r.check("snapshot read with the auth tuple returns the tag", len(result) == 1, result)

    with r.guard("credentials in base_url"):
        if not s.username:
            r.skip("credentials in base_url", "ASPEN_USERNAME is not set")
        else:
            parts = urlsplit(s.base_url)
            userinfo = f"{quote(s.username, safe='')}:{quote(s.password, safe='')}"
            url = urlunsplit(parts._replace(netloc=f"{userinfo}@{parts.netloc}"))
            with ctx.make_client(base_url=url, auth=None) as c:
                r.check("credentials removed from base_url", "@" not in c.base_url)
                r.check("credentials used as auth", c.auth == (s.username, s.password))
                result = c.read([ctx.tag])
                r.check("snapshot read with credentials from base_url", len(result) == 1)

    with r.guard("setters"), ctx.make_client() as c:
        try:
            c.base_url = PLACEHOLDER_URL.replace("//", "//user:secret@")
            r.check("base_url setter rejects credentials", False, "no error")
        except ValueError:
            r.check("base_url setter rejects credentials", True)
        c.base_url = s.base_url + "/"
        r.check("base_url setter strips the trailing slash", c.base_url == s.base_url.rstrip("/"))
        readers = c._readers
        c.datasource = NO_SUCH_DATASOURCE
        r.check(
            "datasource setter reaches every reader",
            all(reader.datasource == NO_SUCH_DATASOURCE for reader in readers),
        )
        c.datasource = s.datasource
        try:
            c.server_timezone = "Not/A_Zone"
            r.check("server_timezone setter rejects an unknown zone", False, "no error")
        except ValueError:
            r.check("server_timezone setter rejects an unknown zone", True)
        c.server_timezone = "UTC"
        r.check(
            "server_timezone setter reaches every reader",
            all(reader.server_timezone == "UTC" for reader in readers),
        )
        c.retries = 5
        r.check("retries setter reaches every reader", all(rd.retries == 5 for rd in readers))
        try:
            c.retries = -1
            r.check("retries setter rejects -1", False, "no error")
        except ValueError:
            r.check("retries setter rejects -1", True)

    with r.guard("warnings"):
        with LogCapture() as captured:
            AspenClient(PLACEHOLDER_URL, auth=("user", "pw"), datasource="x").close()
        clear_text = [m for m in captured.messages if "clear text" in m]
        r.info("clear-text warning (placeholder http:// URL)", clear_text or "none logged")
        r.check("clear-text warning logged for http:// with auth", bool(clear_text))
        with LogCapture() as captured:
            AspenClient(PLACEHOLDER_URL, datasource="x", verify_ssl=False).close()
        ssl_off = [m for m in captured.messages if "verify_ssl" in m]
        r.info("verify_ssl warning (verify_ssl=False)", ssl_off or "none logged")
        r.check("verify_ssl=False warning logged", bool(ssl_off))


# --- 2. Reads ----------------------------------------------------------------------------


def check_aggregates(ctx: Context, agg: str, hours: float) -> None:
    r = ctx.r
    with r.guard("aggregates"):
        values: dict[ReaderType, float] = {}
        end = pd.Timestamp(ctx.end)
        for read_type in AGGREGATES:
            with r.guard(f"{read_type} without interval"):
                df = ctx.read([agg], read_type=read_type)
                ok = len(df) == 1 and agg in df.columns
                r.check(f"{read_type} without interval: one value", ok, f"{len(df)} rows")
                if ok:
                    numeric = numeric_values(df[agg])
                    r.check(
                        f"{read_type} without interval: numeric", len(numeric) == 1, df[agg].iloc[0]
                    )
                    if len(numeric) == 1:
                        values[read_type] = float(numeric.iloc[0])
                    stamp = wall_clock(df.index)[0]
                    r.check(f"{read_type} stamped at end", stamp == end, stamp)
            with r.guard(f"{read_type} interval=600"):
                df = ctx.read([agg], read_type=read_type, interval=600)
                expected = int(hours * 6)
                r.check(
                    f"{read_type} interval=600: {expected} values",
                    len(df) == expected,
                    f"{len(df)} rows",
                )
                if len(df):
                    last = wall_clock(df.index)[-1]
                    r.check(
                        f"{read_type} interval=600: last value stamped at end", last == end, last
                    )
        if len(values) == 4:
            lo, avg, hi = values[ReaderType.MIN], values[ReaderType.AVG], values[ReaderType.MAX]
            rng = values[ReaderType.RNG]
            r.info("aggregates", {str(k): v for k, v in values.items()})
            r.check("MIN <= AVG <= MAX", lo <= avg <= hi)
            r.check(
                "RNG == MAX - MIN",
                abs(rng - (hi - lo)) <= 1e-6 * max(1.0, abs(hi)),
                f"{rng} vs {hi - lo}",
            )


def section_reads(ctx: Context) -> None:
    r, c, tag, agg = ctx.r, ctx.client, ctx.tag, ctx.agg_tag
    r.info("tags", f"read tag {tag}, aggregate tag {agg or 'none'}, range {ctx.start} to {ctx.end}")
    hours = (pd.Timestamp(ctx.end) - pd.Timestamp(ctx.start)).total_seconds() / 3600

    with r.guard("SNAPSHOT"):
        records = c.read([tag])
        r.check("SNAPSHOT (no start/end) returns one record", len(records) == 1, records)
        keys = set(records[0]) if records else set()
        r.check("record has timestamp, tag, value", {"timestamp", "tag", "value"} <= keys, keys)
        explicit = c.read([tag], read_type=ReaderType.SNAPSHOT)
        r.check("read_type=SNAPSHOT returns one record", len(explicit) == 1)

    with r.guard("RAW"):
        df = ctx.read([tag])
        r.check("RAW returns values", counts(df, [tag])[tag] > 0, f"{len(df)} rows")
        r.check("RAW index sorted", df.index.is_monotonic_increasing)
        limited = ctx.read([tag], limit=5)
        n = len(limited)
        r.check("RAW limit=5 returns at most 5 rows", n <= 5, f"{n} rows")
        if len(df) > 5:
            r.check("RAW limit=5 returns 5 rows", n == 5, f"{n} rows")
            r.check(
                "RAW limit=5 returns the first 5 values",
                series(limited, tag) == series(df.iloc[:5], tag),
            )
        as_float = ctx.read([tag], limit=5.0)
        r.check("limit=5.0 gives the same result as limit=5", as_float.equals(limited))

    with r.guard("INT"):
        df = ctx.read([tag], read_type=ReaderType.INT, interval=600)
        expected = int(hours * 6) + 1
        r.check(
            f"INT interval=600 over {hours:g} h",
            len(df) in (expected - 1, expected),
            f"{len(df)} rows",
        )
        as_float = ctx.read([tag], read_type=ReaderType.INT, interval=600.0)
        r.check("interval=600.0 gives the same result as 600", as_float.equals(df))
        stamps = wall_clock(df.index)
        steps = {b - a for a, b in itertools.pairwise(stamps)}
        r.check("INT values 600 s apart", steps <= {pd.Timedelta(seconds=600)}, steps)

    if agg is None:
        r.skip("aggregates", "no test tag returned AVG values")
    else:
        check_aggregates(ctx, agg, hours)

    with r.guard("include fields"):
        df = ctx.read([tag], include=IncludeFields.STATUS, limit=5)
        r.check("include=STATUS adds <tag>_status", f"{tag}_status" in df.columns, list(df.columns))
        df = ctx.read([tag], include=IncludeFields.DESCRIPTION, limit=5)
        r.check(
            "include=DESCRIPTION adds <tag>_description",
            f"{tag}_description" in df.columns,
            list(df.columns),
        )
        descriptions = df.attrs.get("tag_descriptions", {})
        r.check(
            "include=DESCRIPTION sets attrs['tag_descriptions']", tag in descriptions, descriptions
        )
        records = ctx.read([tag], include=IncludeFields.ALL, limit=5, output=OutputFormat.JSON)
        keys = set(records[0]) if records else set()
        r.check(
            "include=ALL JSON has status and description", {"status", "description"} <= keys, keys
        )

    with r.guard("DataFrame and JSON agree"):
        tags = ctx.s.tags
        df = ctx.read(tags)
        records = ctx.read(tags, output=OutputFormat.JSON)
        json_counts = Counter(record["tag"] for record in records)
        df_counts = counts(df, tags)
        r.check(
            "same values per tag",
            all(json_counts.get(t, 0) == df_counts[t] for t in tags),
            df_counts,
        )
        values_json = [
            (pd.Timestamp(rec["timestamp"]).tz_localize(None), rec["value"])
            for rec in records
            if rec["tag"] == tag
        ]
        r.check(f"{tag}: same timestamps and values", values_json == series(df, tag))
        r.check(
            "JSON sorted by time",
            [rec["timestamp"] for rec in records] == sorted(rec["timestamp"] for rec in records),
        )

    with r.guard("tag names"):
        alone = ctx.read([tag])
        with ctx.log.capture() as sent:
            dup = ctx.read([tag, tag.upper(), tag.lower(), tag])
        r.check(
            "duplicate and different-case names read once",
            list(dup.columns) == [tag],
            list(dup.columns),
        )
        r.check("duplicates: same rows as one name", series(dup, tag) == series(alone, tag))
        r.info("requests for the duplicated read", request_count(sent))
        other_case = tag.swapcase()
        df = ctx.read([other_case])
        r.check(
            "other letter case returns the same values",
            series(df, other_case) == series(alone, tag),
        )

    with r.guard("nonexistent tag"):
        snapshot = c.read([NO_SUCH_TAG])
        r.check("SNAPSHOT of a nonexistent tag is empty", len(snapshot) == 0, snapshot)
        df = ctx.read([NO_SUCH_TAG])
        r.check("RAW of a nonexistent tag is empty", df.empty, f"{len(df)} rows")
        df = ctx.read([tag, NO_SUCH_TAG])
        r.check("nonexistent tag next to a real one", list(df.columns) == [tag], list(df.columns))

    with r.guard("no data in range"):
        span = {"start": "1990-01-01 00:00:00", "end": "1990-01-01 01:00:00"}
        if not ctx.features[EMPTY_BODY]:
            r.info("empty-body handling", "not in this build; an empty body may raise")
        df = ctx.read([tag], **span)
        r.check("RAW of a tag without data in 1990 is empty", df.empty, f"{len(df)} rows")
        if agg is None:
            r.skip("AVG over 1990", "no test tag returned AVG values")
        else:
            records = ctx.read([agg], read_type=ReaderType.AVG, output=OutputFormat.JSON, **span)
            r.info("AVG over 1990", records[:3])

    with r.guard("validation"):
        cases: list[tuple[str, dict[str, Any]]] = [
            ("end without start", {"end": ctx.end}),
            ("SNAPSHOT with start", {"start": ctx.start, "read_type": ReaderType.SNAPSHOT}),
            ("end before start", {"start": ctx.end, "end": ctx.start}),
            ("interval 0.5", {"start": ctx.start, "end": ctx.end, "interval": 0.5}),
            ("interval 0", {"start": ctx.start, "end": ctx.end, "interval": 0}),
            ("limit 0", {"start": ctx.start, "end": ctx.end, "limit": 0}),
            ("limit 1.5", {"start": ctx.start, "end": ctx.end, "limit": 1.5}),
            ("read_type 'BOGUS'", {"start": ctx.start, "end": ctx.end, "read_type": "BOGUS"}),
            (
                "aggregate over 0 s",
                {"start": ctx.start, "end": ctx.start, "read_type": ReaderType.AVG},
            ),
        ]
        for name, kwargs in cases + [("a string as tags", {})]:
            tags_arg: Any = tag if name == "a string as tags" else [tag]
            detail = ""
            with ctx.log.capture() as sent:
                try:
                    c.read(tags_arg, **kwargs)
                    raised = "no error"
                except ValueError as e:
                    raised = ""
                    detail = str(e)
            ok = raised == "" and not sent
            r.check(
                f"{name}: ValueError before any request",
                ok,
                raised or (f"{len(sent)} requests" if sent else detail),
            )


# --- 3. Time zones -----------------------------------------------------------------------


def section_timezones(ctx: Context) -> None:
    r, tz, tag = ctx.r, ctx.s.server_timezone, ctx.tag
    r.info("server_timezone", tz or "not set (naive server-local times)")
    local = pd.Timestamp.now().tz_localize(None)
    r.info("this machine", f"{pd.Timestamp.now(tz='UTC').tz_convert(None)} UTC, local {local}")
    int_read = {"read_type": ReaderType.INT, "interval": 600, "output": OutputFormat.JSON}

    with r.guard("naive vs aware start/end"):
        naive = ctx.read([tag], **int_read)
        if tz:
            start = pd.Timestamp(ctx.start).tz_localize(tz).tz_convert("UTC").isoformat()
            end = pd.Timestamp(ctx.end).tz_localize(tz).tz_convert("UTC").isoformat()
            aware = ctx.read([tag], start=start, end=end, **int_read)
            r.check(
                "UTC start/end give the same values as naive server times",
                aware == naive,
                f"{len(aware)} vs {len(naive)}",
            )
        else:
            local_tz = datetime.now().astimezone().tzinfo
            start = pd.Timestamp(ctx.start).tz_localize(local_tz).isoformat()
            end = pd.Timestamp(ctx.end).tz_localize(local_tz).isoformat()
            aware = ctx.read([tag], start=start, end=end, **int_read)
            r.info(
                "aware start/end in this machine's zone",
                "same values as naive"
                if aware == naive
                else "different values (server in another zone?)",
            )
            r.skip("UTC start/end vs naive", "needs ASPEN_SERVER_TIMEZONE")

    with r.guard("server_timezone"):
        with ctx.make_client(server_timezone=None) as plain:
            naive_df = ctx.read([tag], client=plain, read_type=ReaderType.INT, interval=600)
        r.check(
            "without server_timezone the index is naive",
            naive_df.index.tz is None,
            naive_df.index.dtype,
        )
        if tz:
            df = ctx.read([tag], read_type=ReaderType.INT, interval=600)
            r.check(
                f"with server_timezone the index is in {tz}", str(df.index.tz) == tz, df.index.dtype
            )
            r.check(
                "same wall-clock times with and without",
                wall_clock(df.index) == wall_clock(naive_df.index),
            )
            records = ctx.read(
                [tag], read_type=ReaderType.INT, interval=600, output=OutputFormat.JSON
            )
            first = records[0]["timestamp"] if records else ""
            r.check(
                "JSON timestamps carry the offset", bool(re.search(r"[+-]\d\d:\d\d$", first)), first
            )
        else:
            r.skip("timezone-aware index", "needs ASPEN_SERVER_TIMEZONE")

    with r.guard("aggregate over the last DST change"):
        if ctx.agg_tag is None:
            r.skip("aggregate over a DST change", "no test tag returned AVG values")
            return
        if not tz:
            r.skip("aggregate over a DST change", "needs ASPEN_SERVER_TIMEZONE")
            return
        day = last_dst_change(tz)
        if day is None:
            r.skip("aggregate over a DST change", f"no DST change in the last 400 days in {tz}")
            return
        start = day.tz_localize(None)
        end = start + pd.Timedelta(days=1)
        hours = (end.tz_localize(tz) - day).total_seconds() / 3600
        with ctx.log.capture() as sent:
            df = ctx.read([ctx.agg_tag], start=str(start), end=str(end), read_type=ReaderType.AVG)
        periods = [q.get("period_s", "?") for q in sent if q["endpoint"] == "SQL"]
        stamps = [str(t) for t in wall_clock(df.index)]
        r.info(
            f"AVG without interval over {start:%Y-%m-%d} ({hours:g} h)",
            f"period sent: {periods} s; stamps {stamps}",
        )
        if ctx.features[WALL_CLOCK]:
            # IP.21 computes periods on wall-clock time: 24 h even on a 23 or 25 hour day
            r.check("period sent is the wall-clock 24 h", periods == [str(24 * 3600)], periods)
            ok = len(df) == 1 and wall_clock(df.index)[0] == end
            r.check(f"one value stamped at {end}", ok, stamps)
        else:
            r.skip(f"one value stamped at {end}", f"no {WALL_CLOCK} in this build")

    with r.guard("aggregate ending in the repeated hour"):
        if ctx.agg_tag is None:
            r.skip("aggregate ending in the repeated hour", "no test tag returned AVG values")
            return
        fall_back = last_fall_back(tz)
        if fall_back is None:
            r.skip(
                "aggregate ending in the repeated hour",
                f"no fall-back hour in the last 400 days in {tz}",
            )
            return
        repeated, length = fall_back
        end = repeated + length / 2
        start = end - pd.Timedelta(hours=2)
        r.info(
            "repeated hour", f"{repeated} to {repeated + length} wall clock occurs twice in {tz}"
        )
        with ctx.log.capture() as sent:
            records = ctx.read(
                [ctx.agg_tag],
                start=str(start),
                end=str(end),
                read_type=ReaderType.AVG,
                output=OutputFormat.JSON,
            )
        periods = [q.get("period_s", "?") for q in sent if q["endpoint"] == "SQL"]
        first = 2 * 3600
        second = int((2 * pd.Timedelta(hours=1) + length).total_seconds())
        r.info(
            f"AVG without interval, {start} to {end}",
            f"period sent: {periods} s (wall clock = {first} s, "
            f"elapsed to the second occurrence = {second} s); result {records}",
        )
        if ctx.features[WALL_CLOCK]:
            r.check("period sent is the wall-clock difference", periods == [str(first)], periods)
            r.check("one value returned", len(records) == 1, len(records))
        else:
            r.skip("wall-clock period in the repeated hour", f"no {WALL_CLOCK} in this build")
        samples = ctx.read(
            [ctx.agg_tag],
            start=str(start),
            end=str(repeated + 2 * length),
            read_type=ReaderType.INT,
            interval=600,
            output=OutputFormat.JSON,
        )
        r.info(
            "INT 600 s around the change (timestamps the server returned)",
            [(x["timestamp"], x["value"]) for x in samples],
        )


# --- 4. Row limits and re-reads ----------------------------------------------------------


def compare_with_alone(
    ctx: Context, label: str, tags: list[str], together: pd.DataFrame, **kwargs: Any
) -> None:
    for tag in tags:
        alone = ctx.read([tag], **kwargs)
        a, b = series(together, tag), series(alone, tag)
        ctx.r.check(f"{label} {tag}: same rows as read alone", a == b, f"{len(a)} vs {len(b)}")


def section_rowlimits(ctx: Context) -> None:
    r, limit = ctx.r, ctx.args.limit
    tags = ctx.s.tags

    with r.guard("reference counts"):
        with_status = {"include": IncludeFields.STATUS}
        reference = row_counts(ctx.read(tags, **with_status), tags)
        r.info("rows per tag, no limit", reference)
    dense = [t for t in tags if reference.get(t, 0) > limit]

    with r.guard("raw response for no data"):
        span = {"start": "1990-01-01 00:00:00", "end": "1990-01-01 01:00:00"}
        for read_type, interval in ((ReaderType.RAW, None), (ReaderType.INT, 600)):
            for tag in (ctx.tag, NO_SUCH_TAG):
                xml = query_builder.SqlHistoryQueryBuilder().build(
                    tags=[tag],
                    datasource=ctx.s.datasource,
                    read_type=read_type,
                    interval=interval,
                    max_rows=limit,
                    **span,
                )
                what = "nonexistent tag" if tag == NO_SUCH_TAG else "tag without data in 1990"
                r.info(f"{read_type} {what}, raw response", shape(post_xml(ctx, xml)))

    with r.guard(f"RAW limit={limit}"):
        if len(dense) < 2:
            r.skip(
                f"RAW limit={limit} over several tags",
                f"need 2 tags with more than {limit} values; use --hours or --limit",
            )
        else:
            for order in (dense, dense[::-1]):
                with ctx.log.capture() as sent:
                    df = ctx.read(order, limit=limit, **with_status)
                got = row_counts(df, order)
                r.info(f"{request_count(sent)}, m per request", m_values(data_requests(sent)))
                short = [t for t in order if got[t] != limit]
                r.check(f"every tag gets {limit} rows ({order[0]} first)", not short, got)
            compare_with_alone(ctx, "RAW", dense, df, limit=limit)

    with r.guard(f"AVG limit={limit}"):
        agg_read = {"read_type": ReaderType.AVG, "interval": 60}
        agg_counts: dict[str, int] = {}
        for t in tags:
            try:
                agg_counts[t] = counts(ctx.read([t], **agg_read), [t])[t]
            except AspenError as e:  # e.g. a text tag has no aggregates
                r.info(f"AVG of {t}", f"{type(e).__name__}: {e}")
        agg_tags = [t for t, n in agg_counts.items() if n > limit]
        if len(agg_tags) < 2:
            r.skip(
                f"AVG limit={limit} over several tags",
                f"need 2 numeric tags with more than {limit} minutes of averages",
            )
        else:
            with ctx.log.capture() as sent, LogCapture() as warnings:
                df = ctx.read(agg_tags, limit=limit, **agg_read)
            got = counts(df, agg_tags)
            r.info(f"{request_count(sent)}, m per request", m_values(sent))
            r.check("aggregates ask for no definitions", not lookups(sent), request_count(sent))
            r.check(f"every tag gets {limit} rows", set(got.values()) == {limit}, got)
            limit_warnings = [m for m in warnings.messages if "row limit" in m]
            if ctx.features[AGG_LIMIT]:
                r.check(
                    "row-limit warning per tag",
                    len(limit_warnings) >= len(agg_tags),
                    limit_warnings,
                )
            else:
                r.skip(
                    "row-limit warning per tag",
                    f"no {AGG_LIMIT} in this build (aggregates are cut without a warning)",
                )
            compare_with_alone(ctx, "AVG", agg_tags, df, limit=limit, **agg_read)
            sql = [q for q in sent if q["endpoint"] == "SQL"]
            if ctx.features[AGG_LIMIT]:
                ok = bool(sql) and all(
                    q.get("m") not in (None, "none") and q.get("response") == "Record" for q in sql
                )
                r.check("aggregate requests carry m and response=Record", ok, sql)
            else:
                r.info("aggregate request envelopes", sql)
                r.skip(
                    "aggregate requests carry m and response=Record",
                    f"no {AGG_LIMIT} in this build",
                )

    with r.guard("many tags"):
        n = ctx.args.many_tags
        if ctx.args.quick or n < 2:
            r.skip("re-reads over many tags", "--quick or --many-tags below 2")
            return
        r.info(
            ROUNDS,
            "in this build" if ctx.features[ROUNDS] else "not in this build (one re-read per tag)",
        )
        pattern = ctx.tag[:3] + "*"
        candidates = [
            t
            for t in names_of(ctx.client.search(pattern, limit=max(50, n * 5)))
            if not t.startswith("#") and " " not in t
        ]
        many = tags_with_values(ctx, candidates[: min(n * 3, 60)], n)
        r.info("tags for the re-reads", f"{len(many)} with values in the range, from {pattern!r}")
        if len(many) < 2:
            r.skip(
                "re-reads over many tags",
                f"search({pattern!r}) gave {len(many)} tag(s) with values in the range",
            )
            return
        raw = read_many(ctx, many, ReaderType.RAW, {})
        if raw is None:
            return
        # the search can return text tags: only tags with numeric values have averages
        numeric = [t for t in many if t in raw.columns and pd.api.types.is_numeric_dtype(raw[t])]
        r.info("tags with numeric values in the range", f"{len(numeric)} of {len(many)}")
        if len(numeric) < 2:
            r.skip("AVG re-reads over many tags", "fewer than 2 tags with numeric values")
            return
        read_many(ctx, numeric, ReaderType.AVG, {"interval": 60})


def tags_with_values(ctx: Context, tags: list[str], wanted: int) -> list[str]:
    """Up to `wanted` tags with a value in the last 30 minutes of the default range.

    One plain read per tag without a limit, so the choice does not depend on the
    multi-tag and row-limit logic the section tests. A failing tag is reported and dropped.
    """
    start = str(max(pd.Timestamp(ctx.start), pd.Timestamp(ctx.end) - pd.Timedelta(minutes=30)))
    found: list[str] = []
    for t in tags:
        if len(found) >= wanted:
            break
        try:
            df = ctx.read([t], start=start)
        except Exception as e:
            ctx.r.info(f"read of {t} failed, tag dropped", f"{type(e).__name__}: {e}")
            continue
        if t in df.columns and df[t].notna().any():
            found.append(t)
    return found


def read_many(
    ctx: Context, tags: list[str], read_type: ReaderType, extra: dict[str, Any]
) -> pd.DataFrame | None:
    """Read many tags with the row limit, report requests, compare a sample with single reads."""
    r, limit = ctx.r, ctx.args.limit
    label = f"{read_type} {len(tags)} tags"
    try:
        with ctx.log.capture() as sent:
            started = time.perf_counter()
            df = ctx.read(tags, read_type=read_type, limit=limit, **extra)
            seconds = time.perf_counter() - started
    except AspenError as e:
        # The server's tag mix, not the library: reported, not failed
        r.info(f"{label}: the server rejected the read", f"{type(e).__name__}: {e}")
        return None
    got = counts(df, tags)
    r.info(label, f"{request_count(sent)}, {seconds:.1f}s, {sum(got.values())} values")
    r.info("m per request", m_values(data_requests(sent)))
    r.check(
        f"{read_type}: no tag above {limit} rows", max(got.values()) <= limit, max(got.values())
    )
    sample = tags[:: max(1, len(tags) // 5)][:5]
    with r.guard(f"{label}: sample"):
        compare_with_alone(
            ctx, str(read_type), sample, df, read_type=read_type, limit=limit, **extra
        )
    return df


# --- 5. Search ---------------------------------------------------------------------------


def section_search(ctx: Context) -> None:
    r, c, tag = ctx.r, ctx.client, ctx.tag
    prefix = tag[:-1] + "*"

    with r.guard("wildcards"):
        found = names_of(c.search(prefix, limit=100))
        r.check(f"'*': {prefix!r} finds the tag", ci_in(tag, found), found[:10])
        regex = wildcard_regex(prefix, case_sensitive=False)
        r.check(
            f"'*': every result matches {prefix!r}",
            all(regex.fullmatch(n) for n in found),
            found[:10],
        )
        one = tag[:-1] + "?"
        found = names_of(c.search(one, limit=100))
        r.check(f"'?': {one!r} finds the tag", ci_in(tag, found), found[:10])
        if len(tag) > 2:
            middle = tag[0] + "?" + tag[2:]
            found = names_of(c.search(middle, limit=100))
            r.check(f"'?' inside: {middle!r} finds the tag", ci_in(tag, found), found[:10])

    with r.guard("substring"):
        part = tag[1:-1] if len(tag) > 3 else tag
        found = names_of(c.search(part, limit=1000))
        if ctx.features[SEARCH_PATTERNS]:
            r.check(f"substring {part!r} finds the tag", ci_in(tag, found), f"{len(found)} results")
            r.check(
                "every result contains the substring", all(part.lower() in n.lower() for n in found)
            )
        else:
            r.info(f"substring {part!r}", f"{len(found)} results, tag found: {ci_in(tag, found)}")
            r.skip("substring pattern rule", f"no {SEARCH_PATTERNS} in this build")

    with r.guard("exact-first"):
        found = names_of(c.search(tag, limit=100))
        if ctx.features[SEARCH_MAX_TAGS]:
            r.check(
                "exact name comes first", bool(found) and found[0].lower() == tag.lower(), found[:5]
            )
        else:
            r.info("exact name search", found[:5])
            r.skip("exact name comes first", f"no {SEARCH_MAX_TAGS} in this build")

    with r.guard("case_sensitive"):
        other = prefix.swapcase()
        found = names_of(c.search(other, limit=100))
        r.check(f"case_sensitive=False: {other!r} finds the tag", ci_in(tag, found), found[:10])
        found = names_of(c.search(other, case_sensitive=True, limit=100))
        regex = wildcard_regex(other, case_sensitive=True)
        if ctx.features[SEARCH_PATTERNS]:
            r.check(
                f"case_sensitive=True: every result matches {other!r} in case",
                all(regex.fullmatch(n) for n in found),
                found[:10],
            )
        else:
            r.info(f"case_sensitive=True with {other!r}", found[:10])
            r.skip("case_sensitive=True filters by case", f"no {SEARCH_PATTERNS} in this build")

    with r.guard("description search"):
        with_desc = c.search(prefix, include=IncludeFields.DESCRIPTION, limit=100)
        r.check(
            "include=DESCRIPTION returns dicts with name and description",
            all(isinstance(d, dict) and {"name", "description"} <= set(d) for d in with_desc),
        )
        description = next(
            (d["description"] for d in with_desc if d["name"].lower() == tag.lower()), ""
        )
        r.info(f"{tag} description", description or "(none)")
        words = sorted(re.findall(r"[A-Za-z0-9]{3,}", description or ""), key=len, reverse=True)
        if not words:
            r.skip("description search", "the tag has no description word of 3+ characters")
        else:
            word = words[0]
            found = c.search(prefix, description=word, include=IncludeFields.DESCRIPTION, limit=100)
            r.check(
                f"description {word!r} finds the tag",
                ci_in(tag, names_of(found)),
                names_of(found)[:10],
            )
            r.check(
                "every result's description contains the word",
                all(word.lower() in (d.get("description") or "").lower() for d in found),
            )
            found = c.search(prefix, description=word.swapcase(), limit=100)
            r.info(
                f"description {word.swapcase()!r} (other case) finds the tag",
                ci_in(tag, names_of(found)),
            )
            none = c.search(prefix, description="zzz_aspy21_no_such_text", limit=10)
            r.check("description matching nothing returns []", none == [], none)

    with r.guard("hybrid search"):
        hybrid = {
            "start": ctx.start,
            "end": ctx.end,
            "read_type": ReaderType.RAW,
            "limit": 5,
            "output": OutputFormat.DATAFRAME,
        }
        if ctx.features[SEARCH_MAX_TAGS]:
            # limit is rows per tag; max_tags caps the tags
            df = c.search(tag, max_tags=50, **hybrid)  # type: ignore[call-overload]
        else:
            # limit caps the tags as well: run only if the exact name matches at most 5
            matching = names_of(c.search(tag, limit=1000))
            df = None
            if len(matching) > 5:
                r.skip(
                    "hybrid search limit=5",
                    f"{tag!r} matches {len(matching)} tags and limit caps tags in this build",
                )
            else:
                df = c.search(tag, **hybrid)
        if df is not None:
            values = [
                col for col in df.columns if not str(col).endswith(("_status", "_description"))
            ]
            r.check(
                "hybrid search reads the tag", ci_in(tag, [str(v) for v in values]), values[:10]
            )
            most = max(counts(df, values).values(), default=0)
            r.check("hybrid limit=5: at most 5 rows per tag", most <= 5, most)
        if ctx.features[SEARCH_MAX_TAGS]:
            broad = tag[:2] + "*"
            df = c.search(
                broad,
                start=ctx.start,
                end=ctx.end,
                read_type=ReaderType.RAW,
                limit=3,
                max_tags=2,
                output=OutputFormat.DATAFRAME,
            )  # type: ignore[call-overload]
            r.check(
                "hybrid max_tags=2 reads at most 2 tags", len(df.columns) <= 2, list(df.columns)
            )
            df = c.search(
                tag,
                start=ctx.start,
                end=ctx.end,
                read_type=ReaderType.RAW,
                limit=3,
                max_tags=1,
                output=OutputFormat.DATAFRAME,
            )  # type: ignore[call-overload]
            r.check(
                "hybrid max_tags=1 with the exact name reads that tag",
                [str(x).lower() for x in df.columns] == [tag.lower()],
                list(df.columns),
            )
        else:
            r.skip("hybrid max_tags", f"no {SEARCH_MAX_TAGS} in this build")

    if ctx.features[LIKE_ESCAPE]:
        run_masked(ctx, "literal _ and %", check_literal_wildcards)
    else:
        r.skip("literal _ and % in a description search", f"no {LIKE_ESCAPE} in this build")

    r.skip(
        "search rows that are not text", "needs a malformed server response; covered by unit tests"
    )


def check_literal_wildcards(ctx: Context, masker: Masker) -> None:
    """Search for texts with _ and %, taken from tags that a query without ESCAPE returned."""
    r = ctx.r
    limit = client_module.SEARCH_TAG_CAP
    with ctx.make_client(cache=False) as c:
        listed: Any = c.search(description="*", include=IncludeFields.DESCRIPTION, limit=TYPE_NAMES)
        masker.add(names_of(listed))
        r.info("tags listed with their descriptions", len(listed))

        def compare(label: str, expected: set[str], fits: Callable[[Any], bool], **search) -> None:
            try:
                found: Any = c.search(**search, include=IncludeFields.DESCRIPTION, limit=limit)
            except (AspenSqlError, httpx.HTTPStatusError) as e:
                # Only the type: the message can repeat the pattern, a part of a name
                r.check(f"{label}: the server accepts the query", False, type(e).__name__)
                return
            missing = expected - {tag_key(name) for name in names_of(found)}
            detail = f"{len(expected)} tags expected, {len(found)} found"
            if missing and len(found) >= limit:
                r.skip(f"{label}: finds the tags", f"{detail}, which is the limit")
            else:
                r.check(
                    f"{label}: finds the tags", not missing, f"{detail}, {len(missing)} missing"
                )
            r.check(f"{label}: every result matches", all(map(fits, found)))

        for char in "_%":
            label = f"{char} in the description"
            # Short, so that it has more to match than its own tag
            texts = re.findall(
                rf"[A-Za-z0-9]{{0,3}}{char}[A-Za-z0-9]{{0,3}}",
                "\n".join(entry["description"] for entry in listed),
            )
            if not texts:
                r.skip(label, "no such description in the list")
                continue
            text = max(texts, key=len)
            expected = {tag_key(e["name"]) for e in listed if text in e["description"]}
            compare(
                label,
                expected,
                lambda entry, text=text: text.lower() in entry["description"].lower(),
                description=text,
            )

        label = "_ or % in the tag pattern and the description"
        # Two ESCAPE conditions in one query
        for entry in listed:
            name = re.match(r"[A-Za-z0-9.]+[_%]", entry["name"])
            part = re.search(r"[A-Za-z0-9]{0,3}[_%][A-Za-z0-9]{0,3}", entry["description"])
            if name and part:
                break
        else:
            name = part = None
        if name and part:
            head, text = name[0].lower(), part[0]

            def fits_both(entry: Any) -> bool:
                in_description = text.lower() in entry["description"].lower()
                return in_description and entry["name"].lower().startswith(head)

            compare(
                label,
                {tag_key(e["name"]) for e in listed if fits_both(e) and text in e["description"]},
                fits_both,
                tag=f"{name[0]}*",
                description=text,
            )
        else:
            r.skip(label, "no such tag in the list")

        label = "_ in the tag pattern"
        starts = (re.match(r"[A-Za-z0-9.]+_", name) for name in names_of(listed))
        start = next((match[0] for match in starts if match), None)
        if start is None:
            r.skip(label, "no such name in the list")
            return
        compare(
            label,
            {tag_key(name) for name in names_of(listed) if name.lower().startswith(start.lower())},
            lambda entry: entry["name"].lower().startswith(start.lower()),
            tag=f"{start}*",
            description="*",
        )


# --- 6. Cache ----------------------------------------------------------------------------


def known_tag(ctx: Context) -> str | None:
    """The first test tag whose definition the server returns; the first tag without the feature."""
    if not ctx.features[TYPES]:
        return ctx.tag
    try:
        types, _, _ = read_definitions(ctx, ctx.s.tags)
    except (AspenError, httpx.HTTPError):
        return None
    return next((tag for tag in ctx.s.tags if tag_key(tag) in types), None)


def section_cache(ctx: Context) -> None:
    r, s = ctx.r, ctx.s
    # A read is cached only when the definition of its tags is known
    known = known_tag(ctx)
    tag = known or ctx.tag
    if known is None:
        r.check(
            "a test tag has a known definition, needed for a read to be cached",
            False,
            "none has: the checks that need a cached read fail as well",
        )
    # End well before historical_after (1 h by default) so the reads are cacheable
    end = pd.Timestamp(ctx.end) - pd.Timedelta(hours=1)
    span = {"start": str(end - pd.Timedelta(hours=1)), "end": str(end)}

    with r.guard("miss then hit"), ctx.make_client(cache=True) as c:
        log = RequestLog.attach(c)
        with log.capture() as first:
            df1 = ctx.read([tag], client=c, **span)
        with log.capture() as second:
            df2 = ctx.read([tag], client=c, **span)
        r.check("first read goes to the server", bool(data_requests(first)), request_count(first))
        r.check("second read is served from the cache", len(second) == 0, f"{len(second)} requests")
        r.check("cached result equals the first", df1.equals(df2))
        r.info("cache stats", c.get_cache_stats())

        with r.guard("copies independent"):
            if not df2.empty:
                # A value of the column's own type: pandas 3 rejects a float in a text column
                numeric = pd.api.types.is_numeric_dtype(df2.iloc[:, 0])
                marker: Any = -123456.0 if numeric else "changed by the release check"
                df2.iloc[0, 0] = marker
                df3 = ctx.read([tag], client=c, **span)
                r.check(
                    "changing a returned DataFrame leaves the cache unchanged",
                    df3.iloc[0, 0] != marker,
                )
            records = ctx.read([tag], client=c, output=OutputFormat.JSON, **span)
            records2 = ctx.read([tag], client=c, output=OutputFormat.JSON, **span)
            if records2:
                records2[0]["value"] = "changed"
                records2.append({"tag": "extra"})
                records3 = ctx.read([tag], client=c, output=OutputFormat.JSON, **span)
                r.check("changing a returned list leaves the cache unchanged", records3 == records)

        with r.guard("invalidate_cache"):
            removed = c.invalidate_cache(tags=[tag.swapcase()])
            r.check("invalidate_cache(tags=[other case]) removes entries", removed > 0, removed)
            with log.capture() as sent:
                ctx.read([tag], client=c, **span)
            r.check("next read goes to the server", bool(data_requests(sent)), request_count(sent))
            r.check(
                "clear_cache() empties the cache",
                c.clear_cache() >= 0 and c.get_cache_stats()["size"] == 0,
                c.get_cache_stats(),
            )

        with r.guard("historical_after"):
            recent = {
                "start": str(pd.Timestamp(ctx.end)),
                "end": str(server_now(s.server_timezone).tz_localize(None).floor("s")),
            }
            with log.capture() as sent:
                ctx.read([tag], client=c, **recent)
                ctx.read([tag], client=c, **recent)
            r.check(
                "a read ending now is not cached (2 reads, 2 trips)",
                len(data_requests(sent)) >= 2,
                request_count(sent),
            )
            with log.capture() as sent:
                c.read([tag])
                c.read([tag])
            r.check("SNAPSHOT is not cached", len(data_requests(sent)) >= 2, request_count(sent))

        with r.guard("search cache"):
            with log.capture() as sent:
                a = c.search(tag[:-1] + "*", limit=20)
                b = c.search(tag[:-1] + "*", limit=20)
            r.check(
                "repeated search is served from the cache",
                len(sent) == 1 and a == b,
                f"{len(sent)} requests",
            )

    with r.guard("credentials and shared cache"):
        if not s.username:
            r.skip("credentials and shared cache", "ASPEN_USERNAME is not set")
            return
        shared = AspenCache(CacheConfig())
        with (
            ctx.make_client(cache=shared) as c1,
            ctx.make_client(cache=shared) as c2,
            ctx.make_client(cache=shared, auth=httpx.BasicAuth(s.username, s.password)) as c3,
        ):
            logs = [RequestLog.attach(x) for x in (c1, c2, c3)]
            ctx.read([tag], client=c1, **span)
            with logs[1].capture() as sent:
                ctx.read([tag], client=c2, **span)
            r.check(
                "a second client with the same auth tuple shares the entry",
                len(sent) == 0,
                f"{len(sent)} requests",
            )
            with logs[2].capture() as sent:
                ctx.read([tag], client=c3, **span)
            r.check(
                "another auth identity (an httpx.BasicAuth object) does not",
                bool(data_requests(sent)),
                request_count(sent),
            )
            r.info(
                "second identity",
                "same credentials in an httpx.BasicAuth object: a separate cache identity, "
                "no second login",
            )


# --- 7. Errors and retries ---------------------------------------------------------------


class Always503(httpx.BaseTransport):
    """Local transport: answers every request with 503 and counts them (no server)."""

    def __init__(self) -> None:
        self.attempts = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.attempts += 1
        return httpx.Response(503, request=request)


def raw_sql(ctx: Context, sql: str) -> httpx.Response:
    xml = (
        f'<SQL g="aspy21_release" t="SQLplus" ds={query_builder.xml_attr(ctx.s.datasource)} '
        f'dso="CHARINT=N;CHARFLOAT=N;CHARTIME=N;CONVERTERRORS=N" '
        f'm="5" to="30" response="Record" s="1">{query_builder.cdata(sql)}</SQL>'
    )
    return post_xml(ctx, xml)


def section_errors(ctx: Context) -> None:
    r, tag = ctx.r, ctx.tag

    with r.guard("bad datasource"), ctx.make_client(datasource=NO_SUCH_DATASOURCE) as c:
        try:
            result = ctx.read([tag], client=c, output=OutputFormat.JSON)
            r.check(
                "read with a bad datasource raises AspenSqlError",
                False,
                f"no error, {len(result)} records",
            )
        except AspenSqlError as e:
            r.check("read with a bad datasource raises AspenSqlError", True, e)
        try:
            result = c.search(tag[:-1] + "*", limit=5)
            r.check(
                "Browse with a bad datasource raises AspenBrowseError", False, f"no error: {result}"
            )
        except AspenBrowseError as e:
            r.check("Browse with a bad datasource raises AspenBrowseError", True, e)
        try:
            result = c.read([tag])
            r.info("SNAPSHOT with a bad datasource", f"no error: {result}")
        except AspenError as e:
            r.info("SNAPSHOT with a bad datasource", f"{type(e).__name__}: {e}")

    with r.guard("bad SQL"):
        response = raw_sql(ctx, "Select name from all_records where name = 'O'Brien'")
        r.info("raw error response", response.text[:200])
        try:
            if ctx.features[EMPTY_BODY]:
                errors.sql_response_json(response)  # type: ignore[attr-defined]
            else:
                errors.raise_for_sql_error(response.json())
            r.check("bad SQL raises AspenSqlError", False, "no error")
        except AspenSqlError as e:
            r.check(
                "bad SQL raises AspenSqlError with the server's message",
                len(str(e)) > len("SQL API error: "),
                e,
            )

    with r.guard("Browse response shape"):
        query = f"dataSource={quote(NO_SUCH_DATASOURCE)}&tag=*&max=1&getTrendable=0"
        url = f"{ctx.client.base_url}/Browse?{query}"
        response = ctx.client._client.get(url)
        r.info("raw Browse error response", f"HTTP {response.status_code}: {response.text[:200]}")

    with r.guard("retries"):
        r.info("retries on the main client", ctx.client.retries)
        r.check(
            "retries reach every reader",
            all(rd.retries == ctx.client.retries for rd in ctx.client._readers),
        )
        for retries in (0, 1):
            transport = Always503()
            with (
                httpx.Client(transport=transport) as http,
                AspenClient(
                    PLACEHOLDER_URL, datasource="x", http_client=http, retries=retries
                ) as c,
            ):
                try:
                    c.read([tag], start=ctx.start, end=ctx.end)
                    r.check(f"retries={retries}: 503 raised", False, "no error")
                except httpx.HTTPStatusError:
                    r.check(
                        f"retries={retries}: {retries + 1} attempt(s) on a local 503 transport",
                        transport.attempts == retries + 1,
                        f"{transport.attempts} attempts",
                    )


# --- 8. Value types ----------------------------------------------------------------------

DEFINITION_KINDS = {
    "IP_ANALOGDEF": "analog",
    "IP_TEXTDEF": "text",
    "IP_DISCRETEDEF": "discrete",
}
TYPE_NAMES = 5000  # names whose definitions are read, in one request
TYPE_SAMPLE = 40  # tags read per kind
PROBE_REQUESTS = 40  # most requests spent on finding tags whose history cannot be read
_NUMBER = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?")
_OVERFLOW = re.compile(r">+|<+")
_LEADING_ZERO = re.compile(r"[+-]?0\d+(\.\d*)?")


def definition_kinds(records: list[Any]) -> dict[str, str]:
    """The kind of each tag in a definition response by tag key: "none" without a definition.

    Field names match in any case: IP.21 returns "name", but "DEFINITION".
    """
    kinds = {}
    for row in records:
        record = {str(k).lower(): v for k, v in row.items()} if isinstance(row, dict) else {}
        if record.get("name"):
            definition = str(record.get("definition") or "").strip().upper()
            kind = DEFINITION_KINDS.get(definition, "other") if definition else "none"
            kinds[tag_key(record["name"])] = kind
    return kinds


def describe_rows(records: list[Any]) -> str:
    """The number of rows and the names of their fields, without any value."""
    fields = sorted({str(field) for row in records if isinstance(row, dict) for field in row})
    return f"{len(records)} rows" + (f" with the fields {', '.join(fields)}" if fields else "")


def read_definitions(ctx: Context, names: list[str]) -> tuple[dict[str, str], float, str]:
    """Kinds by tag key of the tags with a definition, the seconds taken and the reply's form.

    One request, with the query the library sends.
    """
    builder = query_builder.SqlDefinitionQueryBuilder()  # type: ignore[attr-defined]
    xml = builder.build(tags=names, datasource=ctx.s.datasource)
    started = time.perf_counter()
    records = errors.sql_response_json(post_xml(ctx, xml))
    seconds = time.perf_counter() - started
    rows = records if isinstance(records, list) else []
    kinds = {key: kind for key, kind in definition_kinds(rows).items() if kind != "none"}
    return kinds, seconds, describe_rows(rows)


def spread(items: list[str], count: int) -> list[str]:
    """Up to count items, evenly spread: neighbours in name order are often alike."""
    count = min(count, len(items))
    return [items[i * len(items) // count] for i in range(count)]


def tag_values(result: Any, tags: list[str]) -> dict[str, list[Any]]:
    """The values of each tag that are not missing, from either output format."""
    if isinstance(result, pd.DataFrame):
        return {t: result[t].dropna().tolist() if t in result.columns else [] for t in tags}
    values: dict[str, list[Any]] = {t: [] for t in tags}
    for record in result:
        if record["value"] is not None and record["tag"] in values:
            values[record["tag"]].append(record["value"])
    return values


def is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_overflow(value: object) -> bool:
    """True for a run of > or <, which stands for a value the server cannot show."""
    return isinstance(value, str) and bool(_OVERFLOW.fullmatch(value.strip()))


def analog_state(values: list[Any]) -> str:
    """What an analog tag returned: "numbers", "overflow", "other text" or "wrong type".

    Other text from the server makes all values of the tag text; without any, a number as
    text is an error of the library.
    """
    texts = [v for v in values if not is_number(v)]
    if not texts:
        return "numbers"
    if any(not isinstance(v, str) for v in texts):
        return "wrong type"
    rest = [v for v in texts if not is_overflow(v)]
    if any(v.strip().strip("?") and not _NUMBER.fullmatch(v.strip()) for v in rest):
        return "other text"
    return "wrong type" if rest else "overflow"


def leading_zero_tags(records: list[Any], keys: set[str]) -> set[str]:
    """Keys of the tags that sent a number with a leading zero before another digit ("007")."""
    found = set()
    for record in records:
        if not isinstance(record, dict) or tag_key(record.get("name")) not in keys:
            continue
        value = record.get("value", record.get("name->ip_input_value"))
        if isinstance(value, str) and _LEADING_ZERO.fullmatch(value.strip()):
            found.add(tag_key(record["name"]))
    return found


def readable_tags(
    tags: list[str], read: Callable[[list[str]], object], max_requests: int
) -> tuple[list[str], int, int]:
    """Drop the tags whose history cannot be read: one of them fails the whole request.

    A failing group is split in halves until the tags that fail alone are found.

    Returns:
        The tags to use, in order, how many failed, and how many were left out untested
        because max_requests were sent
    """
    good: list[str] = []
    failed = untested = 0
    groups = [tags] if tags else []
    while groups:
        group = groups.pop(0)
        if max_requests <= 0:
            untested += len(group)
            continue
        max_requests -= 1
        try:
            read(group)
        except AspenSqlError:
            if len(group) == 1:
                failed += 1
            else:
                half = len(group) // 2
                groups[:0] = [group[:half], group[half:]]
        else:
            good += group
    return good, failed, untested


class ReplyLog:
    """httpx response hook: keeps the records of SQL replies while `keep` is set."""

    def __init__(self, client: AspenClient) -> None:
        self.keep = False
        self.records: list[Any] = []
        client._client.event_hooks["response"].append(self)

    def __call__(self, response: httpx.Response) -> None:
        if self.keep and response.request.method == "POST":
            response.read()
            try:
                payload = response.json()
            except ValueError:  # an empty body: no data
                return
            self.records += payload if isinstance(payload, list) else []


def run_masked(ctx: Context, name: str, check: Callable[[Context, Masker], None]) -> None:
    """Run checks on tags found by a search: nothing printed may name them or show a value."""
    r, s = ctx.r, ctx.s
    masker = Masker(connection_secrets(s.base_url, s.datasource, s.username, s.password))
    masker.add(s.tags)
    try:
        # The library's own log messages name tags: captured, not printed
        with LogCapture():
            check(ctx, masker)
    except Exception as e:
        r.check(f"{name} stopped", False, f"{type(e).__name__}: {masker.error(str(e))}")


def section_types(ctx: Context) -> None:
    if not ctx.features[TYPES]:
        ctx.r.skip("value types", f"no {TYPES} in this build")
        return
    run_masked(ctx, "types", check_types)


def check_types(ctx: Context, masker: Masker) -> None:
    r = ctx.r

    def labels(tags: list[str]) -> str:
        shown = ", ".join(masker.tag(t) for t in tags[:20])
        return shown + (f" and {len(tags) - 20} more" if len(tags) > 20 else "")

    started = time.perf_counter()
    found = names_of(ctx.client.search("*", limit=TYPE_NAMES))
    seconds = time.perf_counter() - started
    names = sendable([*ctx.s.tags, *found])[:TYPE_NAMES]
    masker.add(names)
    r.info("Browse *", f"{len(found)} names in {seconds:.1f}s")

    try:
        kinds, seconds, reply = read_definitions(ctx, names)
    except (AspenError, httpx.HTTPStatusError) as e:
        if isinstance(e, httpx.HTTPStatusError):
            message = f"HTTP {e.response.status_code}"
        else:
            message = f"{type(e).__name__}: {masker.error(str(e))}"
        r.check("the server answers the definition request", False, message)
        r.skip("types of values", "they are decided from the values without definitions")
        return
    count = Counter(kinds.values())
    r.check(
        "the server answers the definition request",
        any(count[kind] for kind in DEFINITION_KINDS.values()),
        f"{len(names)} names, {len(kinds)} with a definition, {seconds:.2f}s, one request"
        + ("" if kinds else f"; the reply has {reply}"),
    )
    order = (*DEFINITION_KINDS.values(), "other")
    r.info("tags per definition", ", ".join(f"{count[k]} {k}" for k in order))
    unknown = [t for t in names if tag_key(t) not in kinds]
    if unknown:
        r.info("names without a definition", f"{len(unknown)}: {labels(unknown)}")

    by_kind = {
        kind: spread([t for t in names if kinds.get(tag_key(t)) == kind], TYPE_SAMPLE)
        for kind in DEFINITION_KINDS.values()
    }
    # An hour earlier than the other sections, so that the reads can be cached
    end = pd.Timestamp(ctx.end) - pd.Timedelta(hours=1)
    start = end - pd.Timedelta(hours=ctx.args.hours)
    span: dict[str, Any] = {"start": str(start), "end": str(end), "read_type": ReaderType.RAW}

    with ctx.make_client(cache=False) as c:
        sample, failed, untested = readable_tags(
            [t for tags in by_kind.values() for t in tags],
            lambda tags: c.read(tags, **span),
            PROBE_REQUESTS,
        )
    if failed or untested:
        r.info("sampled tags left out", f"{failed} unreadable history, {untested} not tested")
    by_kind = {kind: [t for t in tags if t in set(sample)] for kind, tags in by_kind.items()}
    r.info("tags read", ", ".join(f"{len(tags)} {kind}" for kind, tags in by_kind.items()))
    if not sample:
        r.skip("types of values", "no tag to read")
        return
    for kind, tags in by_kind.items():
        if not tags:
            r.skip(f"{kind} tags", "none in the sample")

    analog = by_kind["analog"]
    with ctx.make_client(cache=False) as c:
        c.clear_cache()  # forgets the definitions, so that the first read asks for them
        log, replies = RequestLog.attach(c), ReplyLog(c)
        results: dict[tuple[str, OutputFormat], Any] = {}
        with log.capture() as first:
            for name, params in (("SNAPSHOT", {}), ("RAW", span)):
                for output in OutputFormat:
                    replies.keep = True
                    results[name, output] = c.read(sample, output=output, **params)
                    replies.keep = False
        zeros = leading_zero_tags(replies.records, {tag_key(t) for t in analog})
        asked = len(lookups(first))
        r.check("definitions of all tags are read in one request", asked == 1, f"{asked} requests")

        for (name, output), result in results.items():
            check_read_types(ctx, f"{name} {output}", name, tag_values(result, sample), by_kind)
        if analog:
            values = tag_values(results["SNAPSHOT", OutputFormat.JSON], analog)
            shown = [t for t in analog if any(map(is_overflow, values[t]))]
            r.info("analog tags with a run of > or < in the snapshot", f"{len(shown)}")
            r.info(
                "analog tags that send a leading zero (007), now a number",
                f"{len(zeros)} of {len(analog)}",
            )

        with log.capture() as again:
            c.read(sample)
            c.read(sample, **span)
        r.check("a second read asks for no definitions", not lookups(again), request_count(again))
    with ctx.make_client(cache=False) as other:
        log = RequestLog.attach(other)
        with log.capture() as sent:
            other.read(sample)
            other.read(sample, **span)
        ok = not lookups(sent) and len(data_requests(sent)) >= 2
        r.check("nor does a new client with cache=False", ok, request_count(sent))

    with ctx.make_client(cache=True) as cached, ctx.make_client(cache=False) as plain:
        log = RequestLog.attach(cached)
        for output in OutputFormat:
            reference = plain.read(sample, output=output, **span)
            if len(reference) == 0:
                r.skip(f"{output}: cached read", "no values in the range")
                continue
            stored = cached.read(sample, output=output, **span)
            with log.capture() as sent:
                hit = cached.read(sample, output=output, **span)
            r.check(f"{output}: a repeated read is cached", not sent, request_count(sent))
            r.check(
                f"{output}: same result with and without the cache",
                same_result(reference, stored) and same_result(reference, hit),
            )


def same_result(a: Any, b: Any) -> bool:
    """True for equal values of equal types (1 == 1.0, but they are not the same result)."""
    if isinstance(a, pd.DataFrame):
        return isinstance(b, pd.DataFrame) and a.equals(b) and list(a.dtypes) == list(b.dtypes)
    return a == b and all(type(x["value"]) is type(y["value"]) for x, y in zip(a, b, strict=True))


def check_read_types(
    ctx: Context,
    label: str,
    read: str,
    values: dict[str, list[Any]],
    by_kind: dict[str, list[str]],
) -> None:
    """Check the types of one read; counts only, no tag and no value in the output."""
    r = ctx.r
    for kind in ("text", "discrete"):
        with_values = [t for t in by_kind[kind] if values[t]]
        if not with_values:
            continue
        wrong = [t for t in with_values if not all(type(v) is str for v in values[t])]
        r.check(
            f"{label}: values of {kind} tags are text",
            not wrong,
            f"{len(with_values)} tags with values, {len(wrong)} wrong",
        )
    analog = [t for t in by_kind["analog"] if values[t]]
    if not analog:
        return
    states = Counter(analog_state(values[t]) for t in analog)
    r.check(
        f"{label}: values of analog tags are numbers",
        not states["wrong type"],
        f"{len(analog)} tags with values, {states['wrong type']} wrong",
    )
    if states["other text"]:
        r.info(f"{label}: analog tags with other text", f"{states['other text']}, all values text")
    if read == "RAW":
        shown = sum(any(map(is_overflow, values[t])) for t in analog)
        r.check(f"{label}: no analog value is a run of > or <", not shown, f"{shown} tags")


# --- 9. Long tag names -------------------------------------------------------------------

LONG_NAME_TAGS = 20  # tags tried, as the history of many cannot be read
LONG_NAME_HOURS = 4.0  # shortest time range: the tags may have few values


def section_longnames(ctx: Context) -> None:
    if not ctx.features[LONG_NAMES]:
        ctx.r.skip("long tag names", f"no {LONG_NAMES} in this build")
        return
    run_masked(ctx, "longnames", check_long_names)


def works_without_width(ctx: Context, tag: str, read_type: ReaderType, span: dict) -> bool:
    """Whether the server accepts the query of a failed read once the name has no width.

    Tells a rejected width, an error of the library, from history that cannot be read.
    """
    aggregate = read_type in AGGREGATES
    builder: Any = (
        query_builder.SqlAggregatesQueryBuilder()
        if aggregate
        else query_builder.SqlHistoryQueryBuilder()
    )
    xml = builder.build([tag], datasource=ctx.s.datasource, read_type=read_type, **span)
    try:
        errors.sql_response_json(post_xml(ctx, re.sub(r"name width \d+", "name", xml)))
    except AspenSqlError:
        return False
    return True


def check_long_names(ctx: Context, masker: Masker) -> None:
    """Read tags whose names IP.21 cuts in SQL replies; rows sent must reach the result."""
    r = ctx.r
    found = names_of(ctx.client.search("*", limit=TYPE_NAMES))
    masker.add(found)
    shortest = query_builder.DEFAULT_NAME_WIDTH  # type: ignore[attr-defined]
    longest = query_builder.MAX_NAME_LENGTH  # type: ignore[attr-defined]
    names = sendable(name for name in found if shortest < len(name) <= longest)
    r.info("names longer than 24 characters", f"{len(names)} of {len(found)}")
    if not names:
        r.skip("reads of a long name", "Browse found none")
        return
    names = spread(names, LONG_NAME_TAGS)

    end = pd.Timestamp(ctx.end)
    start = end - pd.Timedelta(hours=max(ctx.args.hours, LONG_NAME_HOURS))
    span = {"start": str(start), "end": str(end)}

    with ctx.make_client(cache=False) as c:
        replies = ReplyLog(c)
        replies.keep = True

        def read(tags: list[str], column: str, **params: Any) -> tuple[list[dict], list[dict]]:
            """The rows with a value that the server sent, and the result."""
            replies.records = []
            # With the status, a value that cannot be shown keeps its record
            result = c.read(tags, include=IncludeFields.STATUS, output=OutputFormat.JSON, **params)
            rows = [x for x in replies.records if isinstance(x, dict) and x.get(column) is not None]
            return rows, result

        sent, result = read(names, "name->ip_input_value")
        if sent:
            keys = {tag_key(row.get("name")) for row in sent}
            missing = keys - {tag_key(record["tag"]) for record in result}
            r.check(
                "SNAPSHOT: every tag with a value is in the result",
                not missing,
                f"{len(names)} tags read, {len(sent)} sent with a value, {len(missing)} missing",
            )
        else:
            r.skip("SNAPSHOT of long names", f"no current value of {len(names)} tags")

        unreadable = empty = 0
        for tag in names:
            try:
                sent, result = read([tag], "value", read_type=ReaderType.RAW, limit=1000, **span)
            except AspenSqlError:
                if works_without_width(ctx, tag, ReaderType.RAW, span):
                    r.check("RAW: the server accepts the width of the name", False)
                    return
                unreadable += 1
                continue
            if sent:
                break
            empty += 1
        else:
            reason = f"{unreadable} with unreadable history, {empty} without values"
            r.skip("RAW and AVG of a long name", f"{len(names)} tags tried: {reason}")
            return
        r.info("tags tried", f"{unreadable} unreadable and {empty} empty before the one read")
        r.check("RAW: the values are in the result", bool(result), f"{len(sent)} rows sent")

        try:
            sent, result = read([tag], "avg", read_type=ReaderType.AVG, interval=600, **span)
        except AspenSqlError:
            if works_without_width(ctx, tag, ReaderType.AVG, {**span, "interval": 600}):
                r.check("AVG: the server accepts the width of the name", False)
            else:
                r.skip("AVG of a long name", "the server has no averages of the tag")
            return
        if sent:
            r.check("AVG: the values are in the result", bool(result), f"{len(sent)} rows sent")
        else:
            r.skip("AVG of a long name", "the server sent no averages")


# --- 10. Performance ---------------------------------------------------------------------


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


def section_perf(ctx: Context) -> None:
    r, tags = ctx.r, ctx.s.tags
    end = pd.Timestamp(ctx.end)
    start = end - pd.Timedelta(days=ctx.args.days)
    r.info("large read", f"RAW, {len(tags)} tag(s), {ctx.args.days:g} day(s)")
    results: dict[str, Any] = {}
    with ctx.make_client(timeout=max(ctx.s.timeout, 300.0)) as c:
        for output in (OutputFormat.DATAFRAME, OutputFormat.JSON):
            with r.guard(f"large read {output}"), server_timer() as server:
                started = time.perf_counter()
                result = ctx.read(tags, client=c, start=str(start), end=str(end), output=output)
                total = time.perf_counter() - started
                results[output] = result
                r.info(
                    f"{output}",
                    f"{len(result)} rows, {total:.2f}s total: server {sum(server):.2f}s, "
                    f"client {total - sum(server):.2f}s, {len(server)} request(s)",
                )
    df, records = results.get(OutputFormat.DATAFRAME), results.get(OutputFormat.JSON)
    if df is not None and records is not None:
        json_counts = Counter(rec["tag"] for rec in records)
        df_counts = counts(df, tags)
        r.check(
            "same values per tag in both outputs",
            all(json_counts.get(t, 0) == df_counts[t] for t in tags),
            df_counts,
        )
        r.check(
            "time index sorted, no missing timestamps",
            df.index.is_monotonic_increasing and not df.index.hasnans,
        )


# --- Existing scripts --------------------------------------------------------------------


def run_existing(r: Report) -> None:
    # check_site.py checks the built website, not the server, and fails without site/
    left_out = {Path(__file__).name, "check_site.py"}
    scripts = sorted(p for p in (ROOT / "scripts").glob("check_*.py") if p.name not in left_out)
    smoke = ROOT / "scripts" / "smoke_test.py"
    if smoke.exists():
        scripts.insert(0, smoke)
    env = {**os.environ, "ASPEN_LOG_LEVEL": os.getenv("ASPEN_LOG_LEVEL_EXISTING", "WARNING")}
    for script in scripts:
        name = f"scripts/{script.name}"
        r.emit(f"  --- {name}")
        started = time.perf_counter()
        try:
            done = subprocess.run(
                [sys.executable, str(script)],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=1800,
                check=False,
            )
        except subprocess.TimeoutExpired:
            r.check(name, False, "timed out after 1800 s")
            continue
        for line in (done.stdout + done.stderr).splitlines():
            r.emit(f"    | {line}")
        seconds = time.perf_counter() - started
        r.check(
            f"{name} exits with 0", done.returncode == 0, f"exit {done.returncode}, {seconds:.1f}s"
        )


# --- Main --------------------------------------------------------------------------------

SECTION_FUNCTIONS: dict[str, tuple[str, Callable[[Context], None]]] = {
    "client": ("Client", section_client),
    "reads": ("Reads", section_reads),
    "timezones": ("Time zones", section_timezones),
    "rowlimits": ("Row limits and re-reads", section_rowlimits),
    "search": ("Search", section_search),
    "cache": ("Cache", section_cache),
    "errors": ("Errors and retries", section_errors),
    "types": ("Value types by definition", section_types),
    "longnames": ("Tag names over 24 characters", section_longnames),
    "perf": ("Performance", section_perf),
}


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only release check against a live IP.21 server"
    )
    parser.add_argument(
        "--quick", action="store_true", help="skip slow checks (perf, many-tag re-reads)"
    )
    parser.add_argument(
        "--section", action="append", choices=SECTIONS, help="run only this section (repeatable)"
    )
    parser.add_argument(
        "--run-existing",
        action="store_true",
        help="also run smoke_test.py and the other check_*.py scripts that use the server",
    )
    parser.add_argument(
        "--hours", type=float, default=1.0, help="time range of the reads (default 1)"
    )
    parser.add_argument(
        "--days", type=float, default=1.0, help="time range of the large read (default 1)"
    )
    parser.add_argument(
        "--limit", type=int, default=10, help="row limit for the re-read checks (default 10)"
    )
    parser.add_argument(
        "--many-tags",
        type=int,
        default=20,
        help="tags with values for the re-read path (default 20, 0 skips)",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=ROOT / ".env",
        help="settings file (default .env in the project root)",
    )
    parser.add_argument(
        "--log-level",
        default="ERROR",
        help="aspy21 log level (default ERROR, keeps the output short)",
    )
    return parser.parse_args(argv)


def git_revision() -> str:
    """Short commit hash and branch of the checkout, or "" without git."""

    def git(*args: str) -> str:
        try:
            out = subprocess.run(
                ["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=10, check=True
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return out.stdout.strip()

    commit = git("rev-parse", "--short", "HEAD")
    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    return f"{commit} on {branch}" if commit else ""


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    settings = load_settings(args.env_file)
    if isinstance(settings, str):
        print(f"ERROR: {settings}")
        return 1
    configure_logging(args.log_level)
    r = Report(settings.secrets())
    features = detect_features()

    end = server_now(settings.server_timezone).tz_localize(None).floor("s") - timedelta(hours=1)
    start = end - timedelta(hours=args.hours)
    sections = [s for s in SECTIONS if not args.section or s in args.section]
    if args.quick and not args.section:
        sections = [s for s in sections if s not in SLOW_SECTIONS]

    r.emit("aspy21 release check")
    r.emit(f"  aspy21 {aspy21.__version__} (installed metadata) from {aspy21.__file__}")
    revision = git_revision()
    if revision:
        r.emit(f"  Checkout: {revision}")
    r.emit(
        f"  Python {platform.python_version()}, httpx {httpx.__version__}, pandas {pd.__version__}"
    )
    r.emit(f"  Server host: {settings.host}, {len(settings.tags)} test tag(s)")
    r.emit(
        f"  Server timezone: {settings.server_timezone or 'not set'}, "
        f"verify_ssl={settings.verify_ssl}"
    )
    now = server_now(settings.server_timezone).floor("s").tz_localize(None)
    r.emit(
        f"  Range: {start} to {end} (server local; ends 1 h before the server's now, {now}), "
        f"sections: {', '.join(sections)}"
    )
    for name, present in features.items():
        r.emit(f"  Feature {name}: {'yes' if present else 'no'}")

    with LogCapture() as construction:
        client = AspenClient(
            settings.base_url,
            auth=(settings.username, settings.password) if settings.username else None,
            datasource=settings.datasource,
            timeout=settings.timeout,
            verify_ssl=settings.verify_ssl,
            server_timezone=settings.server_timezone,
        )
    with client:
        ctx = Context(
            s=settings,
            r=r,
            args=args,
            features=features,
            client=client,
            log=RequestLog.attach(client),
            start=str(start),
            end=str(end),
            construction_warnings=construction.messages,
        )
        ctx.agg_tag = pick_agg_tag(ctx) if set(sections) & {"reads", "timezones"} else None
        if ctx.agg_tag:
            r.emit(f"  INFO aggregate tag: {ctx.agg_tag}")
        else:
            r.emit("  INFO aggregate tag: none (no test tag returned AVG values)")
        for number, name in enumerate(SECTIONS, 1):
            if name in sections:
                title, function = SECTION_FUNCTIONS[name]
                with r.section(number, name, title):
                    function(ctx)

    if args.run_existing:
        with r.section(len(SECTIONS) + 1, "existing", "Existing check scripts"):
            run_existing(r)
    return r.summary()


if __name__ == "__main__":
    sys.exit(main())
