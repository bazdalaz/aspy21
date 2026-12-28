"""Smoke test against a real IP.21 server: escaping, SQL errors, time zones and retries.

Reads connection settings from .env in the project root, the same way as
examples/basic_usage.py (see .env.example). The first tag in ASPEN_TEST_TAGS
is used for most checks; history and averages are read from the first tag that has any, so one
of the tags should be numeric (e.g. ASPEN_TEST_TAGS=VALVE_1.PV,TAG5.PV).

The retry checks put a transport in front of the server that fails the first requests
(HTTP 503 or a connection error) before forwarding the rest, so the server only ever
receives the same read-only requests as the other checks.

Exits with 1 if a check failed.

Usage:
    pip install ".[examples]"
    python scripts/smoke_test.py
"""

import json
import logging
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import httpx
from live_checks import (
    Report,
    Settings,
    describe_error,
    load_settings,
    outline,
    raw_sql,
    short_path,
)

import aspy21
from aspy21 import (
    AspenClient,
    AspenSqlError,
    ReaderType,
    query_builder,
    utils,
)
from aspy21.errors import raise_for_sql_error

# Fail fast if an older aspy21 (e.g. from PyPI) is installed instead of this checkout
if (
    not hasattr(query_builder, "sql_literal")
    or not hasattr(utils, "server_now")
    or not hasattr(aspy21, "retry")
):
    print(f"ERROR: aspy21 {aspy21.__version__} at {aspy21.__file__}")
    print("does not include the escaping, timezone and retry changes.")
    print("Install this checkout with: pip install -e .")
    sys.exit(1)


class Smoke:
    """The settings of the run, the tags and the time range of the reads."""

    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.tag = settings.tags[0]
        # Server local time, as IP.21 interprets query timestamps
        now = utils.server_now(settings.server_timezone).to_pydatetime()
        self.end = now - timedelta(hours=1)
        self.start = self.end - timedelta(hours=1)
        self.span = {"start": self.start.isoformat(), "end": self.end.isoformat()}


def round_trip(client: AspenClient, tag: str, value: str) -> str:
    """Select an escaped literal; the server must return exactly the original value."""
    literal = query_builder.sql_literal(value)
    sql = f"Select name, {literal} q from all_records where name = {query_builder.sql_literal(tag)}"
    text = raw_sql(client, sql).text
    records = json.loads(text) if text.startswith("[") else []
    if not records or records[0].get("q") != value:
        raise AssertionError(f"{literal} did not come back as {value!r}. Reply: {outline(text)}")
    return f"{literal} came back as {value!r}"


# Read-only injection payload: if it escaped the literal, it would match every record
INJECTION = "zzz_no_such_text' or name like '%"


def injection_control(client: AspenClient) -> str:
    """Send the payload UNESCAPED (as aspy21 0.0.4 did) to show it would return rows."""
    sql = f"Select name from all_records where name->ip_description like '%{INJECTION}%'"
    text = raw_sql(client, sql).text
    if '"name"' not in text:
        raise AssertionError(f"No rows, the control is invalid. Reply: {outline(text)}")
    return "rows returned"


def sql_error_detected(client: AspenClient, mode: str) -> str:
    """Send invalid SQL; aspy21 must recognize the server's error response."""
    text = raw_sql(client, "Select name from all_records where name = 'O'Brien'", mode).text
    try:
        raise_for_sql_error(json.loads(text))
    except AspenSqlError as e:
        return f"{describe_error(e)} | reply: {outline(text)}"
    raise AssertionError(f"Error response not recognized. Reply: {outline(text)}")


def rows_or_outline(text: str, redact: Callable[[str], str]) -> str:
    """The rows of the test tag as the server sent them; only the structure of other replies.

    Raises:
        AspenSqlError: If the reply reports an error
    """
    try:
        payload = json.loads(text)
    except ValueError:
        return outline(text)
    raise_for_sql_error(payload)
    # Without secrets before it is cut, or a part of one could stay
    return redact(text)[:400] if isinstance(payload, list) and payload else outline(text)


def timezone_diagnostics(r: Report, ctx: Smoke, client: AspenClient) -> None:
    """Print raw server timestamps next to this machine's clock (read-only, never fails)."""
    now = datetime.now().astimezone()
    r.emit("Timezone diagnostics")
    r.emit(f"  local now: {now.isoformat()} ({now.tzname()})")
    r.emit(f"  utc now:   {now.astimezone(UTC).isoformat()}")
    w_start = query_builder.sql_timestamp(str(ctx.start))
    w_end = query_builder.sql_timestamp(str(ctx.start + timedelta(minutes=10)))
    window = f"ts between '{w_start}' and '{w_end}'"
    name = query_builder.sql_literal(ctx.tag)
    queries = {
        "history ts": f"Select ts, name, value from history(80) where name={name} "
        f"and {window} and request=1 and period=3000",
        "input time": f"Select name, name->ip_input_time t, name->ip_input_value v "
        f"from all_records where name={name}",
        "db time": f"Select name, getdbtime t from all_records where name={name}",
    }
    r.emit(f"  requested window: {w_start} to {w_end} (sent as local time)")
    for label, sql in queries.items():
        try:
            text = raw_sql(client, sql).text
            r.emit(f"  {label}: {rows_or_outline(text, r.redact)}")
        except Exception as e:
            r.emit(f"  {label}: {describe_error(e)}")
    r.emit()


class FlakyTransport(httpx.BaseTransport):
    """Fail the first `fail` requests, then forward the rest to the real server."""

    def __init__(self, fail: int, error: str, verify_ssl: bool) -> None:
        self.fail = fail
        self.error = error
        self.attempts = 0  # requests aspy21 sent, failed or forwarded
        self.forwarded = 0  # requests that reached the server, without the next ones
        self.definitions = 0  # requests for the definition of the tag that reached it
        self.real = httpx.HTTPTransport(verify=verify_ssl)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.attempts += 1
        if self.attempts <= self.fail:
            if self.error == "connect":
                raise httpx.ConnectError("injected by smoke test", request=request)
            return httpx.Response(503, request=request)
        if b'g="aspy21_definitions"' in request.content:
            self.definitions += 1
        else:
            self.forwarded += 1
        return self.real.handle_request(request)


class RetryLog(logging.Handler):
    """Collect aspy21 retry warnings, whatever ASPEN_LOG_LEVEL is set to."""

    def __enter__(self) -> list[str]:
        self.messages: list[str] = []
        self.logger = logging.getLogger("aspy21.retry")
        self.old_level = self.logger.level
        self.logger.setLevel(logging.WARNING)
        self.logger.addHandler(self)
        return self.messages

    def __exit__(self, *exc: object) -> None:
        self.logger.removeHandler(self)
        self.logger.setLevel(self.old_level)

    def emit(self, record: logging.LogRecord) -> None:
        # Only retries: a rejected request for the tag definition logs a warning as well
        if record.getMessage().startswith("Request failed"):
            self.messages.append(record.getMessage())


@contextmanager
def flaky_client(ctx: Smoke, transport: httpx.BaseTransport, **kwargs) -> Iterator[AspenClient]:
    """Yield a client on `transport`; the httpx client is closed too (AspenClient keeps it)."""
    with (
        httpx.Client(transport=transport, auth=ctx.s.auth, timeout=ctx.s.timeout) as http,
        ctx.s.client(http_client=http, auth=None, **kwargs) as client,
    ):
        yield client


def retry_recovers(ctx: Smoke, fail: int, error: str, operation: str) -> str:
    """Fail `fail` requests, then expect real data after exactly `fail` retries."""
    transport = FlakyTransport(fail, error, ctx.s.verify_ssl)
    # A read also asks for the definition of the tag, which this new client does not know
    expected = 0 if operation == "search" else 1
    with RetryLog() as warnings, flaky_client(ctx, transport) as client:
        if operation == "search":
            result = client.search(tag=ctx.tag[:3] + "*", limit=5)
        else:
            result = client.read([ctx.tag])
    if not result:
        raise AssertionError("No data after retries")
    if len(warnings) != fail or transport.forwarded != 1 or transport.definitions != expected:
        raise AssertionError(
            f"Expected {fail} retries, 1 request to the server and {expected} for definitions, got "
            f"{len(warnings)}, {transport.forwarded} and {transport.definitions}: {warnings}"
        )
    return f"{warnings} -> {len(result)} result(s)"


def retry_gives_up(ctx: Smoke, fail: int, retries: int) -> str:
    """Fail every attempt; expect the 503 to be raised after `retries` retries."""
    transport = FlakyTransport(fail, "503", ctx.s.verify_ssl)
    with RetryLog() as warnings, flaky_client(ctx, transport, retries=retries) as client:
        try:
            client.read([ctx.tag])
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 503:
                raise
        else:
            raise AssertionError("Read succeeded although every attempt failed")
    if transport.attempts != retries + 1 or len(warnings) != retries or transport.forwarded:
        raise AssertionError(
            f"Expected {retries + 1} attempts and none forwarded, got {transport.attempts} "
            f"attempts, {transport.forwarded} forwarded: {warnings}"
        )
    return f"HTTPStatusError 503 after {transport.attempts} attempt(s): {warnings}"


def retry_unreachable(ctx: Smoke) -> str:
    """A refused connection on this machine: retried, then ConnectError (no server contact)."""
    began = time.monotonic()
    with (
        RetryLog() as warnings,
        httpx.Client(timeout=5) as http,
        AspenClient(
            "http://127.0.0.1:1/ProcessData", datasource=ctx.s.datasource, http_client=http
        ) as client,
    ):
        try:
            client.read([ctx.tag])
        except httpx.ConnectError:
            pass
        else:
            raise AssertionError("Read succeeded against a closed port")
    elapsed = time.monotonic() - began
    if len(warnings) != 2 or elapsed < 1.5:
        raise AssertionError(f"Expected 2 retries over >=1.5s, got {warnings} in {elapsed:.1f}s")
    return f"ConnectError after {elapsed:.1f}s: {warnings}"


def expect_empty(result: list) -> str:
    if result:
        raise AssertionError(f"Injection returned data: {len(result)} result(s)")
    return "no results"


def first_with_data(tags: list[str], read: Callable[[str], list]) -> tuple[str, list] | None:
    """The first test tag that returns data, with the data; an error of a read is not caught."""
    for tag in tags:
        if result := read(tag):
            return tag, result
    return None


def check_history(r: Report, ctx: Smoke, c: AspenClient) -> None:
    name = "history read (INT)"
    with r.guard(name):
        found = first_with_data(ctx.s.tags, lambda tag: c.read([tag], interval=600, **ctx.span))
        r.check(name, found is not None, found[1][:3] if found else "no test tag has data")


def check_averages(r: Report, ctx: Smoke, c: AspenClient) -> None:
    name = "aggregate read (AVG)"
    avg = {**ctx.span, "read_type": ReaderType.AVG}
    with r.guard(name):
        found = first_with_data(ctx.s.tags, lambda tag: c.read([tag], **avg))
        if found is None:
            r.skip(name, "no test tag returned AVG values; add a numeric tag to ASPEN_TEST_TAGS")
            return
        tag, result = found
        r.check(name, True, result)
        name = "aggregate read (AVG, 10 min interval)"
        with r.guard(name):
            r.check(name, True, expect_data(c.read([tag], interval=600, **avg)))


def expect_data(result: list) -> list:
    if not result:
        raise AssertionError("No data returned")
    return result


def expect_tag(result: list, tag: str) -> str:
    if tag.lower() not in [str(name).lower() for name in result]:
        raise AssertionError(f"{len(result)} result(s), without {tag}")
    return f"{len(result)} result(s), with {tag}"


def accepted(result: list) -> str:
    """For a search that may find nothing: only an error fails it."""
    return f"{len(result)} result(s)"


def run_checks(r: Report, ctx: Smoke, c: AspenClient) -> None:
    tag, span = ctx.tag, ctx.span
    checks: dict[str, Callable[[], object]] = {
        "escaped quote round-trip (escaping)": lambda: round_trip(c, tag, "O'Brien"),
        "backslash-quote round-trip (escaping)": lambda: round_trip(c, tag, "x\\'y\\"),
        "unescaped payload returns rows (injection control)": lambda: injection_control(c),
        "payload via search description (injection)": lambda: expect_empty(
            c.search(description=INJECTION, limit=5)
        ),
        "payload via search tag pattern (injection)": lambda: expect_empty(
            c.search(tag=INJECTION, description="a", limit=5)
        ),
        "payload via snapshot read (injection)": lambda: expect_empty(c.read([INJECTION])),
        "payload via history read (injection)": lambda: expect_empty(
            c.read([INJECTION], interval=600, **span)
        ),
        "SQL error detected, Record format (errors)": lambda: sql_error_detected(c, "Record"),
        "SQL error detected, Original format (errors)": lambda: sql_error_detected(c, "Original"),
        "browse search": lambda: expect_tag(c.search(tag=tag[:-1] + "*", limit=10_000), tag),
        "description search": lambda: accepted(c.search(description="temp", limit=5)),
        "quote in description (escaping)": lambda: accepted(
            c.search(description="O'Brien", limit=5)
        ),
        "quote in tag pattern (escaping)": lambda: accepted(
            c.search(tag="X'*", description="temp", limit=5)
        ),
        "snapshot read": lambda: expect_data(c.read([tag])),
        "2 x 503, then data (retries)": lambda: retry_recovers(ctx, 2, "503", "read"),
        "connection error, then data (retries)": lambda: retry_recovers(ctx, 1, "connect", "read"),
        "503 on browse search, then data (retries)": lambda: retry_recovers(
            ctx, 1, "503", "search"
        ),
        "503 on every attempt, gives up after 3 (retries)": lambda: retry_gives_up(ctx, 3, 2),
        "retries=0 fails on first 503 (retries)": lambda: retry_gives_up(ctx, 1, 0),
        "closed local port, retried then ConnectError (retries)": lambda: retry_unreachable(ctx),
    }
    check_history(r, ctx, c)
    check_averages(r, ctx, c)
    for name, fn in checks.items():
        try:
            r.check(name, True, fn())
        except Exception as e:
            r.check(name, False, describe_error(e))


def main() -> int:
    settings = load_settings()
    if isinstance(settings, str):
        print(f"ERROR: {settings}")
        return 1
    if settings.auth is None:
        print("ERROR: this script needs ASPEN_USERNAME and ASPEN_PASSWORD")
        return 1
    r = Report(settings)
    r.start_logging()  # level from ASPEN_LOG_LEVEL
    ctx = Smoke(settings)
    r.emit(f"aspy21 {aspy21.__version__} from {short_path(aspy21.__file__)}")
    r.emit(f"Server host: {settings.host}")
    r.emit(f"Tag: {ctx.tag}")
    zone = settings.server_timezone or "not set, naive"
    r.emit(f"Server timezone (ASPEN_SERVER_TIMEZONE): {zone}\n")

    with r.run(), settings.client() as client:
        timezone_diagnostics(r, ctx, client)
        run_checks(r, ctx, client)
    return r.finish()


if __name__ == "__main__":
    sys.exit(main())
