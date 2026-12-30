"""Return types that type checkers infer for read() and search().

Checked by pyright (see [tool.pyright] include), not run by pytest: a wrong overload
fails `pyright` with an assert_type error.
"""

# pyright: reportUnnecessaryTypeIgnoreComment=true

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import assert_type

import numpy as np
import pandas as pd

from aspy21 import AspenClient, IncludeFields, OutputFormat, ReaderType


def check_read(client: AspenClient, output: OutputFormat) -> None:
    start, end = "2025-01-01 00:00:00", "2025-01-01 01:00:00"

    assert_type(client.read(["A"], start=start, end=end), list[dict])
    assert_type(client.read(["A"], start=start, end=end, output=OutputFormat.JSON), list[dict])
    assert_type(
        client.read(["A"], start=start, end=end, output=OutputFormat.DATAFRAME), pd.DataFrame
    )
    assert_type(
        client.read(
            ["A"],
            start="2025-01-01 00:00:00",
            end="2025-01-01 01:00:00",
            interval=600,
            read_type=ReaderType.AVG,
            include=IncludeFields.ALL,
            limit=10,
            output=OutputFormat.DATAFRAME,
        ),
        pd.DataFrame,
    )
    assert_type(client.read(["A"]), list[dict])  # snapshot
    # interval and limit accept whole-number floats, e.g. from timedelta.total_seconds()
    assert_type(
        client.read(
            ["A"],
            start=start,
            end=end,
            interval=timedelta(minutes=10).total_seconds(),
            read_type=ReaderType.AVG,
            limit=10.0,
        ),
        list[dict],
    )
    # Output only known at runtime
    assert_type(
        client.read(["A"], start=start, end=end, output=output), "pd.DataFrame | list[dict]"
    )


def check_search(client: AspenClient, include: IncludeFields, start: str | None) -> None:
    # Search-only mode
    assert_type(client.search("T*"), list[str])
    assert_type(client.search("T*", include=IncludeFields.STATUS), list[str])
    assert_type(client.search("T*", include=IncludeFields.DESCRIPTION), list[dict])
    assert_type(client.search(description="pump", include=IncludeFields.ALL), list[dict])

    # Hybrid mode
    assert_type(client.search("T*", start="2025-01-01 00:00:00"), list[dict])
    assert_type(
        client.search("T*", start="2025-01-01 00:00:00", interval=600.0, limit=5.0), list[dict]
    )
    assert_type(
        client.search("T*", start="2025-01-01 00:00:00", output=OutputFormat.DATAFRAME),
        pd.DataFrame,
    )

    # Fields or mode only known at runtime
    assert_type(client.search("T*", include=include), "list[dict] | list[str]")
    assert_type(client.search("T*", start=start), "pd.DataFrame | list[dict] | list[str]")


def check_search_arguments_that_need_start(client: AspenClient) -> None:
    """Without start these raise ValueError; an ignore that is not needed is an error."""
    client.search("T*", output=OutputFormat.DATAFRAME)  # pyright: ignore[reportCallIssue, reportArgumentType]
    client.search("T*", read_type=ReaderType.RAW)  # pyright: ignore[reportCallIssue, reportArgumentType]
    client.search("T*", interval=60)  # pyright: ignore[reportCallIssue, reportArgumentType]
    client.search("T*", max_tags=5)  # pyright: ignore[reportCallIssue, reportArgumentType]
    client.search("T*", end="2025-01-01")  # pyright: ignore[reportCallIssue, reportArgumentType]


def check_tag_names(client: AspenClient, names: Iterator[str]) -> None:
    """Any iterable of names, but not a single one."""
    assert_type(client.read(("A", "B")), list[dict])
    assert_type(client.read({"A", "B"}), list[dict])
    assert_type(client.read({"A": 1}.keys()), list[dict])
    assert_type(client.read({"A": 1}), list[dict])
    assert_type(client.read(tag for tag in ["A"]), list[dict])
    assert_type(client.read(names, output="DATAFRAME"), pd.DataFrame)
    assert_type(client.read(pd.Index(["A"])), list[dict])
    assert_type(client.read(pd.Series(["A"])), list[dict])
    assert_type(client.read(np.array(["A"])), list[dict])
    assert_type(client.read(client.search("T*")), list[dict])
    client.invalidate_cache(tags=pd.Index(["A"]))
    client.invalidate_cache(tags=("A",), start=date(2025, 1, 1))

    client.read("A")  # pyright: ignore[reportCallIssue, reportArgumentType]
    client.read([1, 2])  # pyright: ignore[reportCallIssue, reportArgumentType]
    client.invalidate_cache(tags="A")  # pyright: ignore[reportArgumentType]


def check_plain_strings(client: AspenClient) -> None:
    start, end = datetime(2025, 1, 1), pd.Timestamp("2025-01-02", tz="UTC")

    assert_type(client.read(["A"], start=start, end=end, read_type="RAW"), list[dict])
    assert_type(client.read(["A"], start=date(2025, 1, 1), output="JSON"), list[dict])
    assert_type(
        client.read(
            ["A"],
            start=end - timedelta(days=1),
            read_type="AVG",
            include="STATUS",
            output="DATAFRAME",
        ),
        pd.DataFrame,
    )
    assert_type(client.search("T*", include="STATUS"), list[str])
    assert_type(client.search("T*", include="DESCRIPTION"), list[dict])
    assert_type(client.search("T*", start=start, end=end, read_type="RNG"), list[dict])
    assert_type(client.search("T*", start=start, output="DATAFRAME"), pd.DataFrame)

    client.read(["A"], read_type="raw")  # pyright: ignore[reportCallIssue, reportArgumentType]
    client.read(["A"], output="CSV")  # pyright: ignore[reportCallIssue, reportArgumentType]
    client.search("T*", read_type="RAW")  # pyright: ignore[reportCallIssue, reportArgumentType]


def check_cache_stats(client: AspenClient) -> None:
    stats = client.get_cache_stats()
    if stats is not None:
        assert_type(stats["hits"], int)
        assert_type(stats["max_bytes"], int | None)
        assert_type(stats["hit_rate_percent"], float)
        stats["hit_rate"]  # pyright: ignore[reportGeneralTypeIssues]
