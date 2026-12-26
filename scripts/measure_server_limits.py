"""Measure what a live IP.21 server can handle, without changing anything on it.

Sections (--section runs only the ones named):
    tags      how many tags one request can hold, per read type, and whether smaller
              requests are faster. After an IP.21 error of RAW, up to 25 smaller requests
              look for the tags that cause it
    ranges    how long RAW reads over 1 to 90 days take to start and to finish
    types     which source tells a tag's type (Browse map type, definition tables,
              definition column), compared with the values of the last day; whether the
              numbers behind runs of > or < can be read, and where they lie
    parallel  whether requests sent together run together or wait for each other

Made for a server in use. Only SELECT queries and Browse requests are sent, never repeated
after a failure, one at a time (except in "parallel") with a short pause, sizes growing
step by step. Hard caps, whatever the options say: 5,000 tags, 90 days, 4 parallel
requests, 500,000 rows per request. What stops the growth:
    - an IP.21 error or a request slower than --stop-after stops that read type in "tags"
      and the section elsewhere (in "types" an IP.21 error is a result). A slow Browse
      request does not: it only delays the list of tag names
    - an HTTP error status, or a response that is not from IP.21 (a login or maintenance
      page), stops the section
    - a timeout (also HTTP 408, 502, 503, 504) or a failed connection stops the run, as the
      query may still be running, and so does a refused login
    - "parallel" is skipped after an error, except an IP.21 error in "tags" or "types", and
      when 1 day of RAW is slow already alone
--budget limits the whole run and is checked before every request, so only a request
already sent can run past it. Each section gets a share; unused time goes to the next.

The output can be shared: tags are printed as T1, T2, ...; the server, datasource, user and
values are not printed, and names are replaced in error texts. For analog tags that return
text, "types" prints the shape of up to 3 values per tag, with every digit as 9 and every
letter as a ("Bad 12" as "aaa 99"). Numbers read for runs of > or < are only counted as
above, below or within the graph limits of their tags. Ctrl+C keeps the results printed so far.

Reads connection settings from .env in the project root (see .env.example).

Usage:
    python scripts/measure_server_limits.py --dry-run
    python scripts/measure_server_limits.py [--section NAME ...] [--budget 180]
        [--stop-after 20] [--pattern "*"] [--max-tags 5000] [--max-days 90]
        [--max-parallel 4] [--max-rows 500000]
"""

from __future__ import annotations

import argparse
import io
import math
import os
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlencode, urlsplit

import httpx
import pandas as pd
from dotenv import load_dotenv

import aspy21
from aspy21 import AspenError, ReaderType, retry
from aspy21.errors import is_no_data_result, sql_response_json
from aspy21.query_builder import (
    SqlAggregatesQueryBuilder,
    SqlDescriptionQueryBuilder,
    SqlHistoryQueryBuilder,
    SqlSnapshotQueryBuilder,
    cdata,
    sql_literal,
    sql_timestamp,
    xml_attr,
)
from aspy21.utils import chunked, server_now, tag_key

# Hard caps: options can lower them, never raise them
MAX_TAGS = 5_000
MAX_DAYS = 90
MAX_PARALLEL = 4
MAX_ROWS = 500_000

HTTP_TIMEOUT = 120.0  # giving up early may leave the query running on the server
# Login refused (repeating it can lock the account), or a proxy or the server gave up
# waiting: as after a timeout, the query may still be running
RUN_STOP_STATUS = (401, 403, 408, 502, 503, 504)
PAUSE = 0.3  # seconds between requests

TAG_STEPS = (10, 100, 500, 1000, 2000, 5000)
DAY_STEPS = (1, 7, 30, 90)
PARALLEL_STEPS = (1, 2, 4)
CHUNK_SIZES = (100, 500)
COMPARED_DAYS = 30
PIECE_DAYS = 7
ROUNDS = 2
READS = ("SNAPSHOT", "descriptions", "RAW", "AVG")
COMPARED_READS = ("RAW", "AVG")
TAG_MINUTES = 10

TYPE_SAMPLE = 200
TOP_UP = 10  # tags taken from a definition table the sample holds none of
VALUE_ROWS = 100_000  # rows per request when reading a day of values
KEY_TAGS = 50
MAP_LOOKUPS = 10
DEFINITIONS = ("IP_ANALOGDEF", "IP_DISCRETEDEF", "IP_TEXTDEF")
# Words in capitals or with an underscore that error texts may show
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
# Search for tags that make a RAW read fail: requests in all, two of them for the last check
SEARCH_REQUESTS = 25
SEARCH_CHECKS = 2
MAX_FAILING_TAGS = 3
SEARCH_LABEL = "search for failing RAW tags"

WIDE_TAGS = 5
WIDE_ROWS = 5_000
WIDE_LABEL = "numbers behind runs of > or <"
# Ways to read a number that is returned as a run of > or <. The syntax is unverified: an
# IP.21 error is a result
NUMBER_FORMS = (
    "CAST({} AS REAL)",
    "{} + 0",
    "CAST({} AS CHAR USING 'F20.6')",
    "CAST({} AS CHAR FORMAT 'F20.6')",
)

SHAPE_LENGTH = 20
SHAPES_PER_TAG = 3
SHAPE_TAGS = 10
EXPECTED = {"analog": "numeric", "text": "text"}

# Share of the budget used up when each section ends, when all sections run
BUDGET_SHARES = {"tags": 0.45, "ranges": 0.7, "types": 0.88, "parallel": 1.0}
SECTIONS = tuple(BUDGET_SHARES)
OUT_OF_TIME = "time budget used up"


# --- Planning (pure) --------------------------------------------------------------------


def steps_up_to(steps: Sequence[int], cap: int) -> list[int]:
    """Return the steps below cap, then cap itself (at most the last step)."""
    cap = min(cap, steps[-1])
    return [step for step in steps if step < cap] + ([cap] if cap > 0 else [])


@dataclass(frozen=True)
class Options:
    """Settings of a run, with the hard caps applied whatever was asked for."""

    pattern: str = "*"
    sections: tuple[str, ...] = SECTIONS
    budget: float = 180.0
    stop_after: float = 20.0
    max_tags: int = MAX_TAGS
    max_days: int = MAX_DAYS
    max_parallel: int = MAX_PARALLEL
    max_rows: int = MAX_ROWS

    def __post_init__(self) -> None:
        for name, cap in (
            ("max_tags", MAX_TAGS),
            ("max_days", MAX_DAYS),
            ("max_parallel", MAX_PARALLEL),
            ("max_rows", MAX_ROWS),
            ("stop_after", HTTP_TIMEOUT),
        ):
            object.__setattr__(self, name, min(getattr(self, name), cap))
        # Current values, descriptions and look-ups return one row per tag
        object.__setattr__(self, "max_tags", min(self.max_tags, self.max_rows))


def plan_tags(n_names: int, options: Options) -> list[tuple[int, str]]:
    """Return the (tags, read type) steps: every read type at a size before the next size."""
    sizes = steps_up_to(TAG_STEPS, min(n_names, options.max_tags))
    return [(size, read) for size in sizes for read in READS]


def plan_types() -> list[str]:
    return [
        "Browse map types",
        *(f"names in {table}" for table in DEFINITIONS),
        "definition column of all_records",
        "RAW values of 1 day",
        "INT values of 1 day",
        "SNAPSHOT values",
        "key and label of discrete tags",
        WIDE_LABEL,
    ]


def plan_parallel(n_tags: int, options: Options) -> list[tuple[int, int]]:
    """Return the (round, requests at once) steps."""
    levels = steps_up_to(PARALLEL_STEPS, min(n_tags, options.max_parallel))
    return [(number, level) for number in range(1, ROUNDS + 1) for level in levels]


def split_range(start: datetime, end: datetime, days: int) -> list[tuple[datetime, datetime]]:
    """Split a time range into pieces of up to days; neighbours share their boundary."""
    pieces = []
    while start < end:
        piece_end = min(start + timedelta(days=days), end)
        pieces.append((start, piece_end))
        start = piece_end
    return pieces


def sample_names(entries: Sequence[tuple[str, str]], count: int) -> list[str]:
    """Pick up to count names from (name, map type) pairs, some of every map type."""
    groups: dict[str, list[str]] = defaultdict(list)
    for name, map_type in entries:
        groups[map_type].append(name)
    picked: list[str] = []
    ordered = sorted(groups.values(), key=len)
    for i, names in enumerate(ordered):
        take = min(len(names), (count - len(picked)) // (len(ordered) - i))
        # Spread over the group: neighbours in name order are often of one kind
        picked += [names[j * len(names) // take] for j in range(take)]
    return picked


# --- Reading results (pure) -------------------------------------------------------------


def records_of(payload: object) -> list[dict[str, Any]]:
    """Return the rows of a SQL response as records, for both response formats.

    Raises:
        AspenError: If the response has another structure
    """
    if payload is None or is_no_data_result(payload):
        return []
    if isinstance(payload, list):
        records = [record for record in payload if isinstance(record, dict)]
        if payload and not records:
            raise AspenError("unexpected response structure") from TypeError("no records")
        return records
    try:
        result = payload["data"][0]  # type: ignore[index]
        columns = {column["i"]: column["n"] for column in result["cols"]}
        return [
            {columns[item["i"]]: item.get("v") for item in row["fld"]}
            for row in result.get("rows") or []
        ]
    except (KeyError, IndexError, TypeError) as e:
        raise AspenError("unexpected response structure") from e


def row_counts(records: Iterable[dict[str, Any]]) -> Counter[tuple[str, str, str]]:
    """Count rows by tag, time and value, to compare two results whatever their order."""
    return Counter(
        (tag_key(r.get("name")), str(r.get("ts")), repr(r.get("value", r.get("avg"))))
        for r in records
    )


def drop_boundary_rows(
    records: list[dict[str, Any]], boundaries: Sequence[datetime]
) -> list[dict[str, Any]]:
    """Leave out rows exactly on a boundary: neighbouring pieces both return them."""
    if not records or not boundaries:
        return records
    # The server labels local times "Z": read them all as UTC and drop the label
    times = pd.DatetimeIndex(
        pd.to_datetime([r.get("ts") for r in records], format="ISO8601", utc=True, errors="coerce")
    ).tz_localize(None)
    on_boundary = times.isin(list(boundaries))
    return [r for r, drop in zip(records, on_boundary, strict=True) if not drop]


def same_rows(one: Counter, pieces: Counter) -> str:
    """Describe whether two results hold the same rows."""
    if one == pieces:
        return "yes"
    return f"NO: {(one - pieces).total()} only in one, {(pieces - one).total()} only in pieces"


_NUMBER = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?")


def value_kind(value: object) -> str | None:
    """Return "number", "digits", "numeric text" or "text"; None for no usable value."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return "number"
    text = str(value).strip()
    if not text.strip("?"):  # empty, or the run of ? sent for values that don't fit
        return None
    if re.fullmatch(r"[+-]?[0-9]+", text):
        return "digits"
    return "numeric text" if _NUMBER.fullmatch(text) else "text"


def has_value(value: object) -> bool:
    """Return False for None and blank text only: 0 is a value."""
    return value is not None and bool(str(value).strip())


def value_shape(value: object) -> str:
    """Return the form of a value without the value: digits as 9, letters as a."""
    text = " ".join(str(value).split())[:SHAPE_LENGTH]
    return "".join("9" if c.isnumeric() else "a" if c.isalpha() else c for c in text)


def looks_like(kinds: Counter[str] | None) -> str:
    """Return what a tag's values look like; None means the tag was not read."""
    if kinds is None:
        return "not read"
    total = kinds.total()
    if not total:
        return "none"
    if not kinds["text"]:
        return "numeric"
    return "text" if kinds["text"] == total else "mixed"


def definition_class(label: str) -> str:
    """Return analog, discrete, text or other for a definition or map type name."""
    found = [kind for kind in ("analog", "discrete", "text") if kind.upper() in label.upper()]
    return found[0] if len(found) == 1 else "other"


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
        replace = {tag_key(secret): "***" for secret in self.secrets}
        for key, number in self.numbers.items():
            replace.setdefault(key, f"T{number}")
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
            r"(?<!\w)(['\"])(.*?)(\1|$)",
            lambda m: m[0] if re.fullmatch(r"\s*(T\d+|\*\*\*)\s*", m[2]) else "'...'",
            text,
            flags=re.DOTALL,
        )
        text = " ".join(text.split())
        return text if len(text) <= limit else text[:limit] + "..."

    def error(self, text: str) -> str:
        """Return an error text of the server with unknown names left out as well.

        Hides text in parentheses ("Failed to connect to server ( HOST )") and words that
        look like names: with a digit or an inner . _ - / in them, or in capitals.
        """

        def hide(match: re.Match[str]) -> str:
            word = match[0].rstrip(".")
            if word.upper() in SAFE_WORDS or re.fullmatch(r"T?\d+", word):
                return match[0]
            return "..." if re.search(r"\d|\w[._\-/\\@$#%&+]+\w|^[A-Z]{2,}$", word) else match[0]

        text = re.sub(r"\([^()]*(\)|$)", "(...)", self.text(text, limit=1000))
        text = re.sub(r"[^\s,;:='\"()*]+", hide, text)
        return text if len(text) <= 120 else text[:120] + "..."

    @staticmethod
    def _regex(key: str) -> str:
        # Short names ("A", "12") only as whole words, or they would match everywhere
        return re.escape(key) if len(key) > 3 else rf"(?<!\w){re.escape(key)}(?!\w)"


# --- Requests ---------------------------------------------------------------------------


class SectionStop(Exception):
    """Ends the current section."""


class RunStop(Exception):
    """Ends the run."""


@dataclass(frozen=True)
class Request:
    """One read-only request. Creating one that is over a cap or not a SELECT fails."""

    body: str = ""  # XML of a SQL request; empty for Browse
    query: str = ""  # query string of a Browse request
    tags: int = 0
    days: float = 0
    rows: int = 0

    def __post_init__(self) -> None:
        if self.tags > MAX_TAGS or self.days > MAX_DAYS or self.rows > MAX_ROWS:
            raise ValueError("request over a hard cap")
        if self.body and not re.search(r"<!\[CDATA\[\s*SELECT\s", self.body, re.IGNORECASE):
            raise ValueError("only SELECT queries are sent")


@dataclass
class Result:
    """Outcome of one request."""

    request: Request
    seconds: float = 0.0  # to the end of the body
    header_seconds: float = 0.0  # to the response headers
    started: float = 0.0
    received: int = 0
    status: int | None = None
    payload: Any = None
    records: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    # "", "server" (an error IP.21 reports), "body" (not an IP.21 response, e.g. a login or
    # maintenance page), "http" or "connection"
    failure: str = ""

    @property
    def ok(self) -> bool:
        return not self.failure

    @property
    def cut(self) -> bool:
        """True when the result reached the row cap, so rows are missing."""
        return 0 < self.request.rows <= len(self.records)

    @property
    def tag_count(self) -> int:
        return len({tag_key(record.get("name")) for record in self.records})

    def note(self) -> str:
        return self.error or ("ROW CAP" if self.cut else "ok" if self.records else "no rows")


class Runner:
    """Sends requests and applies the budget and the stop rules in one place."""

    def __init__(self, http: httpx.Client, base_url: str, masker: Masker, options: Options) -> None:
        self.http = http
        self.http.event_hooks = {"request": [], "response": [self._headers_received]}
        self.base_url = base_url
        self.masker = masker
        self.options = options
        self.deadline = math.inf
        self.sent = 0
        self.had_error = False
        self.section_stop = ""
        self.run_stop = ""

    def begin_section(self, deadline: float) -> None:
        self.deadline = deadline
        self.section_stop = ""

    def one(self, request: Request, tolerate: Sequence[str] = ()) -> Result:
        return self.batch([request], tolerate)[0]

    def batch(self, requests: Sequence[Request], tolerate: Sequence[str] = ()) -> list[Result]:
        """Send requests at the same time and wait for all of them.

        Args:
            requests: Up to MAX_PARALLEL requests
            tolerate: Outcomes that do not end the section: "server" (an IP.21 error)
                and "slow". Every other failure makes the next call raise

        Raises:
            SectionStop: Before sending, if the section has to end or its time is over
            RunStop: Before sending, if the run has to end
        """
        if len(requests) > self.options.max_parallel:
            raise ValueError("too many parallel requests")
        if self.sent:
            time.sleep(PAUSE)
        if self.run_stop:
            raise RunStop(self.run_stop)
        if self.section_stop:
            raise SectionStop(self.section_stop)
        if time.monotonic() >= self.deadline:
            raise SectionStop(OUT_OF_TIME)

        results = [Result(request) for request in requests]
        self.sent += len(requests)
        # Threads even for one request: on Windows Ctrl+C does not interrupt a socket wait
        threads = [
            threading.Thread(target=self._fetch, args=(result,), daemon=True) for result in results
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            while thread.is_alive():
                thread.join(0.05)

        for result in results:
            self._apply_rules(result, tolerate)
        return results

    def _apply_rules(self, result: Result, tolerate: Sequence[str]) -> None:
        if result.failure == "connection" or result.status in RUN_STOP_STATUS:
            self.run_stop = self.run_stop or result.error
            self.had_error = True
        elif result.failure and result.failure not in tolerate:
            self.section_stop = self.section_stop or result.error
            self.had_error = True
        elif self.slow(result) and "slow" not in tolerate:
            self.section_stop = self.section_stop or self.slow_reason(result)

    def slow(self, result: Result) -> bool:
        return result.seconds > self.options.stop_after

    def slow_reason(self, result: Result) -> str:
        return f"{result.seconds:.1f} s, over --stop-after {self.options.stop_after:g}"

    def _headers_received(self, response: httpx.Response) -> None:
        response.request.extensions["measured"].append(time.perf_counter())

    def _fetch(self, result: Result) -> None:
        request = result.request
        measured: list[float] = []
        kwargs: dict[str, Any] = {"extensions": {"measured": measured}}
        if request.body:
            method, url = "POST", f"{self.base_url}/SQL"
            kwargs |= {"content": request.body, "headers": {"Content-Type": "text/xml"}}
        else:
            method, url = "GET", f"{self.base_url}/Browse?{request.query}"
        response = None
        result.started = time.perf_counter()
        try:
            response = retry.send(self.http, method, url, retries=0, **kwargs)
        except httpx.HTTPStatusError as e:
            result.status = e.response.status_code
            result.failure, result.error = "http", f"HTTP {result.status}"
        except Exception as e:
            # Only the type: the message can hold the server's address
            result.failure, result.error = "connection", type(e).__name__
        result.seconds = time.perf_counter() - result.started
        result.header_seconds = (measured[0] - result.started) if measured else result.seconds
        if response is None:
            return
        result.status, result.received = response.status_code, len(response.content)
        try:
            if request.body:
                result.payload = sql_response_json(response)
                result.records = records_of(result.payload)
            else:
                result.payload = browse_entries(response)
        except Exception as e:
            # An error with a cause is about the form of the response, and may quote it
            if isinstance(e, AspenError) and e.__cause__ is None:
                result.failure, result.error = "server", self.masker.error(str(e))
            else:
                result.failure, result.error = "body", "unexpected response"


def browse_entries(response: httpx.Response) -> list[tuple[str, str]]:
    """Return the (tag name, map type) pairs of a Browse response."""
    data = response.json()["data"]
    result = data.get("result")
    if isinstance(result, dict) and result.get("er", 0) != 0:
        raise AspenError(f"Browse error: {result.get('es')}")
    entries = [entry for entry in data.get("tags", []) if isinstance(entry.get("t"), str)]
    return [
        (entry["t"], str(entry["m"]) if has_value(entry.get("m")) else "(empty)")
        for entry in entries
    ]


# --- Building requests ------------------------------------------------------------------


class Requests:
    """Builds the requests, with the library's own query builders where it has one."""

    def __init__(self, datasource: str, max_rows: int) -> None:
        self.datasource = datasource
        self.max_rows = max_rows

    def browse(self, pattern: str, limit: int) -> Request:
        params = {"dataSource": self.datasource, "tag": pattern, "max": limit, "getTrendable": 0}
        return Request(query=urlencode(params, safe="*", quote_via=quote), tags=limit)

    def read(
        self,
        read: str,
        tags: list[str],
        start: datetime,
        end: datetime,
        *,
        interval: int | None = None,
        rows: int | None = None,
    ) -> Request:
        days = (end - start) / timedelta(days=1)
        rows = min(rows or self.max_rows, self.max_rows)
        span = (str(start), str(end))
        if read == "SNAPSHOT":
            body = SqlSnapshotQueryBuilder().build(tags, self.datasource)
        elif read == "descriptions":
            body = SqlDescriptionQueryBuilder().build(tags, self.datasource)
        elif read == "AVG":
            body = SqlAggregatesQueryBuilder().build(
                tags, *span, self.datasource, ReaderType.AVG, max_rows=rows
            )
        else:
            body = SqlHistoryQueryBuilder().build(
                tags, *span, self.datasource, ReaderType(read), interval, max_rows=rows
            )
        if read in ("SNAPSHOT", "descriptions"):
            # One row per tag and the row limit is the number of tags: never cut
            return Request(body=body, tags=len(tags))
        return Request(body=body, tags=len(tags), days=days, rows=rows)

    def select(self, sql: str, rows: int, tags: int = 0, days: float = 0) -> Request:
        rows = min(rows, self.max_rows)
        body = (
            f'<SQL g="aspy21_measure" t="SQLplus" ds={xml_attr(self.datasource)} '
            f'dso="CHARINT=N;CHARFLOAT=N;CHARTIME=N;CONVERTERRORS=N" '
            f'm="{int(rows)}" to="30" response="Record" s="1">{cdata(sql)}</SQL>'
        )
        return Request(body=body, tags=tags, days=days, rows=rows)


def name_list(names: Iterable[str]) -> str:
    return ", ".join(sql_literal(name) for name in names)


def sendable(names: Iterable[str]) -> list[str]:
    """Drop repeated names and names that cannot be sent inside CDATA."""
    unique = {tag_key(name): name for name in names if "]]>" not in name}
    return list(unique.values())


# --- Output -----------------------------------------------------------------------------


def say(text: str = "") -> None:
    print(text, flush=True)


def line(widths: Sequence[int], *cells: object) -> None:
    """Print a table row; columns with a negative width are left-aligned."""
    parts = []
    for width, cell in zip(widths, cells, strict=False):
        text = f"{cell:.2f}" if isinstance(cell, float) else str(cell)
        parts.append(text.rjust(width) if width > 0 else text.ljust(-width))
    say("  " + "  ".join(parts).rstrip())


class Todo:
    """The planned steps of a section, to report the ones that did not run."""

    def __init__(self) -> None:
        self.left: list[str] = []

    def plan(self, labels: Iterable[str]) -> None:
        self.left = list(labels)

    def done(self, label: str) -> None:
        if label in self.left:
            self.left.remove(label)

    def skip(self, labels: Iterable[str], reason: str) -> None:
        skipped = [label for label in labels if label in self.left]
        for label in skipped:
            self.left.remove(label)
        if skipped:
            say(f"  skipped: {', '.join(skipped)} ({reason})")


# --- Sections ---------------------------------------------------------------------------


@dataclass
class Context:
    """What the sections share."""

    options: Options
    runner: Runner
    requests: Requests
    masker: Masker
    test_tags: list[str]
    now: datetime
    todo: Todo = field(default_factory=Todo)
    entries: list[tuple[str, str]] | None = None  # from Browse; None until asked
    # Why the 1-day RAW read of all test tags is too slow to send in parallel; "" when it is
    # fast enough, None until it was read
    day_read: str | None = None
    browse_error: str = ""
    notes: list[str] = field(default_factory=list)  # growth stopped in the current section

    @property
    def end(self) -> datetime:
        """End of the history reads: late enough values are archived 2 hours later."""
        return self.now - timedelta(hours=2)

    def stop_growing(self, what: str, reason: str, larger: Iterable[str]) -> None:
        """Say why a read type or range grows no further, and which steps that skips."""
        self.notes.append(f"{what}: {reason}")
        say(f"  stopped growing: {what}: {reason}")
        self.todo.skip(larger, "not measured")

    def growth_problem(self, result: Result) -> str:
        """Return why the next larger request is not sent, or ""."""
        if result.error:
            return result.error
        if self.runner.slow(result):
            return self.runner.slow_reason(result)
        return "row cap reached, so rows are missing" if result.cut else ""

    def browse(self) -> list[tuple[str, str]]:
        """Return (name, map type) of up to max_tags tags, asking the server once.

        A slow answer only delays the list of names, so it does not end the section.
        """
        if self.entries is None:
            limit = self.options.max_tags
            request = self.requests.browse(self.options.pattern, limit)
            result = self.runner.one(request, tolerate=("server", "slow"))
            self.entries = []
            self.browse_error = result.error
            if result.ok:
                map_types = {tag_key(name): map_type for name, map_type in result.payload}
                names = sendable(name for name, _ in result.payload)[:limit]
                self.entries = [(name, map_types[tag_key(name)]) for name in names]
                self.masker.add(names)
            say(
                f"  Browse: {len(self.entries)} tags, {result.seconds:.2f} s"
                + (f", {result.error}" if result.error else "")
            )
        return self.entries


def compare(
    ctx: Context,
    title: str,
    one: Request,
    split: dict[str, list[Request]],
    boundaries: Sequence[datetime] = (),
    tolerate: Sequence[str] = (),
) -> bool:
    """Compare one request with the same read in pieces; return True if all of it ran."""
    widths = COMPARE_WIDTHS
    expected: Counter = Counter()
    single_cut = False
    for label, requests in {"one request": [one], **split}.items():
        rows: Counter = Counter()
        results: list[Result] = []
        problem, cut = "", False
        for request in requests:
            try:
                result = ctx.runner.one(request, tolerate)
            except (SectionStop, RunStop, KeyboardInterrupt) as e:
                reason = f"incomplete: {e or 'interrupted'}"
                line(widths, f"{title}, {label}", len(results), "", "", "", reason)
                raise
            results.append(result)
            cut = cut or result.cut
            rows += row_counts(drop_boundary_rows(result.records, boundaries))
            result.records, result.payload = [], None  # free the memory
            if not result.ok:
                problem = result.error
            elif ctx.runner.slow(result):
                problem = ctx.runner.slow_reason(result)
            if problem:
                break
        if label == "one request":
            expected, single_cut = rows, cut
            verdict = "ROW CAP" if cut else ""
        else:
            verdict = "row cap, not compared" if cut or single_cut else same_rows(expected, rows)
        seconds = [result.seconds for result in results]
        line(
            widths,
            f"{title}, {label}",
            len(results),
            sum(seconds),
            max(seconds),
            rows.total(),
            problem or verdict,
        )
        if problem:
            return False
    return True


COMPARE_WIDTHS = (-32, 8, 8, 9, 9, 0)
COMPARE_HEADER = ("", "requests", "total s", "slowest s", "rows", "same rows")


def section_tags(ctx: Context) -> None:
    """Grow the number of tags per request, then compare one request with chunks."""
    options, runner, todo = ctx.options, ctx.runner, ctx.todo
    todo.plan(tag_labels(plan_tags(options.max_tags, options)))
    names = [name for name, _ in ctx.browse()]
    if not names:
        raise SectionStop(ctx.browse_error or "Browse returned no tags")
    steps = plan_tags(len(names), options)
    todo.plan(tag_labels(steps))

    start, end = ctx.end - timedelta(minutes=TAG_MINUTES), ctx.end
    widths = (5, -12, 8, 8, 8, 9, 4, 0)
    line(widths, "tags", "read", "sent KB", "seconds", "rows", "tags back", "HTTP", "result")
    worked: dict[str, int] = {}
    stopped: set[str] = set()
    failed: dict[str, int] = {}  # read type -> size at which IP.21 reported an error
    for size, read in steps:
        if read in stopped:
            continue
        request = ctx.requests.read(read, names[:size], start, end)
        result = runner.one(request, tolerate=("server", "slow"))
        todo.done(f"{read} {size}")
        line(
            widths,
            size,
            read,
            len(request.body.encode()) / 1024,
            result.seconds,
            len(result.records),
            result.tag_count,
            result.status or "-",
            result.note(),
        )
        if reason := ctx.growth_problem(result):
            stopped.add(read)
            if result.failure == "server":
                failed[read] = size
            larger = [f"{r} {n}" for n, r in steps if r == read and n > size]
            ctx.stop_growing(f"{read} at {size} tags", reason, larger)
        else:
            worked[read] = size

    if "RAW" in failed:

        def read_names(read: str, tags: list[str]) -> Result:
            request = ctx.requests.read(read, tags, start, end)
            return runner.one(request, tolerate=("server", "slow"))

        size = failed["RAW"]
        # Only at the size where AVG failed too: a larger one would be growing past its stop
        find_failing_tags(
            ctx, names[:size], worked.get("RAW", 0), read_names, failed.get("AVG") == size
        )
    todo.done(SEARCH_LABEL)

    say()
    line(COMPARE_WIDTHS, *COMPARE_HEADER)
    for read in COMPARED_READS:
        label = f"{read} in chunks"
        size = worked.get(read, 0)
        chunk_sizes = [chunk for chunk in CHUNK_SIZES if chunk < size]
        if not chunk_sizes:
            todo.skip([label], f"needs a read of more than {CHUNK_SIZES[0]} tags that worked")
            continue

        def build(tags: list[str], read: str = read) -> Request:
            return ctx.requests.read(read, tags, start, end)

        split = {
            f"chunks of {chunk}": [build(tags) for tags in chunked(names[:size], chunk)]
            for chunk in reversed(chunk_sizes)
        }
        title = f"{read} {size} tags"
        if compare(ctx, title, build(names[:size]), split, tolerate=("server", "slow")):
            todo.done(label)
        else:
            todo.skip([label], "comparison stopped")


class SearchStop(Exception):
    """Ends the search for failing tags before it is complete."""


class FailingTags:
    """Finds the single tags that make a RAW read fail, by halving failing groups."""

    def __init__(self, ctx: Context, read: Callable[[list[str]], Result]) -> None:
        self.ctx = ctx
        self.read = read
        self.requests = 0
        self.seconds = 0.0
        self.failing: dict[str, str] = {}  # tag -> error
        self.unexplained: list[int] = []  # sizes of failing groups without a failing tag

    def search(self, group: list[str]) -> None:
        """Read a group; while it fails, find one failing tag and read the rest again.

        Raises:
            SearchStop: If the search cannot be completed
        """
        while group and self._fails(group):
            name = self._one_failing(group)
            if name is None:
                return
            group = [other for other in group if other != name]

    def _one_failing(self, group: list[str]) -> str | None:
        """Halve a failing group down to one tag; None if that tag can be read alone."""
        failed_size = len(group)  # of the smallest request that failed
        while len(group) > 1:
            middle = len(group) // 2
            if self._fails(group[:middle]):
                group = group[:middle]
                failed_size = middle
            else:
                # The failing tag must be in the other half: no need to read that half
                group = group[middle:]
        if failed_size > 1 and not self._fails(group):
            self.unexplained.append(failed_size)
            return None
        if len(self.failing) > MAX_FAILING_TAGS:
            raise SearchStop(f"more than {MAX_FAILING_TAGS} tags fail alone")
        return group[0]

    def _fails(self, group: list[str]) -> bool:
        """Send one read and return whether IP.21 reported an error."""
        if self.requests >= SEARCH_REQUESTS - SEARCH_CHECKS:
            raise SearchStop(f"{self.requests} requests were not enough")
        result = self.read(group)
        self.requests += 1
        self.seconds += result.seconds
        if self.ctx.runner.slow(result):
            raise SearchStop(self.ctx.runner.slow_reason(result))
        if result.failure not in ("", "server"):
            raise SearchStop(result.error)
        if result.failure and len(group) == 1:
            self.failing[group[0]] = result.error
        return bool(result.failure)


def find_failing_tags(
    ctx: Context,
    names: list[str],
    worked: int,
    read: Callable[[str, list[str]], Result],
    check_avg: bool,
) -> None:
    """Tell whether the number of tags or single tags make a RAW read of names fail.

    Args:
        ctx: Shared state
        names: The tags of the failing request
        worked: How many of them, from the first one, could be read in one request
        read: Sends one read of the given type for the given tags
        check_avg: Also read AVG once without the failing tags
    """
    size = len(names)
    say()
    say(
        f"  RAW of {size} tags failed: is it the number of tags or single tags? "
        f"Reading tags {worked + 1} to {size} in smaller requests"
    )
    finder = FailingTags(ctx, lambda tags: read("RAW", tags))
    incomplete = "interrupted"
    try:
        for group in chunked(names[worked:], worked or max(size // 2, 1)):
            finder.search(group)
        incomplete = ""
    except SearchStop as e:
        incomplete = str(e)
    except (SectionStop, RunStop) as e:
        incomplete = str(e)
        raise
    finally:
        say(f"    {finder.requests} requests, {finder.seconds:.2f} s")
        for name, error in finder.failing.items():
            say(f"    fails alone: {ctx.masker.tag(name)}: {error}")
        for group_size in finder.unexplained:
            say(f"    a group of {group_size} tags fails, but no single tag found in it does")
        if incomplete:
            say(f"    search incomplete: {incomplete}")
    if incomplete:
        return

    failing = list(finder.failing)
    rest = [name for name in names if name not in finder.failing]
    if not rest:
        say("    every tag fails alone: the number of tags is not the cause")
        return
    left_out = f"without the {len(failing)} failing" if failing else "again, none failed alone"
    result = read("RAW", rest)
    say(f"    RAW, {len(rest)} tags {left_out}: {result.seconds:.2f} s, {result.note()}")
    if result.ok:
        verdict = (
            "single tags are the cause, not the number of tags"
            if failing
            else "the error did not come back, so neither is shown to be the cause"
        )
    elif result.failure == "server":
        verdict = "the number of tags or their combination is a cause" + (
            " besides the failing tags" if failing else ""
        )
    else:
        verdict = "not known, the last request failed for another reason"
    say(f"    result: {verdict}")
    if ctx.runner.slow(result):
        say(f"    AVG not read: RAW took {ctx.runner.slow_reason(result)}")
    elif check_avg:
        result = read("AVG", rest)
        say(f"    AVG, the same {len(rest)} tags: {result.seconds:.2f} s, {result.note()}")


def tag_labels(steps: Iterable[tuple[int, str]]) -> list[str]:
    return [
        *(f"{read} {size}" for size, read in steps),
        SEARCH_LABEL,
        *(f"{read} in chunks" for read in COMPARED_READS),
    ]


def range_labels(options: Options) -> list[str]:
    return [
        *(f"{days} days" for days in steps_up_to(DAY_STEPS, options.max_days)),
        f"{PIECE_DAYS}-day pieces",
    ]


def section_ranges(ctx: Context) -> None:
    """Grow the time range of a RAW read, then compare one request with 7-day pieces."""
    options, runner, todo = ctx.options, ctx.runner, ctx.todo
    todo.plan(range_labels(options))
    widths = (5, 9, 8, 9, 8, 4, 0)
    say(f"  RAW, {len(ctx.test_tags)} test tags in one request")
    line(widths, "days", "headers s", "total s", "rows", "MB", "HTTP", "result")
    worked = 0
    all_days = steps_up_to(DAY_STEPS, options.max_days)
    for days in all_days:
        start = ctx.end - timedelta(days=days)
        request = ctx.requests.read("RAW", ctx.test_tags, start, ctx.end)
        # A slow request ends the growth here, but not the comparison of a shorter range
        result = runner.one(request, tolerate=("slow",))
        todo.done(f"{days} days")
        line(
            widths,
            days,
            result.header_seconds,
            result.seconds,
            len(result.records),
            result.received / 1e6,
            result.status or "-",
            result.note(),
        )
        if days == 1:
            ctx.day_read = runner.slow_reason(result) if runner.slow(result) else ""
        if reason := ctx.growth_problem(result):
            larger = [f"{n} days" for n in all_days if n > days]
            ctx.stop_growing(f"RAW, range of {days} d", reason, larger)
            break
        if days <= COMPARED_DAYS:
            worked = days

    label = f"{PIECE_DAYS}-day pieces"
    if worked <= PIECE_DAYS:
        if not (runner.section_stop or runner.run_stop):
            todo.skip([label], f"needs a read of more than {PIECE_DAYS} days that worked")
        return
    pieces = split_range(ctx.end - timedelta(days=worked), ctx.end, PIECE_DAYS)

    def build(start: datetime, end: datetime) -> Request:
        return ctx.requests.read("RAW", ctx.test_tags, start, end)

    say()
    line(COMPARE_WIDTHS, *COMPARE_HEADER)
    finished = compare(
        ctx,
        f"{worked} days",
        build(pieces[0][0], pieces[-1][1]),
        {label: [build(*piece) for piece in pieces]},
        boundaries=[piece_end for _, piece_end in pieces[:-1]],
    )
    if finished:
        todo.done(label)
        say("  rows exactly on a boundary between pieces are left out on both sides")


@dataclass
class TypeFindings:
    """What the types section learned, by tag key."""

    names: list[str]
    sources: dict[str, dict[str, str]] = field(default_factory=dict)  # source -> tag -> label
    values: dict[str, dict[str, Counter[str]]] = field(default_factory=dict)  # read -> tag -> kinds
    shapes: dict[str, Counter[str]] = field(default_factory=dict)  # tag -> RAW text shapes


def section_types(ctx: Context) -> None:
    """Compare the sources of a tag's type with what its values look like."""
    ctx.todo.plan(plan_types())
    entries = ctx.browse()
    found = TypeFindings(names=[])
    names = sendable([*ctx.test_tags, *sample_names(entries, TYPE_SAMPLE)])
    found.names = names[: ctx.options.max_tags]
    ctx.masker.add(found.names)
    say(f"  sample: {len(found.names)} tags ({len(ctx.test_tags)} test tags)")
    if entries:
        say("  map types of all tags from Browse:")
        print_counts(ctx, Counter(map_type for _, map_type in entries))
    try:
        find_sources(ctx, found, entries)
        find_values(ctx, found)
        print_agreement(ctx, found)
        discrete = print_discrete(ctx, found)
        probe_keys(ctx, discrete)
        probe_wide_numbers(ctx, found)
    except (SectionStop, RunStop, KeyboardInterrupt):
        # Report what the requests so far have shown
        if "RAW" in found.values and "SNAPSHOT values" in ctx.todo.left:
            print_agreement(ctx, found)
        raise


def print_counts(ctx: Context, counts: Counter[str], limit: int = 15) -> None:
    for label, number in counts.most_common(limit):
        say(f"    {number:>5}  {ctx.masker.text(label, 40)}")
    if len(counts) > limit:
        say(f"    ... and {len(counts) - limit} more")


PROBE_WIDTHS = (-38, 8, 6, 7, 0)


def probe(ctx: Context, label: str, request: Request, column: str = "name") -> Result:
    """Send a query that may not work; an IP.21 error is a result here."""
    result = ctx.runner.one(request, tolerate=("server",))
    result.records = [{k.lower(): v for k, v in r.items()} for r in result.records]
    filled = sum(has_value(r.get(column)) for r in result.records)
    note = result.note()
    line(PROBE_WIDTHS, label, result.seconds, len(result.records), filled, note)
    return result


def find_sources(ctx: Context, found: TypeFindings, entries: list[tuple[str, str]]) -> None:
    """Ask each candidate source for the type of the sampled tags."""
    todo, requests = ctx.todo, ctx.requests
    map_types = {tag_key(name): map_type for name, map_type in entries}
    missing = [n for n in ctx.test_tags if tag_key(n) not in map_types and "*" not in n]
    for name in missing[:MAP_LOOKUPS]:
        result = ctx.runner.one(requests.browse(name, 1), tolerate=("server", "slow"))
        if result.ok:
            map_types |= {tag_key(tag): map_type for tag, map_type in result.payload}
        if ctx.runner.slow(result):
            say(f"  Browse for one tag: {result.seconds:.2f} s, the other test tags are left out")
            break
    if map_types:
        found.sources["map type"] = map_types
    todo.done("Browse map types")

    line(PROBE_WIDTHS, "probe", "seconds", "rows", "filled", "result")
    tables: dict[str, set[str]] = {}
    answered: dict[str, set[str]] = defaultdict(set)  # table -> tags it is known for

    def look_up(names: list[str], table: str) -> None:
        sql = f"SELECT name FROM {table} WHERE name IN ({name_list(names)})"
        # One row more than tags, so a complete result is not taken for a cut one (unless
        # --max-rows forbids it: then only a table holding every tag looks cut)
        request = requests.select(sql, len(names) + 1, tags=len(names))
        result = probe(ctx, f"{table}, {len(names)} names", request)
        if result.ok:
            tables.setdefault(table, set()).update(tag_key(r.get("name")) for r in result.records)
            answered[table].update(map(tag_key, names))

    for table in DEFINITIONS:
        look_up(found.names, table)
        todo.done(f"names in {table}")

    # The sample should hold some tags of each definition
    added: list[str] = []
    for table in [table for table in tables if not tables[table]]:
        room = min(TOP_UP, ctx.options.max_tags - len(found.names) - len(added))
        if room <= 0:
            say(f"  {table}: none in the sample, and no room for more under --max-tags")
            continue
        request = requests.select(f"SELECT name FROM {table}", room)
        result = ctx.runner.one(request, tolerate=("server",))
        names = sendable(r["name"] for r in result.records if isinstance(r.get("name"), str))
        known = {tag_key(name) for name in [*found.names, *added]}
        new = [name for name in names if tag_key(name) not in known]
        ctx.masker.add(new)
        added += new
        tables[table].update(map(tag_key, names))
        answered[table].update(map(tag_key, names))
        note = result.error or f"{len(new)} tags added to the sample"
        line(PROBE_WIDTHS, f"{table}, any names", result.seconds, len(names), len(names), note)
    if added:
        for table in list(tables):
            look_up(added, table)
        found.names += added

    if tables:
        labels = {}
        for key in map(tag_key, found.names):
            holding = [table for table in DEFINITIONS if key in tables.get(table, ())]
            complete = all(key in answered[table] for table in DEFINITIONS)
            labels[key] = "+".join(holding) or ("(none)" if complete else "(unknown)")
        found.sources["definition table"] = labels
        counts = Counter(labels.values())
        several = sum(number for label, number in counts.items() if "+" in label)
        unknown = f", unknown: {counts['(unknown)']} (a look-up failed)"
        say(
            f"  in no definition table: {counts['(none)']} tags, in several: {several}"
            + (unknown if counts["(unknown)"] else "")
        )

    names = found.names
    sql = f"SELECT name, definition FROM all_records WHERE name IN ({name_list(names)})"
    request = requests.select(sql, len(names) + 1, tags=len(names))
    result = probe(ctx, f"definition column, {len(names)} names", request, "definition")
    labels = {
        tag_key(r.get("name")): str(r["definition"]).strip()
        for r in result.records
        if has_value(r.get("definition"))
    }
    if labels:
        found.sources["definition column"] = labels
    todo.done("definition column of all_records")


def find_values(ctx: Context, found: TypeFindings) -> None:
    """Read a day of RAW and INT values and the current ones.

    Keeps only the kinds of the values and, for RAW text values, their shapes.
    """
    start, end = ctx.end - timedelta(days=1), ctx.end
    plan = (("RAW", "value"), ("INT", "value"), ("SNAPSHOT", "name->ip_input_value"))
    for read, column in plan:
        kinds = found.values.setdefault(read, {})
        pending = found.names
        rows, seconds, count, error = 0, 0.0, 0, ""
        try:
            while pending and not error:
                request = ctx.requests.read(
                    read,
                    pending,
                    start,
                    end,
                    interval=3600 if read == "INT" else None,
                    rows=VALUE_ROWS,
                )
                result = ctx.runner.one(request, tolerate=("server",))
                rows += len(result.records)
                seconds += result.seconds
                count += 1
                error = result.error
                if error:
                    break
                for record in result.records:
                    counts = kinds.setdefault(tag_key(record.get("name")), Counter())
                    if kind := value_kind(record.get(column)):
                        counts[kind] += 1
                    if kind == "text" and read == "RAW":
                        shapes = found.shapes.setdefault(tag_key(record.get("name")), Counter())
                        shapes[value_shape(record.get(column))] += 1
                if result.cut:
                    # Tags come one after another: read the ones after the cut again
                    left = [name for name in pending if tag_key(name) not in kinds]
                    if len(left) == len(pending):
                        error = "row cap reached without a sampled tag"
                    pending = left
                else:
                    for name in pending:
                        kinds.setdefault(tag_key(name), Counter())
                    pending = []
        finally:
            say(
                f"  {read} values: {rows} rows in {count} requests, {seconds:.2f} s, "
                f"{len(found.names) - len(pending)} of {len(found.names)} tags read"
                + (f", {error}" if error else "")
            )
        ctx.todo.done(f"{read} values" + ("" if read == "SNAPSHOT" else " of 1 day"))


def print_agreement(ctx: Context, found: TypeFindings) -> None:
    """Print each source's labels against what the RAW values look like."""
    looks = {
        tag_key(name): looks_like(found.values["RAW"].get(tag_key(name))) for name in found.names
    }
    columns = ("numeric", "text", "mixed", "none", "not read")
    widths = (-17, -32, 5, *(8 for _ in columns))
    say()
    say("  what the RAW values of 1 day look like, by source:")
    line(widths, "source", "label", "tags", *columns)
    for source, labels in found.sources.items():
        table: dict[str, Counter[str]] = defaultdict(Counter)
        for key, look in looks.items():
            table[labels.get(key, "(no answer)")][look] += 1
        for label, counts in sorted(table.items(), key=lambda item: -item[1].total())[:15]:
            shown = ctx.masker.text(label, 29)
            line(widths, source, shown, counts.total(), *(counts[c] for c in columns))
    for source, labels in found.sources.items():
        agree, differ = 0, []
        for name in found.names:
            expected = EXPECTED.get(definition_class(labels.get(tag_key(name), "")))
            look = looks[tag_key(name)]
            if expected is None or look in ("none", "not read"):
                continue
            if look == expected:
                agree += 1
            else:
                differ.append(f"{ctx.masker.tag(name)} {look}")
        total = agree + len(differ)
        say(
            f"  {source}: agrees for {agree} of {total} analog and text tags with values"
            + (f"; not for {limited(differ)}" if differ else "")
        )

    print_shapes(ctx, found, looks)


def tags_defined_as(found: TypeFindings, kind: str) -> tuple[str, list[str]]:
    """Return the first source that knows tags of this definition, and those tags."""
    for source in ("definition table", "definition column", "map type"):
        labels = found.sources.get(source, {})
        names = [n for n in found.names if definition_class(labels.get(tag_key(n), "")) == kind]
        if names:
            return source, names
    return "", []


def print_shapes(ctx: Context, found: TypeFindings, looks: dict[str, str]) -> None:
    """Print the shapes of the text values that analog tags returned."""
    _, analog = tags_defined_as(found, "analog")
    odd = [name for name in analog if looks[tag_key(name)] in ("text", "mixed")]
    if not odd:
        return
    say("  shapes of the text values of analog tags (digits as 9, letters as a):")
    for name in odd[:SHAPE_TAGS]:
        shapes = found.shapes[tag_key(name)]
        total = found.values["RAW"][tag_key(name)].total()
        shown = [f"{n} x '{shape}'" for shape, n in shapes.most_common(SHAPES_PER_TAG)]
        more = f" and {len(shapes) - len(shown)} more shapes" if len(shapes) > len(shown) else ""
        say(
            f"    {ctx.masker.tag(name)}: {shapes.total()} of {total} values are text: "
            f"{', '.join(shown)}{more}"
        )
    if len(odd) > SHAPE_TAGS:
        say(f"    ... and {len(odd) - SHAPE_TAGS} more tags")


def limited(items: Sequence[str], limit: int = 20) -> str:
    more = f" and {len(items) - limit} more" if len(items) > limit else ""
    return ", ".join(items[:limit]) + more


def print_discrete(ctx: Context, found: TypeFindings) -> list[str]:
    """Print the kinds of values discrete tags return; return them, number-like first."""
    source, discrete = tags_defined_as(found, "discrete")
    if not discrete:
        say("  no discrete tags found by any source")
        return []

    say()
    say(f"  values of {len(discrete)} discrete tags (from the {source}):")
    widths = (-10, 6, 9, 9, 9, 13)
    header = ("read", "tags", "JSON str", "JSON num", "digits", "text+numbers")
    line(widths, *header)
    per_tag: dict[str, dict[str, Counter[str]]] = defaultdict(dict)
    for read, kinds in found.values.items():
        total: Counter[str] = Counter()
        for name in discrete:
            counts = kinds.get(tag_key(name))
            if counts:
                per_tag[name][read] = counts
                total += counts
        with_values = [counts for name in discrete if (counts := per_tag[name].get(read))]
        both = sum(looks_like(counts) == "mixed" for counts in with_values)
        strings = total.total() - total["number"]
        line(widths, read, len(with_values), strings, total["number"], total["digits"], both)
    differing = [
        ctx.masker.tag(name)
        for name in discrete
        if len({looks_like(counts) for counts in per_tag[name].values()}) > 1
    ]
    say(f"  kind differs between read types: {len(differing)} tags {limited(differing)}".rstrip())
    numeric = [
        name
        for name in discrete
        if any(looks_like(counts) != "text" for counts in per_tag[name].values())
    ]
    if numeric:
        say("  tags returning numbers (JSON str/JSON num/digits):")
    for name in numeric[:10]:
        cells = [
            f"{read} {c.total() - c['number']}/{c['number']}/{c['digits']}"
            for read, c in per_tag[name].items()
        ]
        say(f"    {ctx.masker.tag(name)}: {', '.join(cells)}")
    if len(numeric) > 10:
        say(f"    ... and {len(numeric) - 10} more")
    return numeric + [name for name in discrete if name not in numeric]


def probe_keys(ctx: Context, discrete: list[str]) -> None:
    """Try to get the key next to the label, to tell which one a returned number is."""
    label = "key and label of discrete tags"
    if not discrete:
        ctx.todo.skip([label], "no discrete tags")
        return
    names = discrete[:KEY_TAGS]
    where = f"name IN ({name_list(names)})"
    start, end = ctx.end - timedelta(days=1), ctx.end
    times = " AND ".join(sql_literal(sql_timestamp(str(t))) for t in (start, end))
    probes = {
        "current value, IP_DISCRETEDEF": (
            (
                f"SELECT name, ip_input_value v, CAST(ip_input_value AS INTEGER) k "
                f"FROM IP_DISCRETEDEF WHERE {where}"
            ),
            len(names) + 1,
            0,
        ),
        "current value, all_records": (
            (
                f"SELECT name, name->ip_input_value v, CAST(name->ip_input_value AS INTEGER) k "
                f"FROM all_records WHERE {where}"
            ),
            len(names) + 1,
            0,
        ),
        "history": (
            (
                f"SELECT name, value v, CAST(value AS INTEGER) k FROM history(80) "
                f"WHERE {where} AND ts BETWEEN {times} AND request=4"
            ),
            min(10_000, ctx.options.max_rows),
            1,
        ),
    }
    say()
    say(f"  value (v) next to CAST(value AS INTEGER) (k), {len(names)} discrete tags:")
    line(PROBE_WIDTHS, "probe", "seconds", "rows", "k filled", "result")
    for title, (sql, rows, days) in probes.items():
        request = ctx.requests.select(sql, rows, tags=len(names), days=days)
        result = probe(ctx, title, request, "k")
        if result.records:
            say(f"    {describe_keys(result.records)}")
    ctx.todo.done(label)
    say("  a number equal to k is the key (or a label equal to it); a different one is a label")


def overflow_mark(value: object) -> str:
    """Return ">" or "<" for a value that is a run of that character, else ""."""
    text = str(value).strip()
    return text[0] if text and text[0] in "<>" and not text.strip(text[0]) else ""


def wide_number_tags(found: TypeFindings) -> list[str]:
    """Return the analog tags whose RAW values are all runs of > or <."""
    _, analog = tags_defined_as(found, "analog")
    raw = found.values.get("RAW", {})
    return [
        name
        for name in analog
        if looks_like(raw.get(tag_key(name))) == "text"
        and all(overflow_mark(shape) for shape in found.shapes[tag_key(name)])
    ]


def number_of(value: object) -> float | None:
    return None if value_kind(value) in (None, "text") else float(str(value))


def probe_wide_numbers(ctx: Context, found: TypeFindings) -> None:
    """Try to read the numbers of tags that return runs of > or <, and place them."""
    names = wide_number_tags(found)[:WIDE_TAGS]
    if not names:
        ctx.todo.skip([WIDE_LABEL], "no analog tag with only such values")
        return
    where = f"name IN ({name_list(names)})"
    start, end = ctx.end - timedelta(days=1), ctx.end
    times = " AND ".join(sql_literal(sql_timestamp(str(t))) for t in (start, end))
    sources = {
        "history": (
            "value",
            f"FROM history(80) WHERE {where} AND ts BETWEEN {times} AND request=4",
            WIDE_ROWS,
            1,
        ),
        "current": ("name->ip_input_value", f"FROM all_records WHERE {where}", len(names) + 1, 0),
    }
    say()
    say(f"  the value (v) of {len(names)} analog tags with runs of > or <, read as a number (n):")
    line(PROBE_WIDTHS, "probe", "seconds", "rows", "n filled", "result")
    readable: dict[str, list[dict[str, Any]]] = {}
    working_form = ""
    for source, (column, rest, rows, days) in sources.items():
        for form in NUMBER_FORMS:
            sql = f"SELECT name, {column} v, {form.format(column)} n {rest}"
            request = ctx.requests.select(sql, rows, tags=len(names), days=days)
            result = probe(ctx, f"{source}, {form.format('v')}", request, "n")
            if result.records:
                say(f"    {describe_wide(result.records)}")
            numbers = [
                record
                for record in result.records
                if overflow_mark(record.get("v")) and number_of(record.get("n")) is not None
            ]
            if numbers and source not in readable:
                readable[source] = numbers
                working_form = working_form or form
    if readable:
        compare_with_limits(ctx, names, readable, working_form)
    else:
        say("  no number could be read, so none is compared with the graph limits")
    ctx.todo.done(WIDE_LABEL)


def describe_wide(records: Sequence[dict[str, Any]]) -> str:
    """Count the kinds of v and n, and the shapes of the texts in n."""
    parts = []
    for column in ("v", "n"):
        kinds = Counter(
            f"runs of {mark}"
            if (mark := overflow_mark(record.get(column)))
            else value_kind(record.get(column)) or "none"
            for record in records
        )
        parts.append(f"{column}: " + ", ".join(f"{n} {kind}" for kind, n in kinds.most_common()))
    shapes = Counter(
        value_shape(r["n"])
        for r in records
        if value_kind(r.get("n")) == "text" and not overflow_mark(r["n"])
    )
    if shapes:
        common = shapes.most_common(SHAPES_PER_TAG)
        parts.append("texts in n: " + ", ".join(f"{n} x '{shape}'" for shape, n in common))
    return "; ".join(parts)


def compare_with_limits(
    ctx: Context, names: list[str], readable: dict[str, list[dict[str, Any]]], form: str
) -> None:
    """Count the numbers above, below and within the graph limits of their tags."""
    where = f"name IN ({name_list(names)})"
    limits: dict[str, tuple[float | None, float | None]] = {}
    for table, prefix in (("all_records", "name->"), ("IP_ANALOGDEF", "")):
        # Read like the values, or a wide limit would be a run of > as well
        high = form.format(f"{prefix}ip_graph_maximum")
        low = form.format(f"{prefix}ip_graph_minimum")
        sql = f"SELECT name, {high} hi, {low} lo FROM {table} WHERE {where}"
        request = ctx.requests.select(sql, len(names) + 1, tags=len(names))
        result = probe(ctx, f"graph limits, {table}", request, "hi")
        limits = {
            tag_key(r.get("name")): (number_of(r.get("lo")), number_of(r.get("hi")))
            for r in result.records
        }
        if any(None not in pair for pair in limits.values()):
            break
    for source, records in readable.items():
        places: dict[str, Counter[str]] = defaultdict(Counter)
        for record in records:
            number = number_of(record["n"])
            low, high = limits.get(tag_key(record.get("name")), (None, None))
            places[overflow_mark(record["v"])][limit_place(number, low, high)] += 1
        for mark, counts in sorted(places.items()):
            shown = ", ".join(f"{counts[place]} {place}" for place in PLACES)
            say(f"    {source}, runs of {mark}: {shown}")


PLACES = ("above the high limit", "below the low limit", "within the limits", "limits not known")


def limit_place(number: float | None, low: float | None, high: float | None) -> str:
    """Return where a number lies; a number on a limit is within the limits."""
    if number is None or low is None or high is None:
        return PLACES[3]
    return PLACES[0] if number > high else PLACES[1] if number < low else PLACES[2]


def describe_keys(records: Iterable[dict[str, Any]]) -> str:
    """Count the kinds of v and k, and whether numbers in v equal k."""
    kinds: dict[str, Counter[str]] = {"v": Counter(), "k": Counter()}
    equal = different = 0
    for record in records:
        found = {column: value_kind(record.get(column)) for column in kinds}
        for column, kind in found.items():
            kinds[column][kind or "none"] += 1
        if all(kind not in (None, "text") for kind in found.values()):
            if float(record["v"]) == float(record["k"]):
                equal += 1
            else:
                different += 1
    parts = [
        f"{column}: " + ", ".join(f"{number} {kind}" for kind, number in counts.most_common())
        for column, counts in kinds.items()
    ]
    return "; ".join(parts) + f"; numbers in v equal to k: {equal}, different: {different}"


def parallel_label(number: int, level: int) -> str:
    return f"round {number}, {level} at once"


def section_parallel(ctx: Context) -> None:
    """Read the same tags one, two and four at a time."""
    tags = ctx.test_tags[: ctx.options.max_parallel]
    steps = plan_parallel(len(tags), ctx.options)
    ctx.todo.plan(parallel_label(*step) for step in steps)
    start, end = ctx.end - timedelta(days=1), ctx.end
    if ctx.day_read is None:
        # "ranges" did not read this day: check it alone before sending reads together
        request = ctx.requests.read("RAW", ctx.test_tags, start, end)
        result = ctx.runner.one(request, tolerate=("slow",))
        say(f"  check, all test tags alone: {result.seconds:.2f} s, {result.note()}")
        ctx.day_read = ctx.runner.slow_reason(result) if ctx.runner.slow(result) else ""
    if ctx.day_read:
        raise SectionStop(f"1 day of RAW is slow already alone: {ctx.day_read}")
    requests = [ctx.requests.read("RAW", [tag], start, end) for tag in tags]
    say(f"  RAW, 1 day, one tag per request, the same {len(tags)} tags at every level")
    widths = (5, 7, 8, 9, 9, 8, 0)
    line(widths, "round", "at once", "total s", "slowest s", "fastest s", "rows", "result")
    for number, level in steps:
        total = 0.0
        results: list[Result] = []
        for group in chunked(requests, level):
            batch = ctx.runner.batch(group)
            total += max(r.started + r.seconds for r in batch) - min(r.started for r in batch)
            results += batch
            if ctx.runner.section_stop or ctx.runner.run_stop:
                break
        seconds = [result.seconds for result in results]
        note = limited(sorted({result.note() for result in results}))
        rows = sum(len(result.records) for result in results)
        line(widths, number, level, total, max(seconds), min(seconds), rows, note)
        if len(results) == len(requests):
            ctx.todo.done(parallel_label(number, level))
    if len(tags) > 1:
        say("  total falls as more run at once: parallel; total stays the same: queued")


RUN: dict[str, Callable[[Context], None]] = {
    "tags": section_tags,
    "ranges": section_ranges,
    "types": section_types,
    "parallel": section_parallel,
}
TITLES = {
    "tags": f"tags per request (history: {TAG_MINUTES} minutes)",
    "ranges": "long ranges",
    "types": "sources of the tag type",
    "parallel": "parallel requests",
}


# --- Main -------------------------------------------------------------------------------


def print_plan(options: Options, n_test_tags: int) -> None:
    """Print the steps of a run without sending anything."""
    say("Dry run: nothing is sent.")
    say(
        f"Caps: {options.max_tags} tags, {options.max_days} days, {options.max_parallel} parallel "
        f"requests, {options.max_rows} rows per request"
    )
    say(
        f"Budget {options.budget:g} s, stop after a request over {options.stop_after:g} s, "
        f"HTTP timeout {HTTP_TIMEOUT:g} s, no retries, {PAUSE:g} s between requests"
    )
    say(f"Test tags (ASPEN_TEST_TAGS): {n_test_tags}{'' if n_test_tags else ' - set them first'}")
    if "tags" in options.sections:
        say(f"\n=== tags: {TITLES['tags']}")
        pattern = "'*'" if options.pattern == "*" else "with the given pattern"
        say(f"  Browse {pattern}, up to {options.max_tags} names")
        for size in dict.fromkeys(size for size, _ in plan_tags(options.max_tags, options)):
            say(f"  {size} tags: {', '.join(READS)} (one request each)")
        say(
            f"  after an IP.21 error of RAW: up to {SEARCH_REQUESTS} smaller requests to find the "
            "tags that cause it, the last ones RAW and AVG without them"
        )
        chunks = " and ".join(map(str, CHUNK_SIZES))
        say(
            f"  {' and '.join(COMPARED_READS)}: the largest size that worked in one request, "
            f"then in chunks of {chunks}"
        )
    if "ranges" in options.sections:
        say(f"\n=== ranges: {TITLES['ranges']}")
        for days in steps_up_to(DAY_STEPS, options.max_days):
            say(f"  RAW, test tags, {days} days")
        say(
            f"  RAW, test tags, the longest range up to {COMPARED_DAYS} days that worked: "
            f"one request, then {PIECE_DAYS}-day pieces"
        )
    if "types" in options.sections:
        say(f"\n=== types: {TITLES['types']}")
        say(
            f"  test tags and up to {TYPE_SAMPLE} names from Browse, "
            f"at most {options.max_tags} together"
        )
        for label in plan_types():
            say(f"  {label}")
    if "parallel" in options.sections:
        say(f"\n=== parallel: {TITLES['parallel']}")
        n_tags = n_test_tags or options.max_parallel
        for number, level in plan_parallel(n_tags, options):
            say(f"  {parallel_label(number, level)}: RAW, 1 day, one test tag per request")
        say("  skipped after an error in an earlier section, or if 1 day of RAW is slow alone")
        if "ranges" not in options.sections:
            say("  first: RAW, 1 day, all test tags, alone, as the check for that")


def rerun_arguments(section: str, options: Options) -> str:
    """Return the arguments that run one section with the limits of this run."""
    arguments = [f"--section {section}"]
    default = Options()
    if options.pattern != default.pattern:
        arguments.append("--pattern (as before)")
    for name in ("budget", "stop_after", "max_tags", "max_days", "max_parallel", "max_rows"):
        value = getattr(options, name)
        if value != getattr(default, name):
            arguments.append(f"--{name.replace('_', '-')} {value:g}")
    return " ".join(arguments)


def run_sections(ctx: Context) -> int:
    """Run the sections and print the summary; return the exit code."""
    options, runner, todo = ctx.options, ctx.runner, ctx.todo
    started = time.monotonic()
    last = options.sections[-1]
    outcomes: dict[str, str] = {}
    code = 0
    try:
        for name in options.sections:
            say(f"\n=== {name}: {TITLES[name]}")
            todo.plan([])
            ctx.notes = []
            reason = ""
            if runner.run_stop:
                reason = f"the run stopped: {runner.run_stop}"
            elif name == "parallel" and runner.had_error:
                reason = "an earlier section stopped on an error"
            if reason:
                say(f"  skipped: {reason}")
                outcomes[name] = f"skipped ({reason})"
                continue
            share = BUDGET_SHARES[name] if len(options.sections) > 1 else 1.0
            if name == last:
                share = 1.0
            runner.begin_section(started + options.budget * share)
            outcomes[name] = "interrupted"
            try:
                RUN[name](ctx)
                reason = runner.run_stop or runner.section_stop
            except (SectionStop, RunStop) as e:
                reason = str(e)
            told = any(note.endswith(reason) for note in ctx.notes)
            outcomes[name] = "; ".join(
                [("stopped" if told else f"stopped ({reason})") if reason else "done", *ctx.notes]
            )
            if reason:
                say(f"  stopped: {reason}")
            todo.skip(list(todo.left), reason or "not reached")
    except KeyboardInterrupt:
        code = 130
        say("\nInterrupted. A query already sent may still be running on the server.")
        todo.skip(list(todo.left), "interrupted")
    say(f"\n{runner.sent} requests in {time.monotonic() - started:.0f} s")
    for name in options.sections:
        say(f"  {name}: {outcomes.get(name, 'not started')}")
    if any(OUT_OF_TIME in outcome for outcome in outcomes.values()) and len(options.sections) > 1:
        say("Steps left out for time are not limits. To give a section the whole budget:")
        for name in (name for name in options.sections if OUT_OF_TIME in outcomes.get(name, "")):
            say(
                f"  uv run python scripts/measure_server_limits.py {rerun_arguments(name, options)}"
            )
    return code


def positive(kind: Callable[[str], float]) -> Callable[[str], Any]:
    def parse(text: str) -> float:
        value = kind(text)
        if not (value > 0 and math.isfinite(value)):
            raise argparse.ArgumentTypeError("must be positive")
        return value

    return parse


def parse_args(argv: Sequence[str] | None = None) -> tuple[Options, bool]:
    parser = argparse.ArgumentParser(description="Measure what an IP.21 server can handle")
    parser.add_argument("--dry-run", action="store_true", help="list the steps, send nothing")
    parser.add_argument("--section", nargs="+", choices=SECTIONS, help="run only these sections")
    parser.add_argument("--pattern", default="*", help="Browse pattern for tag names (default *)")
    parser.add_argument(
        "--budget", type=positive(float), default=180.0, help="seconds for the run (default 180)"
    )
    parser.add_argument(
        "--stop-after",
        type=positive(float),
        default=20.0,
        help=f"stop growing after a request over this many seconds (20, at most {HTTP_TIMEOUT:g})",
    )
    for name, cap in (
        ("tags", MAX_TAGS),
        ("days", MAX_DAYS),
        ("parallel", MAX_PARALLEL),
        ("rows", MAX_ROWS),
    ):
        parser.add_argument(
            f"--max-{name}", type=positive(int), default=cap, help=f"at most {cap}, the default"
        )
    args = parser.parse_args(argv)
    options = Options(
        pattern=args.pattern,
        sections=tuple(s for s in SECTIONS if not args.section or s in args.section),
        budget=args.budget,
        stop_after=args.stop_after,
        max_tags=args.max_tags,
        max_days=args.max_days,
        max_parallel=args.max_parallel,
        max_rows=args.max_rows,
    )
    return options, args.dry_run


def connection_secrets(base_url: str, datasource: str, *others: str | None) -> set[str]:
    """Return every text that must not be printed: addresses, names and credentials."""
    url = urlsplit(base_url)
    secrets = {base_url, datasource, url.netloc, *others}
    secrets |= {unquote(part) for part in (url.username, url.password) if part}
    if url.hostname:
        secrets |= {url.hostname, url.hostname.split(".")[0]}
    for value in list(filter(None, others)):
        secrets |= set(re.split(r"[\\/@]", value))  # DOMAIN\user, user@domain
    return {secret for secret in secrets if secret}


def main() -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        # A character that a redirected output cannot hold must not end the run
        sys.stdout.reconfigure(errors="replace")
    options, dry_run = parse_args()
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    names = [t.strip() for t in os.getenv("ASPEN_TEST_TAGS", "").split(",") if t.strip()]
    test_tags = sendable(names)[: options.max_tags]
    if dry_run:
        print_plan(options, len(test_tags))
        return 0

    base_url = os.getenv("ASPEN_BASE_URL", "").rstrip("/")
    datasource = os.getenv("ASPEN_DATASOURCE", "")
    if not base_url or not datasource or not test_tags:
        say("ERROR: set ASPEN_BASE_URL, ASPEN_DATASOURCE and ASPEN_TEST_TAGS in .env")
        return 1
    username, password = os.getenv("ASPEN_USERNAME"), os.getenv("ASPEN_PASSWORD")
    pattern_parts = [part for part in options.pattern.split("*") if len(part) > 2]
    secrets = connection_secrets(base_url, datasource, username, password)
    masker = Masker([*secrets, *pattern_parts])
    masker.add(test_tags)
    http = httpx.Client(
        auth=(username, password) if username and password else None,
        verify=os.getenv("ASPEN_VERIFY_SSL", "True").lower() == "true",
        timeout=HTTP_TIMEOUT,
    )
    say(
        f"aspy21 {aspy21.__version__}, {len(test_tags)} test tags, budget {options.budget:g} s, "
        f"stop after {options.stop_after:g} s"
    )
    now = server_now(os.getenv("ASPEN_SERVER_TIMEZONE") or None)
    ctx = Context(
        options=options,
        runner=Runner(http, base_url, masker, options),
        requests=Requests(datasource, options.max_rows),
        masker=masker,
        test_tags=test_tags,
        now=now.to_pydatetime().replace(microsecond=0),
    )
    # The client is not closed: after Ctrl+C a request may still be using it
    return run_sections(ctx)


if __name__ == "__main__":
    sys.exit(main())
