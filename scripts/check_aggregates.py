"""Check aggregate reads (AVG) against a live IP.21 server.

Aggregate queries are sent in the same <SQL ...> request as history reads, with a row
limit (m="...") and response="Record". This script checks, read-only:

1. The request returns the same timestamps and values as the older <Sql><Datasource>
   request without a row limit
2. The row limit caps the whole UNION ALL result, rows come back grouped by tag, and
   read(limit=N) still gives every tag N rows and logs the row-limit warning
3. With ASPEN_SERVER_TIMEZONE set: an aggregate without interval over the day of the last
   DST change (23 or 25 hours) is sent with the wall-clock period (24 h), as IP.21 computes
   periods, and returns one value stamped at the end of the range
4. With --batch-tags N: how long reads of N tags take in one query and in chunks of
   --chunk tags (INT and AVG), to decide whether reads should be split into batches
5. The raw responses for "no data" cases, and what the client returns for them: a
   description search that matches nothing, a RAW read of a tag without data in the range
   (--no-data-tag, default the first test tag in 1990), and RAW and AVG reads of a tag that
   does not exist

Reads connection settings from .env in the project root (see .env.example) and uses the
numeric tags in ASPEN_TEST_TAGS that return aggregates in the time range.

Usage:
    python scripts/check_aggregates.py [--hours 2] [--limit 5] [--batch-tags 1000 --chunk 100]
        [--no-data-tag TAG] [--round-tags 50]
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Self

import httpx
import pandas as pd
from dotenv import load_dotenv

from aspy21 import AspenClient, OutputFormat, ReaderType, configure_logging
from aspy21.query_builder import (
    SqlAggregatesQueryBuilder,
    SqlHistoryQueryBuilder,
    SqlSearchQueryBuilder,
    sql_literal,
    sql_timestamp,
)
from aspy21.readers.response_parser import SqlAggregatesResponseParser
from aspy21.retry import send
from aspy21.utils import chunked, server_now, tag_key

load_dotenv(Path(__file__).parent.parent / ".env")
configure_logging(os.getenv("ASPEN_LOG_LEVEL", "ERROR"))

failures: list[str] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


class Warnings(logging.Handler):
    """Collect aspy21 log messages (warnings by default) while a read runs."""

    def __init__(self, level: int = logging.WARNING) -> None:
        super().__init__(level)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())

    def __enter__(self) -> Self:
        logger = logging.getLogger("aspy21")
        self.level_before = logger.level
        logger.setLevel(min(logger.level or self.level, self.level))
        logger.addHandler(self)
        return self

    def __exit__(self, *exc: object) -> None:
        logger = logging.getLogger("aspy21")
        logger.removeHandler(self)
        logger.setLevel(self.level_before)


def post_raw(client: AspenClient, xml: str) -> httpx.Response:
    """Send a request to the SQL endpoint as the client does (retries, auth)."""
    return send(
        client._client,
        "POST",
        f"{client.base_url}/SQL",
        retries=client.retries,
        auth=client._call_auth()[0],
        content=xml,
        headers={"Content-Type": "text/xml"},
    )


def post(client: AspenClient, xml: str) -> object:
    """Send a raw request to the SQL endpoint; return the parsed body ([] if empty)."""
    response = post_raw(client, xml)
    return response.json() if response.content else []


def old_request(tags: list[str], start: str, end: str, datasource: str, period: int) -> str:
    """The aggregates request sent before the row limit was added (no m=, default format)."""
    sql = " UNION ALL ".join(
        f"SELECT ts, name, avg FROM aggregates WHERE name = {sql_literal(tag)} "
        f"AND ts BETWEEN {sql_literal(sql_timestamp(start))} "
        f"AND {sql_literal(sql_timestamp(end))} AND period = {period}"
        for tag in tags
    )
    root = ET.Element("Sql")
    root.text = sql
    ET.SubElement(root, "Datasource").text = datasource
    return ET.tostring(root, encoding="unicode")


def frames_by_tag(response: object, tags: list[str]) -> dict[str, pd.DataFrame]:
    frames, _ = SqlAggregatesResponseParser().parse(response, tags, "avg", max_rows=0)
    return {frame.columns[0]: frame for frame in frames}


def wall_clock(index: pd.Index) -> list[pd.Timestamp]:
    """Server local wall-clock times, whether labelled UTC, localized or naive."""
    times = pd.DatetimeIndex(index)
    return list(times.tz_localize(None) if times.tz is not None else times)


def numeric_values(values: pd.Series) -> pd.Series:
    """The numeric values of a column; the server may return padded text like "    52.8"."""
    if not pd.api.types.is_numeric_dtype(values):
        values = values.astype("string").str.strip()
    return pd.to_numeric(values, errors="coerce").dropna().astype(float)


def avg(client: AspenClient, tags: list[str], start: str, end: str, **kwargs) -> pd.DataFrame:
    return client.read(
        tags,
        start=start,
        end=end,
        read_type=ReaderType.AVG,
        output=OutputFormat.DATAFRAME,
        **kwargs,
    )


def check_same_as_old_request(client, tags, start, end, interval) -> None:
    print(f"\n=== 1. New request vs old <Sql> request (AVG, interval={interval}s)")
    old_xml = old_request(tags, start, end, client.datasource, interval * 10)
    old = frames_by_tag(post(client, old_xml), tags)
    new = avg(client, tags, start, end, interval=interval)
    for tag in tags:
        before = old.get(tag)
        after = new[tag].dropna() if tag in new.columns else None
        n_before = 0 if before is None else len(before)
        n_after = 0 if after is None else len(after)
        same = (
            before is not None
            and after is not None
            and n_before == n_after
            and wall_clock(before.index) == wall_clock(after.index)
            and list(before[tag]) == list(after)
        )
        check(f"{tag}: same rows and values", same, f"{n_before} old, {n_after} new")


def check_row_limit(client, tags, start, end, limit) -> None:
    print(f"\n=== 2. Row limit {limit} (AVG, interval=60s)")

    def query(max_rows: int) -> object:
        xml = SqlAggregatesQueryBuilder().build(
            tags=tags[:2],
            start=start,
            end=end,
            datasource=client.datasource,
            read_type=ReaderType.AVG,
            interval=60,
            max_rows=max_rows,
        )
        return post(client, xml)

    rows = query(limit)
    n_rows = len(rows) if isinstance(rows, list) else f"not a list: {type(rows).__name__}"
    check(f'm="{limit}" caps the whole result of 2 tags', n_rows == limit, f"{n_rows} rows")

    rows = query(1_000_000)  # m="0" meaning "no limit" is not verified
    if isinstance(rows, list):
        names = [row.get("name") for row in rows if isinstance(row, dict)]
        order = [name for i, name in enumerate(names) if i == 0 or names[i - 1] != name]
        print(f"  [INFO] {len(rows)} rows, tags in result order: {order}")
        # The server returns names in its own case: compare as IP.21 does
        check(
            "rows grouped by tag in query order",
            [tag_key(name) for name in order] == [tag_key(tag) for tag in tags[:2]],
            order,
        )
    else:
        check("result is a list of records", False, type(rows).__name__)

    with Warnings() as warnings:
        df = avg(client, tags[:2], start, end, interval=60, limit=limit)
    got = {tag: int(df[tag].count()) if tag in df.columns else 0 for tag in tags[:2]}
    check(f"read(limit={limit}) gives every tag {limit} rows", set(got.values()) == {limit}, got)
    limit_warnings = [m for m in warnings.messages if "the row limit" in m]
    check("row-limit warning per tag", len(limit_warnings) == 2, limit_warnings)


def last_dst_change(tz: str, fall_back: bool = False) -> pd.Timestamp | None:
    """Return the local midnight starting the most recent day with a UTC offset change.

    With fall_back, only a day on which clocks went back (the offset decreased).
    """
    day = pd.Timestamp.now(tz=tz).normalize()
    for _ in range(400):
        next_day = (day.tz_localize(None) + pd.Timedelta(days=1)).tz_localize(tz)
        before, after = day.utcoffset(), next_day.utcoffset()
        changed = before != after if not fall_back else before > after  # type: ignore[operator]
        if changed and next_day < pd.Timestamp.now(tz=tz):
            return day
        day = (day.tz_localize(None) - pd.Timedelta(days=1)).tz_localize(tz)
    return None


def check_dst_period(client, tags, tz) -> None:
    print("\n=== 3. Aggregate without interval over a DST change")
    if not tz:
        print("  [SKIP] set ASPEN_SERVER_TIMEZONE to run this check")
        return
    day = last_dst_change(tz)
    if day is None:
        print(f"  [SKIP] no DST change in the last 400 days in {tz}")
        return
    start = day.tz_localize(None)
    end = start + pd.Timedelta(days=1)
    hours = (end.tz_localize(tz) - day).total_seconds() / 3600
    print(f"  [INFO] {start:%Y-%m-%d} in {tz} has {hours:g} hours")
    sql = SqlAggregatesQueryBuilder().build(
        tags=tags[:1],
        start=start.isoformat(),
        end=end.isoformat(),
        datasource=client.datasource,
        read_type=ReaderType.AVG,
        server_timezone=tz,
    )
    wall = int((end - start).total_seconds())
    check(f"period sent is the wall-clock {wall} s", f"period = {wall * 10}" in sql)
    for tag in tags[:2]:
        df = avg(client, [tag], start.isoformat(), end.isoformat())
        stamps = [str(t) for t in df.index]
        print(f"  [INFO] {tag}: {len(df)} row(s) at {stamps}")
        ok = len(df) == 1 and df.index[0].tz_localize(None) == end
        check(f"{tag}: one value stamped at {end}", ok)

        # The elapsed period (23 or 25 h): for comparison only, IP.21 returned no rows live
        elapsed = int((end.tz_localize(tz) - day).total_seconds())
        elapsed_xml = old_request(
            [tag], start.isoformat(), end.isoformat(), client.datasource, elapsed * 10
        )
        rows = frames_by_tag(post(client, elapsed_xml), [tag]).get(tag)
        elapsed_stamps = [] if rows is None else [str(t) for t in rows.index]
        print(f"  [INFO] {tag} with the elapsed period ({elapsed} s): {elapsed_stamps}")

    probe_repeated_hour(client, tags[0], tz)


def probe_repeated_hour(client, tag: str, tz: str) -> None:
    """Show how IP.21 reads a query end time in the hour repeated when clocks go back.

    Information only: reads AVG from local midnight to the middle of the repeated hour
    with a period matching the first occurrence and one matching the second, and compares
    the values with plain means of RAW values up to each occurrence (IP.21 weights
    averages by time, so they are close rather than equal).
    """
    day = last_dst_change(tz, fall_back=True)
    if day is None:
        print(f"  [SKIP] no fall-back change in the last 400 days in {tz}")
        return
    # The first instant with the later (smaller) offset: wall times from there repeat
    instant = day
    while instant.utcoffset() == day.utcoffset():
        instant += pd.Timedelta(minutes=15)
    repeat = day.utcoffset() - instant.utcoffset()  # type: ignore[operator]
    end_wall = instant.tz_localize(None) + repeat / 2  # middle of the repeated hour
    start_wall = day.tz_localize(None)
    first = end_wall.tz_localize(tz, ambiguous=True)
    second = end_wall.tz_localize(tz, ambiguous=False)
    print(f"  [INFO] Repeated-hour probe ({tag}): range {start_wall} to {end_wall}")
    for label, end_aware in (("first", first), ("second", second)):
        period = int((end_aware - day).total_seconds())
        df = avg(client, [tag], start_wall.isoformat(), end_wall.isoformat(), interval=period)
        rows = [f"{t} = {v}" for t, v in df[tag].items()] if tag in df.columns else []
        print(f"  [INFO]   AVG with the {label} occurrence's period ({period} s): {rows}")

    raw = client.read(
        [tag],
        start=start_wall.isoformat(),
        end=(end_wall + repeat).isoformat(),
        read_type=ReaderType.RAW,
        output=OutputFormat.DATAFRAME,
    )
    if tag in raw.columns and isinstance(raw.index, pd.DatetimeIndex) and raw.index.tz:
        for label, end_aware in (("first", first), ("second", second)):
            values = numeric_values(raw[tag][raw.index <= end_aware])
            if values.empty:
                print(f"  [INFO]   RAW up to the {label} occurrence: no numeric values")
                continue
            print(
                f"  [INFO]   RAW mean up to the {label} occurrence: "
                f"{float(values.mean())} ({len(values)} values)"
            )
    print(
        "  [INFO]   The AVG that returns one value close to a RAW mean shows which "
        "occurrence IP.21 used for the end time"
    )


def timed(fn) -> tuple[float, object, str]:
    started = time.perf_counter()
    try:
        result = fn()
        error = ""
    except Exception as e:
        result, error = None, f"{type(e).__name__}: {e}"[:200]
    return time.perf_counter() - started, result, error


def measure_batches(client, n_tags, chunk, hours) -> None:
    print(f"\n=== 4. Batching: {n_tags} tags in one query vs chunks of {chunk}")
    tags = client.search("*", limit=n_tags)
    print(f"  [INFO] {len(tags)} tags from search('*')")
    if not tags:
        return
    end = server_now(client.server_timezone).replace(microsecond=0)
    start = end - pd.Timedelta(hours=hours)
    span = {"start": start.isoformat(), "end": end.isoformat(), "interval": 600}

    for read_type in (ReaderType.INT, ReaderType.AVG):

        def read(batch: list[str], read_type: ReaderType = read_type):
            return client.read(batch, read_type=read_type, output=OutputFormat.DATAFRAME, **span)

        seconds, df, error = timed(lambda: read(tags))
        rows = 0 if df is None else int(df.count().sum())
        print(
            f"  [INFO] {read_type}: one query, {len(tags)} tags, m={100_000 * len(tags)}: "
            f"{seconds:.1f} s, {rows} values {error}"
        )
        total, values, errors = 0.0, 0, []
        for batch in chunked(tags, chunk):
            seconds, df, error = timed(lambda batch=batch: read(batch))
            total += seconds
            values += 0 if df is None else int(df.count().sum())
            if error:
                errors.append(error)
        print(
            f"  [INFO] {read_type}: chunks of {chunk}: {total:.1f} s, {values} values"
            + (f", errors: {errors[:3]}" if errors else "")
        )


NO_SUCH_TAG = "ASPY21_NO_SUCH_TAG_7F3C"


def raw_shape(client: AspenClient, xml: str) -> str:
    """Describe a raw SQL response: status, content-length and the start of the body."""
    response = post_raw(client, xml)
    length = response.headers.get("content-length", "?")
    return f"HTTP {response.status_code}, content-length {length}, body {response.text[:300]!r}"


def client_result(fn, as_repr: bool = True) -> str:
    try:
        result = fn()
        return (repr(result) if as_repr else str(result))[:400]
    except Exception as e:
        return f"{type(e).__name__}: {e}"[:200]


def probe_no_data_shapes(client: AspenClient, no_data_tag: str) -> None:
    print("\n=== 5. Response shapes of no-data cases (record them in the PR)")
    datasource = client.datasource or ""
    old = ("1990-01-01 00:00:00", "1990-01-01 01:00:00")
    end = server_now(client.server_timezone).replace(microsecond=0)
    recent = ((end - pd.Timedelta(hours=1)).isoformat(), end.isoformat())
    description = "aspy21 no such description 7f3c"

    def history(tag: str, span: tuple[str, str]) -> str:
        return SqlHistoryQueryBuilder().build(
            [tag], span[0], span[1], datasource, ReaderType.RAW, max_rows=10
        )

    def aggregates(tag: str, span: tuple[str, str]) -> str:
        return SqlAggregatesQueryBuilder().build(
            [tag], span[0], span[1], datasource, ReaderType.AVG, interval=600, max_rows=10
        )

    probes = {
        "description search, no match": (
            SqlSearchQueryBuilder().build(datasource=datasource, description=description),
            lambda: client.search(description=description, limit=5),
        ),
        f"RAW read, {no_data_tag} in 1990 (no data in range)": (
            history(no_data_tag, old),
            lambda: client.read([no_data_tag], start=old[0], end=old[1], read_type=ReaderType.RAW),
        ),
        f"RAW read, {NO_SUCH_TAG} (no such tag)": (
            history(NO_SUCH_TAG, recent),
            lambda: client.read(
                [NO_SUCH_TAG], start=recent[0], end=recent[1], read_type=ReaderType.RAW
            ),
        ),
        f"AVG read, {NO_SUCH_TAG} (no such tag)": (
            aggregates(NO_SUCH_TAG, recent),
            lambda: client.read(
                [NO_SUCH_TAG],
                start=recent[0],
                end=recent[1],
                interval=600,
                read_type=ReaderType.AVG,
            ),
        ),
    }
    for name, (xml, read) in probes.items():
        print(f"  [INFO] {name}")
        raw = client_result(lambda xml=xml: raw_shape(client, xml), as_repr=False)
        print(f"         raw:    {raw}")
        print(f"         client: {client_result(read)}")


class RequestLog:
    """Record the row limit (m) of each SQL request a client sends."""

    def __init__(self, client: AspenClient) -> None:
        self.hooks = client._client.event_hooks["request"]
        self.limits: list[str] = []
        self.definitions = 0

    def __call__(self, request: httpx.Request) -> None:
        if request.url.path.endswith("/SQL"):
            root = ET.fromstring(request.content.decode())
            if root.get("g") == "aspy21_definitions":
                self.definitions += 1  # asks for tag types, not for data
                return
            self.limits.append(root.get("m", "none"))

    def __enter__(self) -> Self:
        self.hooks.append(self)
        return self

    def __exit__(self, *exc: object) -> None:
        self.hooks.remove(self)


def tags_with_values(client: AspenClient, tags: list[str], wanted: int, end) -> list[str]:
    """Up to `wanted` tags with a value in the 30 minutes before end, one read per tag."""
    start = (end - pd.Timedelta(minutes=30)).isoformat()
    found: list[str] = []
    for tag in tags:
        if len(found) >= wanted:
            break
        try:
            df = client.read([tag], start=start, end=end.isoformat(), output=OutputFormat.DATAFRAME)
        except Exception as e:
            print(f"  [INFO] read of {tag} failed, tag dropped: {type(e).__name__}: {e}")
            continue
        if tag in df.columns and df[tag].notna().any():
            found.append(tag)
    return found


def check_re_read_rounds(client: AspenClient, test_tag: str, n_tags: int, hours: float) -> None:
    limit = 10
    print(f"\n=== 6. Re-reads after a shared row limit: {n_tags} tags, limit={limit}")
    end = server_now(client.server_timezone).replace(microsecond=0)
    span = {"start": (end - pd.Timedelta(hours=hours)).isoformat(), "end": end.isoformat()}
    # Tags like the test tags; system records ('#...', names with spaces) have no history
    pattern = test_tag[:3] + "*"
    candidates = [
        t
        for t in client.search(pattern, limit=max(50, n_tags * 5))
        if not t.startswith("#") and " " not in t
    ]
    tags = tags_with_values(client, candidates[: min(n_tags * 3, 60)], n_tags, end)
    print(f"  [INFO] {len(tags)} tags with values in the range, from search({pattern!r})")
    if len(tags) < 2:
        print(f"  [SKIP] search({pattern!r}) gave {len(tags)} tag(s) with values")
        return
    sample = tags[:: max(1, len(tags) // 5)][:5]

    for read_type, extra in ((ReaderType.RAW, {}), (ReaderType.AVG, {"interval": 60})):

        def read(batch: list[str], read_type=read_type, extra=extra) -> pd.DataFrame:
            return client.read(
                batch,
                read_type=read_type,
                limit=limit,
                output=OutputFormat.DATAFRAME,
                **span,
                **extra,
            )

        with RequestLog(client) as log, Warnings(logging.DEBUG) as messages:
            started = time.perf_counter()
            df = read(tags)
            seconds = time.perf_counter() - started
        got = {tag: int(df[tag].count()) if tag in df.columns else 0 for tag in tags}
        print(
            f"  [INFO] {read_type}: {len(tags)} tags, {len(log.limits)} request(s), "
            f"{seconds:.1f} s, {sum(got.values())} values"
        )
        print(f"  [INFO] m per request: {log.limits}")
        if log.definitions:
            print(f"  [INFO] {log.definitions} more request(s) for tag definitions")
        paths = [m for m in messages.messages if m.startswith("Re-read:")]
        print(f"  [INFO] path: {paths or ['one query (limit not reached)']}")
        for tag in sample:
            alone = read([tag])
            expected = int(alone[tag].count()) if tag in alone.columns else 0
            check(
                f"{read_type} {tag}: same rows as read alone",
                got[tag] == expected,
                f"{got[tag]} vs {expected}",
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Check aggregate reads against IP.21")
    parser.add_argument("--hours", type=float, default=2.0, help="time range (default 2)")
    parser.add_argument("--limit", type=int, default=5, help="rows per tag (default 5)")
    parser.add_argument("--batch-tags", type=int, default=0, help="tags for section 4 (off)")
    parser.add_argument("--chunk", type=int, default=100, help="chunk size for section 4")
    parser.add_argument("--no-data-tag", help="tag without data in 1990 (default: first tag)")
    parser.add_argument("--round-tags", type=int, default=50, help="tags for section 6")
    args = parser.parse_args()

    base_url = os.getenv("ASPEN_BASE_URL")
    datasource = os.getenv("ASPEN_DATASOURCE")
    tags = [t.strip() for t in os.getenv("ASPEN_TEST_TAGS", "").split(",") if t.strip()]
    if not base_url or not datasource or not tags:
        print("ERROR: set ASPEN_BASE_URL, ASPEN_DATASOURCE and ASPEN_TEST_TAGS in .env")
        sys.exit(1)
    tz = os.getenv("ASPEN_SERVER_TIMEZONE") or None
    username, password = os.getenv("ASPEN_USERNAME"), os.getenv("ASPEN_PASSWORD")

    with AspenClient(
        base_url,
        datasource=datasource,
        auth=(username, password) if username and password else None,
        server_timezone=tz,
        verify_ssl=os.getenv("ASPEN_VERIFY_SSL", "True").lower() == "true",
    ) as client:
        end = server_now(tz).replace(microsecond=0)
        start = end - pd.Timedelta(hours=args.hours)
        span = (start.isoformat(), end.isoformat())
        print(f"Server: {base_url} ({datasource}), time zone {tz}")
        print(f"Range: {start} to {end}")

        reference = avg(client, tags, *span, interval=60)
        numeric = [tag for tag in tags if tag in reference.columns]
        for tag in tags:
            n = int(reference[tag].count()) if tag in reference.columns else 0
            print(f"  [INFO] {tag}: {n} AVG values at interval=60s")
        if len(numeric) < 2:
            print("\nNeed 2 tags in ASPEN_TEST_TAGS that return aggregates (numeric tags).")
            sys.exit(1)

        check_same_as_old_request(client, numeric, *span, interval=600)
        check_row_limit(client, numeric, *span, args.limit)
        check_dst_period(client, numeric, tz)
        probe_no_data_shapes(client, args.no_data_tag or tags[0])
        check_re_read_rounds(client, tags[0], args.round_tags, args.hours)
        if args.batch_tags:
            measure_batches(client, args.batch_tags, args.chunk, args.hours)

    print(f"\n{'All checks passed' if not failures else f'{len(failures)} check(s) failed'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
