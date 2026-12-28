"""Check how a live IP.21 server applies row limits and intervals to RAW reads.

read(tags, limit=N) promises up to N rows per tag. IP.21 applies a query's row limit to
the whole result and returns it grouped by tag, so the client re-reads tags that a
multi-tag query cut short. This script checks that every tag gets its N rows, and whether
the server ignores the period the client sends when a RAW read has an interval.

Reads connection settings from .env in the project root (see .env.example) and uses the
tags in ASPEN_TEST_TAGS that have more than --limit values in the time range: the last hour,
or the last 6 or 24 hours if fewer than two tags have enough values, unless --hours is given.

Usage:
    python scripts/check_row_limits.py [--hours HOURS] [--limit 10]
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import timedelta

from live_checks import Report, load_settings

from aspy21 import AspenClient, IncludeFields, OutputFormat, ReaderType
from aspy21.utils import server_now

# Time ranges tried until two tags have enough values, in hours
HOURS = (1.0, 6.0, 24.0)


def counts(
    client: AspenClient,
    tags: list[str],
    span: tuple[str, str],
    limit: int = 100_000,
    interval: int | None = None,
) -> dict[str, int]:
    """Read RAW data and return the number of rows per tag.

    The limit counts rows, and a row can hold a missing value, such as a run of ? or >: such
    a row still has a status.
    """
    df = client.read(
        tags,
        start=span[0],
        end=span[1],
        interval=interval,
        read_type=ReaderType.RAW,
        limit=limit,
        include=IncludeFields.STATUS,
        output=OutputFormat.DATAFRAME,
    )
    rows = {}
    for tag in tags:
        columns = [name for name in (tag, f"{tag}_status") if name in df.columns]
        rows[tag] = int(df[columns].notna().any(axis=1).sum()) if columns else 0
    return rows


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check row limits and intervals of RAW reads")
    parser.add_argument(
        "--hours", type=float, help="time range (default 1, then 6 and 24 if values are too few)"
    )
    parser.add_argument("--limit", type=int, default=10, help="rows per tag (default 10)")
    args = parser.parse_args(argv)

    settings = load_settings()
    if isinstance(settings, str):
        print(f"ERROR: {settings}")
        return 1
    r, tags = Report(settings), settings.tags
    r.start_logging(default="ERROR")
    end = server_now(settings.server_timezone).replace(microsecond=0)
    limit = args.limit

    r.emit(f"Server host: {settings.host}")

    with r.run(), settings.client() as client:
        r.emit("\n=== 1. Values per tag, one tag per read, no limit (reference)")
        span, dense = ("", ""), []
        for hours in HOURS if args.hours is None else (args.hours,):
            start = end - timedelta(hours=hours)
            span = (str(start), str(end))
            r.emit(f"Range: {start} to {end} ({hours:g} h), limit={limit}")
            reference = {tag: counts(client, [tag], span)[tag] for tag in tags}
            for tag, n in reference.items():
                r.emit(f"  [INFO] {tag}: {n} values")
            dense = [tag for tag in tags if reference[tag] > limit]
            if len(dense) >= 2:
                break
        else:
            r.emit(
                f"\n*** NOT CHECKED: 2 tags with more than {limit} values are needed, found "
                f"{len(dense)}. Use a longer --hours, a smaller --limit, or more ASPEN_TEST_TAGS."
            )
            return r.finish()

        r.emit(f"\n=== 2. limit={limit} per tag, several tags in one read")
        for order in (dense, dense[::-1]):
            got = counts(client, order, span, limit=limit)
            r.emit(f"  [INFO] order {order}: {got}")
            short = [tag for tag in order if got[tag] < limit]
            r.check(f"every tag gets {limit} rows ({order[0]} first)", not short, short or "")

        r.emit(f"\n=== 3. Same read with limit={limit}, one tag at a time")
        for tag in dense[:2]:
            got = counts(client, [tag], span, limit=limit)[tag]
            r.check(f"{tag} gets {limit} rows", got == limit, f"{got} rows")

        r.emit("\n=== 4. RAW read with and without interval=600")
        tag = dense[0]
        without = counts(client, [tag], span)[tag]
        with_interval = counts(client, [tag], span, interval=600)[tag]
        r.emit(f"  [INFO] {tag}: {without} rows without interval, {with_interval} with")
        r.check("interval does not change RAW results", without == with_interval)

    return r.finish()


if __name__ == "__main__":
    sys.exit(main())
