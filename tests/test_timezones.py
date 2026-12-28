"""Tests for server-local time handling.

An IP.21 server in a UTC+3 zone showed that:
- query timestamps are interpreted as server local time, and
- returned timestamps are server local wall-clock times labelled "Z", e.g. a history
  window requested from local 06:17:09 came back as "2026-10-22T06:17:09.000000Z",
  and getdbtime returned "08:17:10Z" when UTC was 05:17.
"""

import importlib
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from importlib.resources import files
from typing import Any, cast
from zoneinfo import ZoneInfo

import dateutil.tz
import httpx
import numpy as np
import pandas as pd
import pytest

from aspy21 import AspenCache, AspenClient, OutputFormat, ReaderType, utils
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


def shown(instants: pd.DatetimeIndex) -> pd.DataFrame:
    """A tag's frame as the server returns it: wall-clock times labelled Z, values 0, 1, ..."""
    times = instants.tz_localize(None).tz_localize("UTC")
    return pd.DataFrame({"T1": range(len(times))}, index=times)


CLOCKS_GO_BACK = [
    ("Europe/Berlin", "2026-10-25"),
    ("Asia/Jerusalem", "2026-10-25"),
    ("Europe/Dublin", "2026-10-25"),  # winter is "daylight saving time" there
    ("Australia/Lord_Howe", "2026-04-05"),  # by 30 minutes
    ("Europe/Moscow", "2014-10-26"),  # without daylight saving time
]


@pytest.mark.parametrize(("zone", "day"), CLOCKS_GO_BACK)
@pytest.mark.parametrize("step", ["1s", "7min", "20min"])
def test_both_passes_get_their_offsets(zone, day, step):
    instants = pd.date_range(f"{day} 00:10", f"{day} 05:00", freq=step, tz=zone)
    guessed: list[str] = []

    result = localize_server_index(shown(instants), zone, guessed=guessed)

    assert result.index.equals(instants.as_unit(cast(pd.DatetimeIndex, result.index).unit))
    assert guessed == []


BERLIN_2026 = "2026-10-25"


def offsets(times: list[str], **kwargs: Any) -> tuple[list[int], list[str]]:
    """Return the UTC offsets in hours for server times in Berlin, and the guessed tags."""
    index = pd.DatetimeIndex([t if "-" in t else f"{BERLIN_2026}T{t}:00Z" for t in times])
    guessed: list[str] = []
    result = localize_server_index(
        pd.DataFrame({"T1": range(len(times))}, index=index),
        "Europe/Berlin",
        guessed=guessed,
        **kwargs,
    )
    assert list(result["T1"]) == list(range(len(times)))
    found = [cast(Any, t).utcoffset().total_seconds() // 3600 for t in result.index]
    return found, guessed


@pytest.mark.parametrize(
    ("times", "expected"),
    [
        # Two values at one time, in either pass, do not hide the step back
        (["02:00", "02:20", "02:40", "02:00", "02:20", "02:20", "02:40"], [2, 2, 2, 1, 1, 1, 1]),
        (["02:00", "02:20", "02:20", "02:40", "02:00", "02:20"], [2, 2, 2, 2, 1, 1]),
        (["01:59", "02:59", "02:00", "03:00"], [2, 2, 1, 1]),
    ],
)
def test_step_back_begins_the_second_pass(times, expected):
    assert offsets(times) == (expected, [])


@pytest.mark.parametrize(
    ("times", "expected"),
    [
        (["01:50", "02:10", "03:10"], [2, 1, 1]),
        (["02:10", "02:20", "02:50"], [1, 1, 1]),
        # More than one step back is no order of time
        (["02:20", "02:10", "02:30", "02:00"], [2, 1, 1, 1]),
        (["02:10", "02:10", "02:40", "02:40"], [2, 1, 1, 1]),
    ],
)
@pytest.mark.parametrize("repeats", [True, False])
def test_offset_that_is_a_guess_is_reported(times, expected, repeats):
    assert offsets(times, repeats=repeats) == (expected, ["T1"])


@pytest.mark.parametrize(("repeats", "guessed"), [(True, ["T1"]), (False, [])])
def test_equal_times(repeats, guessed):
    """Two passes of hourly values, or two raw values at one time."""
    assert offsets(["01:30", "02:30", "02:30", "03:30"], repeats=repeats) == ([2, 2, 1, 1], guessed)


def test_each_clock_change_is_told_by_itself():
    clear = ["02:10", "02:50", "02:05"]
    other = ["2025-10-26T02:30:00Z"]  # one time only: standard time

    # Next to each other, without a time in between
    assert offsets([*other, *clear]) == ([1, 2, 2, 1], ["T1"])
    assert offsets([*clear, "2027-10-31T02:01:00Z"]) == ([2, 2, 1, 1], ["T1"])
    second = ["2027-10-31T02:40:00Z", "2027-10-31T02:01:00Z", "2027-10-31T02:01:00Z"]
    assert offsets([*clear, *second]) == ([2, 2, 1, 2, 1, 1], [])


def test_no_guess_outside_the_repeated_hour():
    assert offsets(["01:59", "03:00", "04:00"]) == ([2, 1, 1], [])
    assert offsets(["2026-03-29T01:59:00Z", "2026-03-29T03:00:00Z"]) == ([1, 2], [])
    assert offsets([]) == ([], [])


def autumn_client(mock_api, rows: dict[str, list[str]], **kwargs: Any):
    """Return a client for Berlin whose server has these times of 2025-10-26 for each tag."""
    body = [
        {"ts": f"2025-10-26T{time}:00.000000Z", "name": tag, "value": float(i)}
        for tag, times in rows.items()
        for i, time in enumerate(times)
    ]
    route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=body))
    client = AspenClient(BASE_URL, datasource="IP21", server_timezone="Europe/Berlin", **kwargs)
    return client, route


AUTUMN_DAY: dict[str, Any] = {"start": "2025-10-26", "end": "2025-10-27"}


@pytest.mark.usefixtures("definitions_known")
def test_values_of_the_repeated_hour_keep_their_order(mock_api):
    times = ["02:00", "02:20", "02:40", "02:00", "02:20", "02:20", "02:40"]
    client, _ = autumn_client(mock_api, {"T1": times, "T2": ["01:00", "02:40", "02:10"]})

    with client as c:
        records = c.read(["T1", "T2"], **AUTUMN_DAY, read_type=ReaderType.RAW)
        df = c.read(
            ["T1", "T2"], **AUTUMN_DAY, read_type=ReaderType.RAW, output=OutputFormat.DATAFRAME
        )

    assert [r["value"] for r in records if r["tag"] == "T1"] == [0, 1, 2, 3, 4, 5, 6]
    assert [r["value"] for r in records if r["tag"] == "T2"] == [0, 1, 2]
    assert df["T1"].dropna().tolist() == [0, 1, 2, 3, 4, 5, 6]
    assert df.index.is_monotonic_increasing


@pytest.mark.usefixtures("definitions_known")
@pytest.mark.parametrize("output", OutputFormat)
def test_one_warning_for_guessed_offsets_also_from_the_cache(mock_api, caplog, output):
    sparse = {f"T{i}": ["01:00", "02:10", "03:30"] for i in range(5)}
    client, route = autumn_client(mock_api, {**sparse, "CLEAR": ["02:40", "02:10"]}, cache=True)
    results = []

    with client as c:
        for _ in range(2):
            caplog.clear()
            results.append(
                c.read([*sparse, "CLEAR"], **AUTUMN_DAY, read_type=ReaderType.RAW, output=output)
            )
            (warning,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
            assert warning.startswith("T0, T1, T2 and 2 more: times in the hour that is repeated")
            assert "one hour off" in warning

    assert route.call_count == 1
    assert str(results[0]) == str(results[1])


@pytest.mark.usefixtures("definitions_known")
def test_no_warning_for_hourly_interpolated_values(mock_api, caplog):
    client, _ = autumn_client(mock_api, {"T1": ["01:30", "02:30", "02:30", "03:30"]})

    with client as c:
        records = c.read(["T1"], **AUTUMN_DAY, interval=3600)

    assert [r["timestamp"][-6:] for r in records] == ["+02:00", "+02:00", "+01:00", "+01:00"]
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


@pytest.mark.parametrize(
    ("now", "timestamp"),
    [
        ("2026-10-25T00:30:00Z", "2026-10-25T02:30:00+02:00"),
        ("2026-10-25T01:30:00Z", "2026-10-25T02:30:00+01:00"),
    ],
)
def test_snapshot_in_the_repeated_hour(mock_api, monkeypatch, caplog, now, timestamp):
    monkeypatch.setattr(pd.Timestamp, "now", lambda tz=None: pd.Timestamp(now).tz_convert(tz))
    row = {"name": "T1", "name->ip_input_value": 8.16}
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[row]))

    with AspenClient(BASE_URL, datasource="IP21", server_timezone="Europe/Berlin") as c:
        caplog.clear()
        (record,) = c.read(["T1"])
        df = c.read(["T1"], output=OutputFormat.DATAFRAME)

    assert record["timestamp"] == timestamp
    assert str(df.index[0]) == timestamp.replace("T", " ")
    assert "one hour off" not in caplog.text


@pytest.mark.usefixtures("definitions_known")
@pytest.mark.parametrize(
    ("now", "end", "cached"),
    [
        # 30 minutes ago, and 90 on the clock
        ("2026-03-29T01:15:00Z", "2026-03-29 01:45", False),
        ("2026-03-29T01:46:00Z", "2026-03-29 01:45", True),
        # 80 minutes ago, and 20 on the clock
        ("2026-10-25T01:10:00Z", "2026-10-25 01:50", True),
        # The end is in the first pass
        ("2026-10-25T01:29:00Z", "2026-10-25 02:30", False),
        ("2026-10-25T01:31:00Z", "2026-10-25 02:30", True),
    ],
)
def test_time_since_the_end_is_real_time(mock_api, monkeypatch, now, end, cached):
    """A read is cached if it ended an hour ago (historical_after), also after a clock change."""
    monkeypatch.setattr(pd.Timestamp, "now", lambda tz=None: pd.Timestamp(now).tz_convert(tz))
    row = {"ts": f"{end[:10]}T00:30:00.000000Z", "name": "T1", "value": 1.0}
    route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[row]))

    with AspenClient(BASE_URL, datasource="IP21", server_timezone="Europe/Berlin", cache=True) as c:
        for _ in range(2):
            c.read(["T1"], start=end[:10], end=end, read_type=ReaderType.RAW)

    assert route.call_count == (1 if cached else 2)


@pytest.fixture
def slow_zoneinfo(monkeypatch):
    """The way that is taken with pandas 2, tested with every version."""
    monkeypatch.setattr(utils, "_SLOW_ZONEINFO", True)


def zone_with_rules_of(path: str, key: str) -> ZoneInfo:
    with files("tzdata").joinpath("zoneinfo", *path.split("/")).open("rb") as file:
        return ZoneInfo.from_file(file, key=key)


ZONE_DAYS = [
    ("Europe/Berlin", ["2026-10-25", "2026-03-29", "2026-07-01", "1980-04-06"]),
    ("Europe/Dublin", ["2026-10-25", "2026-03-29"]),
    ("Australia/Lord_Howe", ["2026-04-05", "2026-10-04"]),
    ("Europe/Amsterdam", ["1937-07-01"]),  # by 28 seconds
    ("Asia/Kolkata", ["2026-10-25"]),
]


@pytest.mark.usefixtures("slow_zoneinfo")
@pytest.mark.parametrize(("name", "days"), ZONE_DAYS)
def test_zoneinfo_gives_the_same_times_as_pandas(name, days):
    """A day in steps of 10 seconds, also the times that clocks skipped, with either choice."""
    zone = ZoneInfo(name)
    for day in days:
        whole = pd.date_range(day, periods=24 * 360, freq="10s", name="time")
        for index in (whole, pd.DatetimeIndex(whole[1500:])):
            for first in (True, False):
                choice = np.full(len(index), first)
                expected = index.tz_localize(zone, ambiguous=choice, nonexistent="shift_forward")
                result = utils._localize(index, zone, choice)
                pd.testing.assert_index_equal(result, expected)
                assert cast(Any, result).tz is zone


def test_quarter_hours_are_used_only_without_a_clock_change():
    zone = ZoneInfo("Europe/Berlin")
    day = pd.date_range("2026-10-25", periods=24 * 360, freq="10s")

    assert utils._localize_by_quarter(pd.DatetimeIndex(day[3 * 360 :]), zone) is not None
    assert utils._localize_by_quarter(day, zone) is None
    assert utils._localize_by_quarter(pd.DatetimeIndex(day[::100]), zone) is None  # few times
    sparse = pd.date_range("2026-01-01", periods=2000, freq="h")
    assert utils._localize_by_quarter(sparse, zone) is None


@pytest.mark.usefixtures("slow_zoneinfo")
@pytest.mark.parametrize(
    ("rules", "key", "expected"),
    [
        ("Europe/Berlin", "Africa/Algiers", [2, 1]),  # clocks do not change in Algiers
        ("Africa/Algiers", "Europe/Berlin", [1, 1]),
    ],
)
def test_the_rules_of_a_zoneinfo_decide_not_its_name(rules, key, expected):
    """Both passes of the repeated hour and the time after it, without a time before it."""
    zone = zone_with_rules_of(rules, key)
    seconds = [*range(7200, 10800, 2), *range(7200, 14400, 2)]
    index = pd.Timestamp("2026-10-25") + pd.to_timedelta(seconds, unit="s")
    guessed: list[str] = []

    result = localize_server_index(
        pd.DataFrame({"T1": range(len(index))}, index=index), zone, guessed=guessed
    )

    hours = [cast(Any, t).utcoffset().total_seconds() / 3600 for t in result.index]
    assert hours == [expected[0]] * 1800 + [expected[1]] * 3600
    assert guessed == []


def test_zoneinfo_without_a_name():
    with files("tzdata").joinpath("zoneinfo", "Europe", "Berlin").open("rb") as file:
        zone = ZoneInfo.from_file(file)
    index = pd.date_range("2026-07-01", periods=2000, freq="s")

    result = utils._localize_by_quarter(index, zone)

    assert result is not None
    assert cast(Any, result[0]).utcoffset() == timedelta(hours=2)
