"""Tests for the start and end arguments of read(), search() and invalidate_cache()."""

import re
import warnings
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pandas as pd
import pytest

from aspy21 import AspenClient, ReaderType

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
    np.datetime64("NaT"),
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
