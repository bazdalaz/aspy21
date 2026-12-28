"""Tests for the start and end arguments of read(), search() and invalidate_cache()."""

import itertools
import re
import time
import warnings
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import dateutil.tz
import httpx
import numpy as np
import pandas as pd
import pytest

from aspy21 import AspenClient, OutputFormat, ReaderType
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
    # A fraction of a minute or an hour, which datetime.fromisoformat() drops
    "2025-01-31T08:30.5",
    "2025-01-31T08:30,5",
    "2025-01-31T0830.5",
    "2025-01-31T08.5",
    "2025-01-31T08,5Z",
    "2025-01-31T08:30:15.",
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
    monkeypatch.setattr("aspy21.client.current_time", lambda tz: now)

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
        ("1936-01-01", "1936-01-02", ["01-Jan-36 00:00:00", "02-Jan-36 00:00:00"]),
        ("1999-12-31", "2000-01-01", ["31-Dec-99 00:00:00", "01-Jan-00 00:00:00"]),
        ("2025-01-01", "2035-12-31 23:59:59", ["01-Jan-25 00:00:00", "31-Dec-35 23:59:59"]),
        # The year counts in server time
        ("2025-01-01", "2036-01-01T00:59:59+02:00", ["01-Jan-25 00:00:00", "31-Dec-35 23:59:59"]),
        ("1935-12-31T23:30:00Z", "1936-01-02", ["01-Jan-36 00:30:00", "02-Jan-36 00:00:00"]),
    ],
)
def test_first_and_last_years(mock_api, start, end, sent):
    assert sent_range(mock_api, start, end) == sent


@pytest.mark.parametrize(
    "value",
    [
        "0001-01-01",
        "1925-01-01",
        "1935-12-31 23:59:59",
        "1936-01-01T00:30:00+02:00",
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
                with pytest.raises(ValueError, match="^start must be in the years 1936 to 2035 in"):
                    call()
            with pytest.raises(ValueError, match="^end must be in the years 1936 to 2035") as error:
                c.read(["T1"], start="2025-01-01", end=value, read_type=ReaderType.AVG)
    finally:
        monkeypatch.undo()
        if zone is None:
            time.tzset()

    late = pd.Timestamp(value).year > 2030
    assert ("leave out end to read up to now" in str(error.value)) == late
    assert not mock_api.calls


@pytest.mark.parametrize("year", [1900, 1935, 2036, 2125])
def test_no_query_with_a_year_of_another_century(year):
    with pytest.raises(ValueError, match="1936 to 2035"):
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


def at(monkeypatch, moment: str) -> None:
    """Set the current time."""
    monkeypatch.setattr(
        "aspy21.client.current_time", lambda tz: pd.Timestamp(moment).tz_convert(tz or "UTC")
    )


@pytest.mark.parametrize("interval", [None, 600])
@pytest.mark.parametrize("read_type", ALL_TYPES)
def test_omitted_end_in_the_repeated_hour(mock_api, monkeypatch, caplog, read_type, interval):
    """IP.21 takes 02:20 as the first of the two, so in the second pass the end is 03:00."""
    aggregate = read_type not in (ReaderType.RAW, ReaderType.INT)
    kwargs: dict[str, Any] = {"read_type": read_type, "interval": interval}
    starts = ["2026-10-25 01:00", "2026-10-24T23:00Z"]

    at(monkeypatch, "2026-10-25T00:20:30.5Z")
    for start in starts:
        assert sent_range(mock_api, start, None, **kwargs)[1] == "25-Oct-26 02:20:30"
    assert "last hour" not in caplog.text

    at(monkeypatch, "2026-10-25T01:20:30.5Z")
    if aggregate and interval is None:
        # One value up to now cannot be asked for
        for start in starts:
            caplog.clear()
            assert sent_range(mock_api, start, None, **kwargs)[1] == "25-Oct-26 02:20:30"
            assert caplog.text.count("values of the last hour are left out") == 1
        hint = "clocks went back, start before 2026-10-25 02:00:00"
        with client() as c, pytest.raises(ValueError, match=hint):
            c.read(["T1"], start="2026-10-25 02:45", **kwargs)
    else:
        for start in [*starts, "2026-10-25 02:45"]:
            assert sent_range(mock_api, start, None, **kwargs)[1] == "25-Oct-26 03:00:00"
        assert "last hour" not in caplog.text


@pytest.mark.usefixtures("definitions_known")
def test_invalidate_with_a_time_in_the_repeated_hour(mock_api):
    """Both passes are the server time of the cached range."""
    row = {"ts": "2025-10-26T02:30:00.000000Z", "name": "T1", "value": 1.0}
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[row]))

    with client(cache=True) as c:
        for start in ("2025-10-26T00:10Z", "2025-10-26T01:10Z", "2025-10-26 02:10"):
            c.read(["T1"], start="2025-10-26 02:10", end="2025-10-26 04:00")
            assert c.invalidate_cache(start=start) == 1


@pytest.mark.parametrize("fold", [0, 1])
@pytest.mark.parametrize("microsecond", [0, 500000])
def test_fraction_with_any_time_zone(mock_api, fold, microsecond):
    """pandas cannot calculate in the zones of dateutil.tz.gettz()."""
    zone = dateutil.tz.gettz(BERLIN)
    summer = datetime(2025, 7, 1, 8, 0, 0, microsecond, tzinfo=zone)
    repeated = datetime(2025, 10, 26, 2, 30, 0, microsecond, tzinfo=zone, fold=fold)

    starts: list[Any] = [summer, pd.Timestamp(summer)]
    for start in starts:
        sent = sent_range(mock_api, start, repeated, "UTC")
        assert sent == ["01-Jul-25 06:00:00", f"26-Oct-25 0{fold}:30:00"]


@pytest.mark.parametrize("zone", ["Asia/Jerusalem", ZoneInfo(BERLIN), CET, UTC, "+02:00"])
def test_nanoseconds_with_a_time_zone(mock_api, zone):
    time_given = pd.Timestamp("2025-01-02 08:30:15.123456789", tz=zone)
    expected = pd.Timestamp("2025-01-02 08:30:15", tz=zone).tz_convert("UTC")

    assert sent_range(mock_api, time_given, "2025-02-01", "UTC")[0] == f"{expected:%d-%b-%y %X}"


SKIPPED_DAY = [
    ("America/Santiago", "2025-09-07", "2025-09-08", "07-Sep-25 01:00:00"),
    (BERLIN, "2026-03-29 02:00", "2026-03-30 02:00", "29-Mar-26 03:00:00"),
]


@pytest.mark.parametrize(("zone", "start", "end", "sent"), SKIPPED_DAY)
def test_daily_interval_from_a_skipped_time(mock_api, caplog, zone, start, end, sent):
    """The range as given has 24 hours."""
    found = sent_range(mock_api, start, end, zone, read_type=ReaderType.AVG, interval=86400)

    # IP.21 returns no value for a period longer than the range sent
    assert (found[0], found[2]) == (sent, "828000")
    assert "clock" not in caplog.text
    with client(zone) as c, pytest.raises(ValueError, match=r"interval \(90001 s\) is longer"):
        c.read(["T1"], start=start, end=end, read_type=ReaderType.AVG, interval=90001)


@pytest.mark.parametrize("output", OutputFormat)
@pytest.mark.parametrize("interval", [None, 60, 3600])
@pytest.mark.parametrize("read_type", ALL_TYPES)
def test_range_that_clocks_skipped_is_empty(mock_api, caplog, read_type, interval, output):
    kwargs: dict[str, Any] = {"interval": interval, "read_type": read_type, "output": output}
    with client() as c:
        ranges = [("02:15", "02:45"), ("02:00", "02:59:59")]
        if read_type not in (ReaderType.RAW, ReaderType.INT):
            ranges.append(("02:00", "03:00"))
        for start, end in ranges:
            caplog.clear()
            result = c.read(["T1"], start=f"2026-03-29 {start}", end=f"2026-03-29 {end}", **kwargs)
            assert len(result) == 0
            assert isinstance(result, pd.DataFrame if output == OutputFormat.DATAFRAME else list)
            (warning,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
            assert "clocks skipped" in warning
            assert "2026-03-29 03:00:00" in warning
        with pytest.raises(ValueError, match="is before start"):
            c.read(["T1"], start="2026-03-29 02:45", end="2026-03-29 02:15", **kwargs)

    assert not mock_api.calls


@pytest.mark.usefixtures("definitions_known")
@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.INT])
@pytest.mark.parametrize("interval", [None, 3600])
@pytest.mark.parametrize("end", ["2026-03-29 03:00", "2026-03-29T01:00Z"])
def test_value_at_the_end_of_the_skipped_hour(mock_api, caplog, read_type, interval, end):
    """The end is part of a read, so 02:00 to 03:00 asks for a value at 03:00."""
    row = {"ts": "2026-03-29T03:00:00.000000Z", "name": "T1", "value": 1.0}
    route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[row]))

    with client() as c:
        for start in ("2026-03-29 02:00", "2026-03-29 02:30"):
            caplog.clear()
            (record,) = c.read(["T1"], start=start, end=end, read_type=read_type, interval=interval)
            assert record["timestamp"] == "2026-03-29T03:00:00+02:00"
            sql = route.calls.last.request.content.decode()
            assert "'29-Mar-26 03:00:00' and '29-Mar-26 03:00:00'" in sql
            assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_interval_longer_than_a_range_up_to_now(mock_api, monkeypatch, caplog):
    """Shortly after midnight, an hourly read of today has no value yet, and no error."""
    now: Any = pd.Timestamp("2025-01-02 00:20")
    monkeypatch.setattr("aspy21.client.current_time", lambda tz: now)
    mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=httpx.Response(200, json={"data": {"tags": [{"t": "T1"}]}})
    )
    kwargs: dict[str, Any] = {"read_type": ReaderType.AVG, "interval": 3600}

    assert sent_range(mock_api, "2025-01-02", None, **kwargs)[2] == "36000"
    assert "longer" not in caplog.text
    assert "clock change" not in caplog.text
    with client() as c:
        assert c.search("T1", start="2025-01-02", **kwargs) == []
        with pytest.raises(ValueError, match="longer than the range"):
            c.search("T1", start="2025-01-02", end=now, **kwargs)


class Server:
    """Answers RAW, INT and AVG queries as a live IP.21 server does around a clock change.

    A time that occurs twice is the first of the two, both passes are returned in the order of
    time, and an aggregate period longer than the range returns nothing.
    """

    def __init__(self, zone: str, moments: Any) -> None:
        self.zone, self.moments = zone, moments
        self.returned: list[pd.Timestamp] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        sql = request.content.decode()
        start, end = (
            pd.to_datetime(t, format="%d-%b-%y %H:%M:%S").tz_localize(self.zone, ambiguous=True)
            for t in re.findall(r"\d\d-[A-Z][a-z]{2}-\d\d \d\d:\d\d:\d\d", sql)
        )
        period = re.search(r"AND period = (\d+)", sql)
        if period:
            clock = end.tz_localize(None) - start.tz_localize(None)
            times = [end] if int(period[1]) <= clock.total_seconds() * 10 else []
        else:
            times = list(self.moments[(self.moments >= start) & (self.moments <= end)])
        self.returned = times
        return httpx.Response(
            200,
            json=[
                {"ts": f"{t:%Y-%m-%dT%H:%M:%S}.000000Z", "name": "T1", "value": 1.0, "avg": 1.0}
                for t in times
            ],
        )


@pytest.mark.usefixtures("definitions_known")
@pytest.mark.parametrize("interval", [None, 86400])
@pytest.mark.parametrize(
    ("zone", "start", "days", "step"),
    [
        (BERLIN, "2026-03-28 02:00", 3, "D"),
        ("America/Santiago", "2025-09-06", 3, "D"),
        ("Asia/Jerusalem", "2026-10-24", 3, "D"),
        # 24 hours of real time are 23 on the clock
        (BERLIN, pd.Timestamp("2026-10-23T22:00Z"), 3, "24h"),
        ("America/Santiago", pd.Timestamp("2025-04-04T03:00Z"), 1, "24h"),
    ],
)
def test_daily_average_has_one_value_for_every_day(mock_api, zone, start, days, step, interval):
    mock_api.post(SQL_URL).mock(side_effect=Server(zone, None))
    times: list[Any] = list(pd.date_range(start, periods=days + 1, freq=step))

    with client(zone) as c:
        for first, last in itertools.pairwise(times):
            records = c.read(
                ["T1"], start=first, end=last, read_type=ReaderType.AVG, interval=interval
            )
            assert len(records) == 1


@pytest.mark.usefixtures("definitions_known")
@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.INT])
@pytest.mark.parametrize("minutes", [5, 25])
@pytest.mark.parametrize("zone", [BERLIN, "Asia/Jerusalem"])
def test_offsets_of_a_loop_over_the_repeated_hour(mock_api, caplog, zone, minutes, read_type):
    """A naive end in that hour is in the first pass, and so are the values before it."""
    day: Any = pd.Timestamp("2026-10-25", tz=zone)
    moments = pd.date_range(day, periods=8 * 60 // minutes, freq=f"{minutes}min")
    server = Server(zone, moments)
    mock_api.post(SQL_URL).mock(side_effect=server)
    seen = set()

    with client(zone) as c:
        times: list[Any] = list(pd.date_range("2026-10-25", periods=13, freq="30min"))
        ranges = [*itertools.pairwise(times), *itertools.pairwise(times[::2])]
        for start, end in ranges:
            records = c.read(["T1"], start=start, end=end, read_type=read_type)
            found = [pd.Timestamp(r["timestamp"]) for r in records]
            assert found == server.returned
            seen.update(t.tz_convert("UTC") for t in found)

    last = times[-1].tz_localize(zone)
    assert seen == {t.tz_convert("UTC") for t in moments if t <= last}
    assert not [r for r in caplog.records if "one hour off" in r.getMessage()]


@pytest.mark.usefixtures("definitions_known")
@pytest.mark.parametrize("output", OutputFormat)
@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.INT])
def test_read_up_to_now_in_the_second_pass(mock_api, monkeypatch, read_type, output):
    """The end sent is that of the repeated hour, and later values are dropped."""
    moments = pd.date_range("2026-10-25T01:00+02:00", periods=60, freq="5min").tz_convert(BERLIN)
    mock_api.post(SQL_URL).mock(side_effect=Server(BERLIN, moments))
    now = pd.Timestamp("2026-10-25T01:20:30Z")
    at(monkeypatch, "2026-10-25T01:20:30.9Z")

    with client() as c:
        for start in ("2026-10-25 01:00", "2026-10-25 02:45"):
            result = c.read(["T1"], start=start, read_type=read_type, output=output)
            found = (
                list(result.index)
                if isinstance(result, pd.DataFrame)
                else [pd.Timestamp(r["timestamp"]) for r in result]
            )
            first = first_moment(pd.Timestamp(start), BERLIN)
            assert found == [t for t in moments if first <= t <= now]


@pytest.mark.usefixtures("definitions_known")
@pytest.mark.parametrize(
    ("times", "offsets"),
    [
        # 02:50 has not come again yet, so nothing is in the second pass
        (["02:10", "02:50"], ["+02:00", "+02:00"]),
        (["02:50", "02:50"], ["+02:00", "+02:00"]),
        (["02:50", "02:10"], ["+02:00", "+01:00"]),
        ([], []),
    ],
)
def test_sparse_values_up_to_now_in_the_second_pass(mock_api, monkeypatch, caplog, times, offsets):
    at(monkeypatch, "2026-10-25T01:20:30Z")
    rows = [{"ts": f"2026-10-25T{t}:00.000000Z", "name": "T1", "value": 1.0} for t in times]
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=rows))

    with client() as c:
        records = c.read(["T1"], start="2026-10-25 01:00", read_type=ReaderType.RAW)

    assert [r["timestamp"][-6:] for r in records] == offsets
    assert "one hour off" not in caplog.text


def test_only_later_values_are_an_empty_result(mock_api, monkeypatch):
    """Such as averages whose period is not over."""
    at(monkeypatch, "2026-10-25T01:20:30Z")
    row = {"ts": "2026-10-25T03:00:00.000000Z", "name": "T1", "avg": 1.0}
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[row]))

    with client() as c:
        arguments: dict[str, Any] = {"start": "2026-10-25 02:00", "interval": 3600}
        assert c.read(["T1"], read_type=ReaderType.AVG, **arguments) == []


# Days with a clock change: at 2 o'clock, or at midnight in Santiago
CHANGE_DAYS = [
    (BERLIN, "2026-03-29"),
    (BERLIN, "2026-10-25"),
    ("Asia/Jerusalem", "2026-03-27"),
    ("Asia/Jerusalem", "2026-10-25"),
    ("America/Santiago", "2025-09-07"),
    ("America/Santiago", "2025-04-05"),
]


def first_moment(day: Any, zone: str) -> Any:
    return day.tz_localize(zone, ambiguous=True, nonexistent="shift_forward")


def occurs_twice(moment: Any, zone: str) -> bool:
    wall = moment.tz_convert(zone).tz_localize(None)
    return wall.tz_localize(zone, ambiguous=True) != wall.tz_localize(zone, ambiguous=False)


@pytest.mark.parametrize(("zone", "day"), CHANGE_DAYS)
@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.INT, ReaderType.AVG])
@pytest.mark.parametrize("with_interval", [False, True])
@pytest.mark.parametrize("kind", ["naive", "local", "utc"])
def test_loop_over_a_clock_change(mock_api, zone, day, read_type, with_interval, kind):
    """Hours and days, on the clock or in real time: none raises only because of the change."""
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[]))
    first: Any = pd.Timestamp(day) - pd.Timedelta(days=1)
    times: list[Any]
    rejected = 0
    with client(zone) as c:
        for freq, seconds, steps in (("h", 3600, 72), ("D", 86400, 3)):
            if kind == "naive":
                times = list(pd.date_range(first, periods=steps + 1, freq=freq))
            elif kind == "local" and freq == "D":
                # The first moment of each day
                times = [first_moment(d, zone) for d in pd.date_range(first, periods=steps + 1)]
            else:
                start = first.tz_localize(zone)
                step = timedelta(seconds=seconds)
                times = [start + i * step for i in range(steps + 1)]
                if kind == "utc":
                    times = [t.tz_convert("UTC") for t in times]
            for start, end in itertools.pairwise(times):
                interval = seconds if with_interval else None
                arguments: dict[str, Any] = {"start": start, "end": end, "interval": interval}
                if kind != "naive" and (occurs_twice(start, zone) or occurs_twice(end, zone)):
                    with pytest.raises(ValueError, match="occurs twice"):
                        c.read(["T1"], read_type=read_type, **arguments)
                    rejected += 1
                else:
                    c.read(["T1"], read_type=read_type, **arguments)

    # The exception: timezone-aware times in the repeated autumn hour
    autumn = day in ("2026-10-25", "2025-04-05")
    assert (rejected > 0) == (autumn and kind != "naive")
