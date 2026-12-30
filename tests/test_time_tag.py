"""Tests for reading a tag named "time", the name of the time index."""

from __future__ import annotations

import httpx
import pandas as pd
import pytest
import respx

from aspy21 import AspenClient, IncludeFields, ReaderType
from aspy21.readers.response_parser import (
    SqlAggregatesResponseParser,
    SqlHistoryResponseParser,
)

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
TIMES = ["2025-01-01T00:00:00", "2025-01-01T00:10:00"]
VALUES = {"time": [1.5, 2.5], "pump": [20.5, 21.5]}

HISTORY = [ReaderType.RAW, ReaderType.INT]
AGGREGATES = [ReaderType.AVG, ReaderType.MIN, ReaderType.MAX, ReaderType.RNG]

read_types = pytest.mark.parametrize("read_type", [*HISTORY, *AGGREGATES])
tag_lists = pytest.mark.parametrize(
    "tags", [["time"], ["time", "pump"], ["pump", "time"]], ids="-".join
)


@pytest.fixture
def client():
    with AspenClient(BASE_URL, datasource="IP21") as aspen:
        yield aspen


def mock_sql(tags: list[str], read_type: ReaderType) -> None:
    column = read_type.value.lower() if read_type in AGGREGATES else "value"
    rows = [
        {
            "ts": f"{ts}.000Z",
            "name": tag,
            column: value,
            "status": 8,
            "name->ip_description": f"about {tag}",
        }
        for tag in tags
        for ts, value in zip(TIMES, VALUES[tag], strict=True)
    ]
    respx.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=rows))


def read_args(read_type: ReaderType) -> dict:
    return {
        "start": "2025-01-01 00:00:00",
        "end": "2025-01-01 01:00:00",
        "read_type": read_type,
        "interval": 600,
    }


@respx.mock
@read_types
@tag_lists
def test_json(client, tags, read_type):
    mock_sql(tags, read_type)

    data = client.read(tags, **read_args(read_type))

    assert [(r["timestamp"], r["tag"], r["value"]) for r in data] == [
        (ts, tag, VALUES[tag][row]) for row, ts in enumerate(TIMES) for tag in tags
    ]


@respx.mock
@read_types
@tag_lists
def test_dataframe(client, tags, read_type):
    mock_sql(tags, read_type)

    df = client.read(tags, output="DATAFRAME", **read_args(read_type))

    assert isinstance(df.index, pd.DatetimeIndex)
    assert df.index.name == "time"
    assert list(df.index) == [pd.Timestamp(ts) for ts in TIMES]
    assert list(df.columns) == tags
    assert {tag: df[tag].tolist() for tag in tags} == {tag: VALUES[tag] for tag in tags}


@respx.mock
@pytest.mark.parametrize("read_type", HISTORY)
def test_dataframe_with_all_fields(client, read_type):
    mock_sql(["time", "pump"], read_type)

    df = client.read(
        ["time", "pump"],
        include=IncludeFields.ALL,
        output="DATAFRAME",
        **read_args(read_type),
    )

    assert df["time"].tolist() == VALUES["time"]
    assert df["time_status"].tolist() == [8, 8]
    assert df["time_description"].tolist() == ["about time"] * 2


@pytest.mark.parametrize("tag", ["time", "pump"])
@pytest.mark.parametrize("kind", ["history", "aggregates"])
def test_timestamps_parsed_one_by_one(tag, kind):
    """Timestamps that are not ISO 8601 take the fallback, which returns a list."""
    times = ["01/02/2025 10:00", "01/02/2025 11:00"]
    column = "value" if kind == "history" else "avg"
    rows = [{"ts": ts, "name": tag, column: n} for n, ts in enumerate(times)]
    if kind == "history":
        frames, _ = SqlHistoryResponseParser().parse(rows, [tag], False, 1000)
    else:
        frames, _, _ = SqlAggregatesResponseParser().parse(rows, [tag], "avg", 1000)

    (frame,) = frames
    assert isinstance(frame.index, pd.DatetimeIndex)
    assert frame.index.name == "time"
    assert list(frame.index) == [pd.Timestamp("2025-01-02 10:00"), pd.Timestamp("2025-01-02 11:00")]
    assert frame[tag].tolist() == [0, 1]
