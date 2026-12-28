"""Tests for DataFrames without data: they have a time index like any other result."""

from typing import Any

import httpx
import pandas as pd
import pytest

from aspy21 import AspenClient, IncludeFields, OutputFormat, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SQL_URL = f"{BASE_URL}/SQL"

DAY: dict[str, Any] = {"start": "2025-01-01", "end": "2025-01-02"}
SNAPSHOT: dict[str, Any] = {"read_type": ReaderType.SNAPSHOT}
RECORD = {
    "name": "T1",
    "ts": "2025-01-01T01:00:00.000000Z",
    "value": 1.5,
    "avg": 1.5,
    "name->ip_input_value": 1.5,
}
zones = pytest.mark.parametrize("zone", [None, "Europe/Berlin"])


def client(zone) -> AspenClient:
    return AspenClient(BASE_URL, datasource="IP21", server_timezone=zone)


def check_like(empty: pd.DataFrame, other: pd.DataFrame) -> None:
    assert empty.shape == (0, 0)
    assert isinstance(empty.index, pd.DatetimeIndex)
    assert empty.index.dtype == other.index.dtype  # with the unit and the time zone
    assert empty.index.name == other.index.name == "time"
    assert len(empty.resample("1h").mean()) == 0


@zones
@pytest.mark.usefixtures("definitions_known")
@pytest.mark.parametrize("include", [IncludeFields.NONE, IncludeFields.ALL])
@pytest.mark.parametrize(
    "arguments",
    [{**DAY, "read_type": t} for t in (ReaderType.RAW, ReaderType.INT, ReaderType.AVG)]
    + [SNAPSHOT],
    ids=["RAW", "INT", "AVG", "SNAPSHOT"],
)
def test_read_without_data(mock_api, zone, include, arguments):
    results = []
    with client(zone) as c:
        for reply in ([], [RECORD]):
            mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=reply))
            results.append(
                c.read(["T1"], include=include, output=OutputFormat.DATAFRAME, **arguments)
            )

    assert len(results[1]) == 1
    check_like(*results)


def test_range_in_the_skipped_hour():
    with client("Europe/Berlin") as c:
        df = c.read(
            ["T1"],
            start="2026-03-29 02:15",
            end="2026-03-29 02:45",
            read_type=ReaderType.RAW,
            output=OutputFormat.DATAFRAME,
        )

    assert isinstance(df.index, pd.DatetimeIndex)
    assert str(df.index.tz) == "Europe/Berlin"
    assert df.index.name == "time"


@zones
def test_search_without_tags(mock_api, zone):
    mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=httpx.Response(200, json={"data": {"tags": []}})
    )

    with client(zone) as c:
        df = c.search("NONE*", output=OutputFormat.DATAFRAME, **DAY)

    assert isinstance(df.index, pd.DatetimeIndex)
    assert str(df.index.tz) == str(zone)
    assert df.index.name == "time"
