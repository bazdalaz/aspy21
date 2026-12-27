"""Time large RAW reads against a live IP.21 server and check the results agree.

Reads every tag in ASPEN_TEST_TAGS over --days as a DataFrame and as JSON, and reports
how long the server took and how long the client took to parse and format the rows.
Checks that the server returned values, that both outputs hold the same number of values per
tag and that the time index is sorted and has no missing timestamps.

Reads connection settings from .env in the project root (see .env.example).

Usage:
    python scripts/check_read_speed.py [--days 30]
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections import Counter
from collections.abc import Sequence
from datetime import timedelta

from live_checks import Report, load_settings, server_timer

import aspy21
from aspy21 import AspenClient, OutputFormat, ReaderType, configure_logging
from aspy21.utils import server_now


def timed_read(r: Report, client: AspenClient, tags: list[str], span: tuple[str, str], output):
    """Read RAW data and print how long the server and the client took."""
    with server_timer() as server:
        started = time.perf_counter()
        result = client.read(
            tags, start=span[0], end=span[1], read_type=ReaderType.RAW, output=output
        )
        total = time.perf_counter() - started
    r.info(f"{total:.2f}s total: server {sum(server):.2f}s, client {total - sum(server):.2f}s")
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Time large RAW reads")
    parser.add_argument("--days", type=float, default=30.0, help="time range (default 30)")
    args = parser.parse_args(argv)

    settings = load_settings()
    if isinstance(settings, str):
        print(f"ERROR: {settings}")
        return 1
    configure_logging(os.getenv("ASPEN_LOG_LEVEL", "ERROR"))
    r, tags = Report(), settings.tags
    end = server_now(settings.server_timezone).replace(microsecond=0) - timedelta(hours=1)
    start = end - timedelta(days=args.days)
    span = (str(start), str(end))

    r.emit(f"aspy21 {aspy21.__version__}, {len(tags)} tag(s), {start} to {end}")

    with settings.client(timeout=300.0) as client:
        r.emit("\n=== 1. DataFrame")
        df = timed_read(r, client, tags, span, OutputFormat.DATAFRAME)
        df_counts = {tag: int(df[tag].count()) if tag in df.columns else 0 for tag in tags}
        values = sum(df_counts.values())
        if r.check("the server returned values", values > 0, f"{len(df)} rows, {values} values"):
            r.check("time index is sorted", df.index.is_monotonic_increasing)
            r.check("no missing timestamps", not df.index.hasnans)

        r.emit("\n=== 2. JSON")
        records = timed_read(r, client, tags, span, OutputFormat.JSON)
        json_counts = Counter(record["tag"] for record in records)
        r.info(f"{len(records)} records")
        for tag in tags:
            n_json, n_df = json_counts.get(tag, 0), df_counts[tag]
            if n_json or n_df:
                r.check(
                    f"{tag}: same values as DataFrame",
                    n_json == n_df,
                    f"{n_json} JSON, {n_df} DataFrame",
                )
            else:
                r.skip(f"{tag}: same values as DataFrame", "no values in the time range")
    return r.finish()


if __name__ == "__main__":
    sys.exit(main())
