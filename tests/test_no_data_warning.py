"""One warning per read names the tags that are not in the result."""

from __future__ import annotations

import logging
import re

import httpx
import pytest

from aspy21 import AspenClient, OutputFormat, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SPAN = {"start": "2025-01-01 00:00:00", "end": "2025-01-01 01:00:00"}
KINDS = {
    "RAW": {**SPAN, "read_type": ReaderType.RAW},
    "INT": {**SPAN, "read_type": ReaderType.INT},
    "AVG": {**SPAN, "read_type": ReaderType.AVG},
    "SNAPSHOT": {},
}
NO_ROWS = [
    pytest.param({"content": b""}, id="empty-body"),
    pytest.param({"json": []}, id="empty-list"),
    pytest.param({"json": {"data": {"result": {"er": 0, "ec": 0, "es": ""}}}}, id="result"),
]

pytestmark = [
    pytest.mark.usefixtures("definitions_known"),
    pytest.mark.parametrize("output", list(OutputFormat)),
]


@pytest.fixture
def client(caplog):
    caplog.set_level(logging.WARNING)
    with AspenClient(BASE_URL, datasource="IP21", cache=True) as c:
        yield c


def answer(mock_api, kind: str, values: dict[str, object]):
    """Mock a server that has these values, one for each tag."""

    def reply(request: httpx.Request) -> httpx.Response:
        asked = set(re.findall(r"'(T\d+)'", request.content.decode()))
        rows = []
        for name, value in values.items():
            if name in asked:
                ts = {} if kind == "SNAPSHOT" else {"ts": "2025-01-01T00:30:00Z"}
                field = {"SNAPSHOT": "name->ip_input_value", "AVG": "avg"}.get(kind, "value")
                rows.append({**ts, "name": name, field: value})
        return httpx.Response(200, json=rows)

    return mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=reply)


@pytest.mark.parametrize("kind", KINDS)
def test_names_the_missing_tags(mock_api, client, caplog, kind, output):
    answer(mock_api, kind, {"T1": 1.0, "T2": 2.0})
    client.read(["T1", "T2"], output=output, **KINDS[kind])
    assert caplog.messages == []
    client.read(["T1", "T9", "T2"], output=output, **KINDS[kind])
    assert caplog.messages == ["No data for T9"]
    caplog.clear()
    client.read([f"T{i}" for i in range(1, 18)], output=output, **KINDS[kind])
    assert caplog.messages == ["No data for T3, T4, T5 and 12 more"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("body", NO_ROWS)
def test_one_warning_for_an_empty_read(mock_api, client, caplog, kind, body, output):
    mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, **body))
    assert len(client.read(["T1", "T2"], output=output, **KINDS[kind])) == 0
    assert caplog.messages == ["No data for T1, T2"]


@pytest.mark.parametrize("kind", KINDS)
def test_only_missing_values(mock_api, client, caplog, kind, output):
    """Such a tag has a column of NaN in a DataFrame, but no record in JSON."""
    answer(mock_api, kind, {"T1": 1.0, "T2": None})
    client.read(["T1", "T2"], output=output, **KINDS[kind])
    in_result = output is OutputFormat.DATAFRAME and kind != "AVG"
    assert caplog.messages == ([] if in_result else ["No data for T2"])


@pytest.mark.parametrize("kind", ["RAW", "AVG"])
def test_repeated_on_a_cache_hit(mock_api, client, caplog, kind, output):
    route = answer(mock_api, kind, {"T1": 1.0})
    for _ in range(3):
        client.read(["T1", "T2"], output=output, **KINDS[kind])
    assert route.call_count == 1
    assert caplog.messages == ["No data for T2"] * 3


def test_tags_read_again_after_a_cut_result(mock_api, client, caplog, output):
    """The re-reads of a row limit report nothing on their own."""
    answer(mock_api, "RAW", {"T1": 1.0, "T3": 1.0})
    client.read(["T1", "T2", "T3"], output=output, limit=1, **KINDS["RAW"])
    assert [m for m in caplog.messages if "No data" in m] == ["No data for T2"]


def test_periods_without_a_value_give_one_warning(mock_api, client, caplog, output):
    rows = [
        {"ts": f"2025-01-01T00:{minute}:00Z", "name": name, "avg": value}
        for name in ("T1", "T2")
        for minute, value in (("10", None), ("20", 1.5))
    ]
    mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=rows))
    client.read(["T1", "T2"], output=output, **KINDS["AVG"])
    assert caplog.messages == ["Skipped 2 record(s) without a value for T1, T2"]


def test_search_without_a_match_is_no_warning(mock_api, client, caplog, output):
    nothing = {"data": {"result": {"er": 0, "ec": 0, "es": ""}}}
    mock_api.get(f"{BASE_URL}/Browse").mock(return_value=httpx.Response(200, json=nothing))
    mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, content=b""))
    assert client.search("X*") == []
    assert client.search(description="x") == []
    assert len(client.search("X*", output=output, **SPAN)) == 0
    assert caplog.messages == []
