"""Settings of the client that must reach the requests: the timeout and the server's time."""

from __future__ import annotations

import xml.etree.ElementTree as ET

import httpx
import pandas as pd
import pytest

from aspy21 import AspenClient, IncludeFields, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SQL_URL = f"{BASE_URL}/SQL"


@pytest.mark.parametrize(("settings", "seconds"), [({}, 30.0), ({"timeout": 7.5}, 7.5)])
def test_timeout_applies_to_every_request(mock_api, settings, seconds):
    mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=httpx.Response(200, json={"data": {"tags": [{"t": "T1"}]}})
    )
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[]))

    with AspenClient(BASE_URL, datasource="IP21", **settings) as c:
        c.read(["T1"])
        c.read(["T1"], start="2025-01-01")
        c.read(["T1"], start="2025-01-01", read_type=ReaderType.AVG)
        c.search("T1", include=IncludeFields.DESCRIPTION)

    expected = dict.fromkeys(("connect", "read", "write", "pool"), seconds)
    assert [call.request.extensions["timeout"] for call in mock_api.calls] == [expected] * 5


# 20:30:40 in UTC, which the patched clock takes as the time of this machine
NOW = pd.Timestamp("2025-06-30T20:30:40.7Z")


@pytest.mark.parametrize(
    ("server_timezone", "start", "end"),
    [
        (None, "30-Jun-25 20:00:00", "30-Jun-25 20:30:40"),
        ("Pacific/Kiritimati", "01-Jul-25 10:00:00", "01-Jul-25 10:30:40"),
        ("America/Los_Angeles", "30-Jun-25 13:00:00", "30-Jun-25 13:30:40"),
    ],
)
def test_omitted_end_is_the_time_of_the_server(mock_api, monkeypatch, server_timezone, start, end):
    monkeypatch.setattr(
        "aspy21.client.server_now", lambda tz: NOW.tz_convert(tz or "UTC").tz_localize(None)
    )
    mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=httpx.Response(200, json={"data": {"tags": [{"t": "T1"}]}})
    )
    route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[]))

    with AspenClient(BASE_URL, datasource="IP21", server_timezone=server_timezone) as c:
        c.read(["T1"], start=start, read_type=ReaderType.RAW)
        c.read(["T1"], start=start, read_type=ReaderType.AVG)
        c.search("T1", start=start, read_type=ReaderType.RAW)

    raw, average, hybrid = (
        ET.fromstring(call.request.content.decode()).text or "" for call in route.calls
    )
    assert f"ts between '{start}' and '{end}'" in raw
    assert f"ts BETWEEN '{start}' AND '{end}' AND period = 18400" in average
    assert hybrid == raw
