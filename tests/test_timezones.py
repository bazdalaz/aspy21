"""Tests for server-local time handling.

An IP.21 server in a UTC+3 zone showed that:
- query timestamps are interpreted as server local time, and
- returned timestamps are server local wall-clock times labelled "Z", e.g. a history
  window requested from local 06:17:09 came back as "2026-10-22T06:17:09.000000Z",
  and getdbtime returned "08:17:10Z" when UTC was 05:17.
"""

import importlib
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import Any, cast
from zoneinfo import ZoneInfo

import dateutil.tz
import httpx
import pandas as pd
import pytest

from aspy21 import AspenCache, AspenClient, OutputFormat, ReaderType
from aspy21.utils import localize_server_index, timezone_identity, to_server_time

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SQL_URL = f"{BASE_URL}/SQL"

# Shape of a real history response (response="Record")
HISTORY_RESPONSE = [
    {"ts": "2026-10-22T06:17:09.000000Z", "name": "T1", "value": 6.17},
    {"ts": "2026-10-22T06:22:09.000000Z", "name": "T1", "value": 6.22},
]
RANGE: dict[str, Any] = {"start": "2026-10-22 06:17:09", "end": "2026-10-22 06:27:09"}


def sent_sql(route) -> str:
    return route.calls.last.request.content.decode()


def test_history_timestamps_are_server_local_by_default(mock_api):
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=HISTORY_RESPONSE))

    with AspenClient(base_url=BASE_URL, datasource="IP21") as c:
        result = c.read(["T1"], **RANGE, read_type=ReaderType.RAW)

    assert isinstance(result, list)
    assert [r["timestamp"] for r in result] == ["2026-10-22T06:17:09", "2026-10-22T06:22:09"]


def test_history_timestamps_with_server_timezone(mock_api):
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=HISTORY_RESPONSE))

    with AspenClient(base_url=BASE_URL, datasource="IP21", server_timezone="Europe/Athens") as c:
        result = c.read(["T1"], **RANGE, read_type=ReaderType.RAW)
        df = c.read(["T1"], **RANGE, read_type=ReaderType.RAW, output=OutputFormat.DATAFRAME)

    assert isinstance(result, list)
    assert result[0]["timestamp"] == "2026-10-22T06:17:09+03:00"
    assert isinstance(df, pd.DataFrame)
    assert df.index[0] == pd.Timestamp("2026-10-22T03:17:09Z")


def test_naive_input_is_sent_unchanged(mock_api):
    route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[]))

    with AspenClient(base_url=BASE_URL, datasource="IP21", server_timezone="Europe/Athens") as c:
        c.read(["T1"], **RANGE, read_type=ReaderType.RAW)

    assert "'22-Oct-26 06:17:09' and '22-Oct-26 06:27:09'" in sent_sql(route)


@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.AVG])
def test_aware_input_is_converted_to_server_timezone(mock_api, read_type):
    route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[]))

    with AspenClient(base_url=BASE_URL, datasource="IP21", server_timezone="Europe/Athens") as c:
        c.read(
            ["T1"],
            start="2026-10-22T03:17:09Z",
            end="2026-10-22T03:27:09+00:00",
            read_type=read_type,
        )

    sql = sent_sql(route)
    assert "22-Oct-26 06:17:09" in sql
    assert "22-Oct-26 06:27:09" in sql


def test_aware_input_without_server_timezone_uses_local_zone():
    utc = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    expected = utc.astimezone().replace(tzinfo=None)

    assert to_server_time("2026-01-15T12:00:00Z", None) == pd.Timestamp(expected)


def test_snapshot_time_default_is_naive_local(mock_api):
    mock_api.post(SQL_URL).mock(
        return_value=httpx.Response(200, json=[{"name": "T1", "name->ip_input_value": 8.16}])
    )

    with AspenClient(base_url=BASE_URL, datasource="IP21") as c:
        df = c.read(["T1"], output=OutputFormat.DATAFRAME)

    assert isinstance(df, pd.DataFrame)
    ts = cast(pd.Timestamp, df.index[0])
    assert ts.tzinfo is None
    assert abs(ts - pd.Timestamp.now()) < pd.Timedelta(minutes=1)


def test_snapshot_time_with_server_timezone(mock_api):
    mock_api.post(SQL_URL).mock(
        return_value=httpx.Response(200, json=[{"name": "T1", "name->ip_input_value": 8.16}])
    )

    with AspenClient(base_url=BASE_URL, datasource="IP21", server_timezone="Europe/Athens") as c:
        df = c.read(["T1"], output=OutputFormat.DATAFRAME)

    assert isinstance(df, pd.DataFrame)
    ts = cast(pd.Timestamp, df.index[0])
    assert str(ts.tzinfo) == "Europe/Athens"
    assert abs(ts - pd.Timestamp.now(tz="UTC")) < pd.Timedelta(minutes=1)


def test_invalid_server_timezone_raises():
    with pytest.raises(ValueError, match="server_timezone"):
        AspenClient(base_url=BASE_URL, server_timezone="Not/AZone")


class FailingZone(tzinfo):
    """A zone without any offset."""


@pytest.mark.parametrize(
    "zone",
    [
        dateutil.tz.tzstr("CET-1CEST"),
        FailingZone(),
        "",
        3,
    ],
    ids=repr,
)
def test_zones_that_pandas_cannot_use(zone, capfd):
    with pytest.raises(ValueError, match="Invalid server_timezone.*ZoneInfo"):
        AspenClient(base_url=BASE_URL, server_timezone=zone)
    with AspenClient(base_url=BASE_URL, server_timezone="UTC") as c:
        with pytest.raises(ValueError, match="Invalid server_timezone"):
            c.server_timezone = zone
        assert c.server_timezone == "UTC"
    # pandas prints errors that it cannot raise
    assert capfd.readouterr().err == ""


@pytest.mark.parametrize("zone", [dateutil.tz.gettz("Europe/Berlin"), "dateutil/Europe/Berlin"])
def test_dateutil_zone_is_rejected_or_works_in_reads(mock_api, zone, capfd):
    """Whether pandas can use these zones depends on its version."""
    try:
        client = AspenClient(base_url=BASE_URL, datasource="IP21", server_timezone=zone)
    except ValueError as e:
        assert "Invalid server_timezone" in str(e)
    else:
        mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=HISTORY_RESPONSE))
        with client as c:
            result = c.read(["T1"], **RANGE, read_type=ReaderType.RAW)
        assert result[0]["timestamp"] == "2026-10-22T06:17:09+02:00"
    assert capfd.readouterr().err == ""


HOUR = timedelta(hours=1)


@pytest.mark.parametrize(
    ("one", "other"),
    [
        pytest.param(timezone(HOUR, "SRV"), timezone(2 * HOUR, "SRV"), id="fixed-offset"),
        pytest.param("CET", timezone(HOUR, "CET"), id="zone-name"),
        pytest.param(
            dateutil.tz.tzrange("SRV", HOUR), dateutil.tz.tzrange("SRV", 2 * HOUR), id="tzrange"
        ),
        pytest.param(
            dateutil.tz.tzstr("UTC+3"), dateutil.tz.tzstr("UTC+3", posix_offset=True), id="tzstr"
        ),
    ],
)
def test_zones_with_the_same_name_are_told_apart(one, other):
    assert timezone_identity(one) != timezone_identity(other)


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (None, None),
        ("Europe/Berlin", ZoneInfo("Europe/Berlin")),
        ("UTC", UTC),
        (timezone(HOUR, "SRV"), timezone(HOUR, "SRV")),
        (dateutil.tz.tzutc(), dateutil.tz.tzutc()),
    ],
)
def test_equal_zones_share_cached_reads(one, other):
    assert timezone_identity(one) == timezone_identity(other)


@pytest.mark.usefixtures("definitions_known")
def test_cached_read_has_the_offset_of_its_client(mock_api):
    """Two servers' zones with one name: each client gets its times in its own zone."""
    row = {"ts": "2025-01-01T12:00:00Z", "name": "T", "value": 1.0}
    route = mock_api.post(url__regex=".*/SQL").mock(return_value=httpx.Response(200, json=[row]))
    shared = AspenCache()
    times = []
    for offset in (HOUR, 2 * HOUR, HOUR):
        with AspenClient(
            "https://aspen.local/ProcessData/AtProcessDataREST.dll",
            datasource="IP21",
            cache=shared,
            server_timezone=timezone(offset, "SRV"),
        ) as client:
            (record,) = client.read(
                ["T"], start="2025-01-01 00:00:00", end="2025-01-02", read_type=ReaderType.RAW
            )
            times.append(record["timestamp"])

    assert times == [f"2025-01-01T12:00:00+0{hours}:00" for hours in (1, 2, 1)]
    assert route.call_count == 2


def pytz_zones() -> list[Any]:
    """pytz comes with pandas 2 only."""
    try:
        pytz = importlib.import_module("pytz")
    except ImportError:
        return []
    return [pytz.timezone("Europe/Berlin"), pytz.utc, pytz.FixedOffset(60)]


@pytest.mark.parametrize(
    "zone",
    [
        "Europe/Berlin",
        "UTC",
        "+01:00",
        ZoneInfo("Europe/Berlin"),
        UTC,
        timezone(timedelta(hours=1)),
        dateutil.tz.tzutc(),
        dateutil.tz.tzoffset(None, 3600),
        *pytz_zones(),
    ],
    ids=repr,
)
def test_valid_zones_work_in_reads(mock_api, zone):
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=HISTORY_RESPONSE))

    with AspenClient(base_url=BASE_URL, datasource="IP21", server_timezone=zone) as c:
        df = c.read(["T1"], **RANGE, read_type=ReaderType.RAW, output=OutputFormat.DATAFRAME)
        c.read(["T1"], start="2026-10-22T03:00:00Z", read_type=ReaderType.RAW)

    assert isinstance(df, pd.DataFrame)
    first = cast(pd.Timestamp, df.index[0])
    assert first.tz_localize(None) == pd.Timestamp("2026-10-22T06:17:09")
    assert first.tzinfo is not None


@pytest.mark.usefixtures("definitions_known")
def test_aware_end_in_past_is_cached(mock_api):
    route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=HISTORY_RESPONSE))

    with AspenClient(base_url=BASE_URL, datasource="IP21", cache=True) as c:
        for _ in range(2):
            c.read(
                ["T1"],
                start="2020-01-01T00:00:00Z",
                end="2020-01-01T01:00:00Z",
                read_type=ReaderType.RAW,
            )

    assert route.call_count == 1


def test_repeated_hour_when_clocks_go_back_is_inferred():
    # Europe/Berlin: 02:00-03:00 occurs twice on 2025-10-26
    times = ["01:30", "02:30", "02:30", "03:30"]
    df = pd.DataFrame(
        {"T1": [1, 2, 3, 4]},
        index=pd.DatetimeIndex([f"2025-10-26T{t}:00Z" for t in times]),
    )

    result = localize_server_index(df, "Europe/Berlin")

    assert [ts.utcoffset().total_seconds() / 3600 for ts in result.index] == [2, 2, 1, 1]


def test_single_ambiguous_time_does_not_raise():
    df = pd.DataFrame({"T1": [1]}, index=pd.DatetimeIndex(["2025-10-26T02:30:00"]))

    result = localize_server_index(df, "Europe/Berlin")

    assert result.index[0] == pd.Timestamp("2025-10-26T02:30:00+01:00")
