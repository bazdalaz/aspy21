"""Tests for the start and end arguments of read(), search() and invalidate_cache()."""

import re
import time
import warnings
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pandas as pd
import pytest

from aspy21 import AspenClient, ReaderType
from aspy21.query_builder import sql_timestamp

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SQL_URL = f"{BASE_URL}/SQL"
BERLIN = "Europe/Berlin"


def client(zone: Any = BERLIN, **kwargs: Any) -> AspenClient:
    return AspenClient(BASE_URL, datasource="IP21", server_timezone=zone, **kwargs)


def sent_range(mock_api, start: Any, end: Any, zone: Any = BERLIN, **kwargs: Any) -> list[str]:
    """Read and return the two times in the query, and the period of an aggregate."""
    route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[]))
    with client(zone) as c:
        c.read(["T1"], start=start, end=end, **{"read_type": ReaderType.RAW, **kwargs})
    sql = route.calls.last.request.content.decode()
    return re.findall(r"\d\d-[A-Z][a-z]{2}-\d\d \d\d:\d\d:\d\d|(?<=AND period = )\d+", sql)


CET = timezone(timedelta(hours=1))


@pytest.mark.parametrize(
    ("value", "sent"),
    [
        ("2025-01-02", "00:00:00"),
        ("20250102", "00:00:00"),
        ("2025-01-02T08", "08:00:00"),
        ("2025-01-02 08:30", "08:30:00"),
        ("2025-01-02T08:30", "08:30:00"),
        ("2025-01-02t08:30", "08:30:00"),
        ("20250102T083000", "08:30:00"),
        (" 2025-01-02 08:30:15 ", "08:30:15"),
        ("2025-01-02 08:30:15.1", "08:30:15"),
        ("2025-01-02 08:30:15,5", "08:30:15"),
        ("2025-01-02T08:30:15.123456789", "08:30:15"),
        ("2025-01-02T08:30:15.123456789Z", "09:30:15"),
        ("2025-01-02T08:30:15Z", "09:30:15"),
        ("2025-01-02T08:30:15z", "09:30:15"),
        ("2025-01-02T08:30:15+02:00", "07:30:15"),
        ("2025-01-02T08:30:15+0200", "07:30:15"),
        ("2025-01-02T08:30:15+02", "07:30:15"),
        ("2025-01-02 08:30:15 +0200", "07:30:15"),
        (np.str_("2025-01-02 08:30"), "08:30:00"),
        (datetime(2025, 1, 2, 8, 30), "08:30:00"),
        (datetime(2025, 1, 2, 8, 30, tzinfo=UTC), "09:30:00"),
        (datetime(2025, 1, 2, 8, 30, tzinfo=CET), "08:30:00"),
        (datetime(2025, 1, 2, 8, 30, tzinfo=ZoneInfo("Asia/Jerusalem")), "07:30:00"),
        (pd.Timestamp("2025-01-02 08:30:15.123456789"), "08:30:15"),
        (pd.Timestamp("2025-01-02 08:30", tz="UTC"), "09:30:00"),
        (date(2025, 1, 2), "00:00:00"),
        (np.datetime64("2025-01-02T08:30"), "08:30:00"),
    ],
    ids=repr,
)
def test_times_that_are_accepted(mock_api, value, sent):
    end = datetime(2025, 1, 3)

    assert sent_range(mock_api, value, end) == [f"02-Jan-25 {sent}", "03-Jan-25 00:00:00"]


NOT_A_TIME = [
    "",
    "03.04.2025",
    "01/02/2025",
    "13/02/2025",
    "2025/01/02",
    "2-Jan-25",
    "2025-01-02 08:00 EST",
    "2025-01-02 08:00 UTC",
    "2025-1-2",
    "2025-01",
    "2025-01-02 8:00",
    "2025-13-01",
    "2025-02-30",
    "2025-01-02 25:00",
    # An offset without a time, which datetime.fromisoformat() reads as 5 o'clock
    "2025-01-02-05:00",
    "2025-01-02+05:00",
    "2025-W01-1",
    "now",
    "today",
    "NaT",
    1735804800,
    1735804800.5,
    True,
    timedelta(hours=1),
    pd.NaT,
    np.datetime64("NaT", "s"),
    ["2025-01-02"],
]


@pytest.mark.parametrize("value", NOT_A_TIME, ids=repr)
def test_other_values_raise_before_any_request(mock_api, value):
    # pandas 2 warns about a zone abbreviation and ignores it
    with client(cache=True) as c, warnings.catch_warnings():
        warnings.simplefilter("error")
        for call in (
            lambda: c.read(["T1"], start=value, end="2025-02-01"),
            lambda: c.search("T*", start=value, end="2025-02-01"),
            lambda: c.invalidate_cache(start=value),
        ):
            with pytest.raises(ValueError, match=r"^start must be ISO 8601 text such as \"20"):
                call()
        for call in (
            lambda: c.read(["T1"], start="2024-01-01", end=value),
            lambda: c.search("T*", start="2024-01-01", end=value),
            lambda: c.invalidate_cache(end=value),
        ):
            with pytest.raises(ValueError, match=r"^end must be ISO 8601 text such as \"20"):
                call()

    assert not mock_api.calls


@pytest.mark.parametrize(
    ("start", "end", "sent", "seconds"),
    [
        ("08:00:00.9", "08:00:02.1", ("08:00:00", "08:00:02"), 2),
        ("08:00:00.9", "09:00:00.1", ("08:00:00", "09:00:00"), 3600),
        ("08:00:00.1", "08:00:02.9", ("08:00:00", "08:00:02"), 2),
        ("08:00:00.999999999", "08:00:01", ("08:00:00", "08:00:01"), 1),
    ],
)
def test_period_covers_the_range_sent(mock_api, start, end, sent, seconds):
    """Fractions are cut off before the period is computed."""
    day = "2025-01-02T"
    expected = [*(f"02-Jan-25 {time}" for time in sent), str(seconds * 10)]

    assert sent_range(mock_api, day + start, day + end, read_type=ReaderType.AVG) == expected


def test_period_of_a_range_that_ends_now(mock_api, monkeypatch):
    now = pd.Timestamp("2025-01-02 09:00:00.1")
    monkeypatch.setattr("aspy21.client.server_now", lambda tz: now)

    sent = sent_range(mock_api, "2025-01-02T08:00:00.9", None, read_type=ReaderType.AVG)

    assert sent == ["02-Jan-25 08:00:00", "02-Jan-25 09:00:00", "36000"]


def test_range_within_one_second_is_read(mock_api):
    """The end is not before the start in whole seconds."""
    sent = sent_range(mock_api, "2025-01-02T08:00:00.9", "2025-01-02T08:00:00.1")

    assert sent == ["02-Jan-25 08:00:00"] * 2


@pytest.mark.usefixtures("definitions_known")
def test_equal_ranges_share_a_cached_result(mock_api):
    row = {"ts": "2025-01-02T08:00:00.000000Z", "name": "T1", "value": 1.0}
    route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[row]))
    starts = [
        "2025-01-02 08:00:00",
        "2025-01-02T08:00",
        "2025-01-02T08:00:00.123456789",
        "2025-01-02T07:00:00Z",
        "2025-01-02T09:00:00.5+02:00",
        datetime(2025, 1, 2, 8, 0, 0, 999),
        pd.Timestamp("2025-01-02 08:00:00.999999999"),
        pd.Timestamp("2025-01-02 07:00", tz="UTC").as_unit("ns"),
        np.datetime64("2025-01-02T08"),
    ]

    with client(cache=True) as c:
        results = [
            c.read(["T1"], start=start, end=date(2025, 1, 3), read_type=ReaderType.RAW)
            for start in starts
        ]
        assert route.call_count == 1
        assert all(result == results[0] for result in results)
        for start in starts:
            c.read(["T1"], start=starts[0], end="2025-01-03", read_type=ReaderType.RAW)
            assert c.invalidate_cache(start=start, end="2025-01-03 00:00:00.7") == 1


@pytest.mark.parametrize(
    ("start", "end", "sent"),
    [
        ("1949-01-01", "1949-01-02", ["01-Jan-49 00:00:00", "02-Jan-49 00:00:00"]),
        ("1999-12-31", "2000-01-01", ["31-Dec-99 00:00:00", "01-Jan-00 00:00:00"]),
        ("2025-01-01", "2035-12-31 23:59:59", ["01-Jan-25 00:00:00", "31-Dec-35 23:59:59"]),
        # The year counts in server time
        ("2025-01-01", "2036-01-01T00:59:59+02:00", ["01-Jan-25 00:00:00", "31-Dec-35 23:59:59"]),
        ("1948-12-31T23:30:00Z", "1949-01-02", ["01-Jan-49 00:30:00", "02-Jan-49 00:00:00"]),
    ],
)
def test_first_and_last_years(mock_api, start, end, sent):
    assert sent_range(mock_api, start, end) == sent


@pytest.mark.parametrize(
    "value",
    [
        "0001-01-01",
        "1925-01-01",
        "1948-12-31 23:59:59",
        "1949-01-01T00:30:00+02:00",
        "2036-01-01",
        "2035-12-31T23:30:00Z",
        "2100-01-01",
        "2125-01-01T00:00:00Z",
        "9999-12-31T23:59:59.9-10:00",
        datetime.max,
        datetime.min.replace(tzinfo=timezone(timedelta(hours=14))),
    ],
    ids=str,
)
@pytest.mark.parametrize("zone", [BERLIN, None])
def test_other_years_raise_before_any_request(mock_api, monkeypatch, value, zone):
    if zone is None:
        # The zone of this machine
        if not hasattr(time, "tzset"):
            pytest.skip("time.tzset is not available on Windows")
        monkeypatch.setenv("TZ", BERLIN)
        time.tzset()
    try:
        with client(zone) as c:
            for call in (
                lambda: c.read(["T1"], start=value, end="2025-01-01"),
                lambda: c.search("T*", start=value, end="2025-01-01"),
            ):
                with pytest.raises(ValueError, match="^start must be in the years 1949 to 2035 in"):
                    call()
            with pytest.raises(ValueError, match="^end must be in the years 1949 to 2035") as error:
                c.read(["T1"], start="2025-01-01", end=value, read_type=ReaderType.AVG)
    finally:
        monkeypatch.undo()
        if zone is None:
            time.tzset()

    late = pd.Timestamp(value).year > 2030
    assert ("leave out end to read up to now" in str(error.value)) == late
    assert not mock_api.calls


@pytest.mark.parametrize("year", [1900, 1948, 2036, 2125])
def test_no_query_with_a_year_of_another_century(year):
    with pytest.raises(ValueError, match="1949 to 2035"):
        sql_timestamp(f"{year}-06-01")


SPRING = [
    # zone, last moment before the gap, a time in it, the first one after it
    pytest.param(BERLIN, "2026-03-29 01:59:59", "2026-03-29 02:30", "03:00:00", id="Berlin"),
    pytest.param(ZoneInfo(BERLIN), "2026-03-29 01:59:59", "2026-03-29 02:00", "03:00:00", id="key"),
    pytest.param("Asia/Jerusalem", "2026-03-27 01:59:59", "2026-03-27 02:59", "03:00:00", id="IL"),
    # 30 minutes, and a gap at midnight, in which a date without a time falls
    pytest.param(
        "Australia/Lord_Howe", "2026-10-04 01:59:59", "2026-10-04 02:10", "02:30:00", id="30min"
    ),
    # Samoa left out the whole day
    pytest.param("Pacific/Apia", "2011-12-29 23:59:59", "2011-12-30 08:00", "00:00:00", id="day"),
    pytest.param("Asia/Beirut", "2026-03-28 23:59:59", "2026-03-29", "01:00:00", id="Beirut"),
]


@pytest.mark.parametrize(("zone", "before", "skipped", "after"), SPRING)
def test_time_in_the_skipped_hour_is_the_end_of_it(mock_api, zone, before, skipped, after):
    """IP.21 would read it one hour earlier."""
    instant = pd.Timestamp(before, tz=zone) + pd.Timedelta(seconds=1)
    moved = f"{instant:%d-%b-%y} {after}"
    noon = pd.Timestamp(f"{instant:%Y-%m-%d} 12:00")
    assert sent_range(mock_api, skipped, noon, zone) == [moved, f"{noon:%d-%b-%y} 12:00:00"]
    # The hour before the gap is read whole
    start = datetime.fromisoformat(before).replace(minute=0, second=0)
    assert sent_range(mock_api, start, skipped, zone) == [f"{start:%d-%b-%y %H:%M:%S}", moved]
    assert sent_range(mock_api, before, noon, zone)[0] == f"{pd.Timestamp(before):%d-%b-%y %X}"
    # The end of the gap is what an aware time for the same moment gives
    assert sent_range(mock_api, instant.tz_convert("UTC"), noon, zone)[0] == moved


@pytest.mark.parametrize("zone", [None, "UTC", timezone(timedelta(hours=1))])
def test_no_skipped_hour_without_a_clock_change(mock_api, zone):
    sent = sent_range(mock_api, "2026-03-29 02:30", "2026-03-29 02:45", zone)

    assert sent == ["29-Mar-26 02:30:00", "29-Mar-26 02:45:00"]


@pytest.mark.usefixtures("definitions_known")
def test_skipped_and_first_time_share_a_cached_result(mock_api):
    row = {"ts": "2026-03-29T03:00:00.000000Z", "name": "T1", "value": 1.0}
    route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[row]))

    with client(cache=True) as c:
        for start in ("2026-03-29 02:30", "2026-03-29 03:00", "2026-03-29T01:00Z"):
            c.read(["T1"], start=start, end="2026-03-29 04:00", read_type=ReaderType.RAW)
        assert route.call_count == 1
        assert c.invalidate_cache(start="2026-03-29 02:10") == 1


AUTUMN = [
    # zone, a time in the hour that occurs twice (as UTC, in both passes), start and end of it
    pytest.param(BERLIN, "2026-10-25T00:30Z", "2026-10-25T01:30Z", "02:00:00", "03:00:00", id="DE"),
    pytest.param(BERLIN, "2026-10-25T00:00Z", "2026-10-25T01:00Z", "02:00:00", "03:00:00", id="0"),
    pytest.param(
        "Asia/Jerusalem", "2026-10-24T22:59:59Z", "2026-10-24T23:59:59Z", "01:00:00", "02:00:00"
    ),
    pytest.param(
        ZoneInfo("Australia/Lord_Howe"),
        *("2026-04-04T14:45Z", "2026-04-04T15:15Z", "01:30:00", "02:00:00"),
    ),
]
ALL_TYPES = [t for t in ReaderType if t != ReaderType.SNAPSHOT]


@pytest.mark.parametrize(("zone", "first", "second", "begin", "finish"), AUTUMN)
@pytest.mark.parametrize("read_type", ALL_TYPES)
def test_aware_time_in_the_repeated_hour_raises(
    mock_api, zone, first, second, begin, finish, read_type
):
    day = f"{pd.Timestamp(first).tz_convert(zone):%Y-%m-%d}"
    says = (
        rf"^{{}} is {day} .* occurs twice: clocks go back, and {day} {begin} to {day} {finish} is "
        rf"repeated.*start before {day} {begin} or end at {day} {finish} or later$"
    )

    values: list[Any] = [first, second, pd.Timestamp(first).tz_convert(zone).to_pydatetime()]
    with client(zone) as c:
        for value in values:
            with pytest.raises(ValueError, match=says.format("start")):
                c.read(["T1"], start=value, end="2027-01-01", read_type=read_type)
            with pytest.raises(ValueError, match=says.format("end")):
                c.read(["T1"], start="2026-01-01", end=value, read_type=read_type)
            with pytest.raises(ValueError, match=says.format("end")):
                c.search("T*", start="2026-01-01", end=value, read_type=read_type)

    assert not mock_api.calls


@pytest.mark.parametrize(("zone", "first", "second", "begin", "finish"), AUTUMN)
def test_aware_times_around_the_repeated_hour(mock_api, zone, first, second, begin, finish):
    """The advice of the error: a start before the hour and an end after it."""
    day = pd.Timestamp(first).tz_convert(zone)
    start = pd.Timestamp(f"{day:%Y-%m-%d} {begin}") - pd.Timedelta(seconds=1)
    end = pd.Timestamp(f"{day:%Y-%m-%d} {finish}")

    sent = sent_range(mock_api, start.tz_localize(zone), end.tz_localize(zone), zone)

    assert sent == [f"{start:%d-%b-%y %X}", f"{day:%d-%b-%y} {finish}"]


def test_naive_time_in_the_repeated_hour_is_sent(mock_api):
    sent = sent_range(mock_api, "2026-10-25 02:10", datetime(2026, 10, 25, 2, 50))

    assert sent == ["25-Oct-26 02:10:00", "25-Oct-26 02:50:00"]


@pytest.mark.parametrize("zone", [None, "UTC", "Europe/Moscow"])
def test_aware_time_in_a_zone_without_that_change(mock_api, zone):
    assert len(sent_range(mock_api, "2026-10-25T00:30Z", "2026-10-25T01:30Z", zone)) == 2


@pytest.mark.parametrize("now", ["2026-10-25T00:20:30.5Z", "2026-10-25T01:20:30.5Z"])
@pytest.mark.parametrize("read_type", ALL_TYPES)
def test_omitted_end_in_the_repeated_hour(mock_api, monkeypatch, now, read_type):
    wall = pd.Timestamp(now).tz_convert(BERLIN).tz_localize(None)
    monkeypatch.setattr("aspy21.client.server_now", lambda tz: wall)

    for start in ("2026-10-25 01:00", "2026-10-24T23:00Z"):
        sent = sent_range(mock_api, start, None, read_type=read_type)
        assert sent[:2] == ["25-Oct-26 01:00:00", "25-Oct-26 02:20:30"]

    with (
        client() as c,
        pytest.raises(ValueError, match=r"clocks went back, start before 2026-10-25 02:0"),
    ):
        c.read(["T1"], start="2026-10-25 02:45", read_type=read_type)


@pytest.mark.usefixtures("definitions_known")
def test_invalidate_with_a_time_in_the_repeated_hour(mock_api):
    """Both passes are the server time of the cached range."""
    row = {"ts": "2025-10-26T02:30:00.000000Z", "name": "T1", "value": 1.0}
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[row]))

    with client(cache=True) as c:
        for start in ("2025-10-26T00:10Z", "2025-10-26T01:10Z", "2025-10-26 02:10"):
            c.read(["T1"], start="2025-10-26 02:10", end="2025-10-26 04:00")
            assert c.invalidate_cache(start=start) == 1
