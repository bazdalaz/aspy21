"""Settings of the client that must reach the requests: the timeout and the server's time."""

from __future__ import annotations

import xml.etree.ElementTree as ET

import httpx
import numpy as np
import pandas as pd
import pytest

from aspy21 import AspenClient, IncludeFields, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SQL_URL = f"{BASE_URL}/SQL"


@pytest.mark.parametrize(
    ("settings", "seconds"),
    [
        ({}, 30.0),
        ({"timeout": 7.5}, 7.5),
        ({"timeout": 60}, 60),
        ({"timeout": 0.5}, 0.5),
        ({"timeout": np.int64(60)}, 60),
        ({"timeout": None}, None),
        ({"timeout": httpx.Timeout(45.0)}, 45.0),
    ],
)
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

    # Three reads with one look-up of the definition, Browse and the descriptions
    expected = dict.fromkeys(("connect", "read", "write", "pool"), seconds)
    # Connecting has a limit of its own, unless the caller decides about every part
    if isinstance(settings.get("timeout", 30.0), (int, float, np.integer)):
        expected["connect"] = min(seconds, 10)
    assert [call.request.extensions["timeout"] for call in mock_api.calls] == [expected] * 6


# 20:30:40 in UTC, which the patched clock takes as the time of this machine
NOW = pd.Timestamp("2025-06-30T20:30:40.7Z")


@pytest.mark.usefixtures("definitions_known")
@pytest.mark.parametrize(
    ("server_timezone", "start", "end"),
    [
        (None, "30-Jun-25 20:00:00", "30-Jun-25 20:30:40"),
        ("Pacific/Kiritimati", "01-Jul-25 10:00:00", "01-Jul-25 10:30:40"),
        ("America/Los_Angeles", "30-Jun-25 13:00:00", "30-Jun-25 13:30:40"),
    ],
)
def test_omitted_end_is_the_time_of_the_server(mock_api, monkeypatch, server_timezone, start, end):
    given = pd.to_datetime(start, format="%d-%b-%y %H:%M:%S")
    monkeypatch.setattr(
        "aspy21.client.current_time", lambda tz: NOW.tz_convert(tz or "UTC").tz_localize(None)
    )
    mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=httpx.Response(200, json={"data": {"tags": [{"t": "T1"}]}})
    )
    route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[]))

    with AspenClient(BASE_URL, datasource="IP21", server_timezone=server_timezone) as c:
        c.read(["T1"], start=given, read_type=ReaderType.RAW)
        c.read(["T1"], start=given, read_type=ReaderType.AVG)
        c.search("T1", start=given, read_type=ReaderType.RAW)

    raw, average, hybrid = (
        ET.fromstring(call.request.content.decode()).text or "" for call in route.calls
    )
    assert f"ts between '{start}' and '{end}'" in raw
    assert f"ts BETWEEN '{start}' AND '{end}' AND period = 18400" in average
    assert hybrid == raw


def test_timeout_with_parts_is_kept(mock_api):
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[]))
    timeout = httpx.Timeout(300.0, connect=20.0)

    with AspenClient(BASE_URL, datasource="IP21", timeout=timeout) as c:
        c.read(["T1"])

    sent = mock_api.calls[0].request.extensions["timeout"]
    assert sent == {"connect": 20.0, "read": 300.0, "write": 300.0, "pool": 300.0}


def test_timeout_of_a_provided_client_is_kept(mock_api):
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[]))

    with (
        httpx.Client(timeout=60.0) as http,
        AspenClient(BASE_URL, datasource="IP21", http_client=http) as c,
    ):
        c.read(["T1"])

    sent = mock_api.calls[0].request.extensions["timeout"]
    assert sent == dict.fromkeys(("connect", "read", "write", "pool"), 60.0)
