import xml.etree.ElementTree as ET
from datetime import datetime
from typing import cast

import httpx
import pandas as pd
import pytest

from aspy21 import AspenClient, AspenSqlError, IncludeFields, OutputFormat, ReaderType


def test_read_basic(mock_api):
    # Mock the SQL API response format
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"ts": "2025-06-20T08:00:00.000000Z", "name": "TEMP_201", "value": 3.0},
                {"ts": "2025-06-20T09:00:00.000000Z", "name": "TEMP_201", "value": 3.5},
            ],
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    df = c.read(
        ["TEMP_201"],
        start="2025-06-20 08:00:00",
        end="2025-06-20 09:00:00",
        interval=600,
        read_type=ReaderType.RAW,
        output=OutputFormat.DATAFRAME,
    )
    assert isinstance(df, pd.DataFrame)
    assert "TEMP_201" in df.columns
    assert df.shape[0] == 2
    c.close()


def test_limit_enforced_single_tag(mock_api):
    """Ensure limit limits the number of rows returned per tag."""
    route = mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL")
    route.mock(
        return_value=httpx.Response(
            200,
            json=[
                {"ts": "2025-06-20T11:00:00.000Z", "name": "TAG1", "value": 1.0, "status": 8},
                {"ts": "2025-06-20T11:30:00.000Z", "name": "TAG1", "value": 2.0, "status": 8},
                {"ts": "2025-06-20T12:00:00.000Z", "name": "TAG1", "value": 3.0, "status": 8},
            ],
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    df = c.read(
        tags=["TAG1"],
        start="2025-06-20 08:00:00",
        end="2025-06-20 09:00:00",
        read_type=ReaderType.RAW,
        limit=2,
        include=IncludeFields.STATUS,
        output=OutputFormat.DATAFRAME,
    )

    assert isinstance(df, pd.DataFrame)
    assert len(df) == 2
    assert list(df.columns) == ["TAG1", "TAG1_status"]
    c.close()


def test_api_error_response(mock_api):
    """Test handling of API error responses."""
    # Mock API returning an error in the sample
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "samples": [
                            {"er": 1, "es": "Tag not found"},
                        ]
                    }
                ]
            },
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # Not a history response: raised, not mistaken for "no data"
    with pytest.raises(AspenSqlError, match="Unexpected history SQL response"):
        c.read(
            tags=["INVALID_TAG"],
            start="2025-06-20 08:00:00",
            end="2025-06-20 09:00:00",
            read_type=ReaderType.RAW,
            output=OutputFormat.DATAFRAME,
        )
    c.close()


@pytest.mark.usefixtures("definitions_known")
def test_snapshot_read_uses_sql(mock_api, monkeypatch):
    """Test that snapshot reads use SQL endpoint without start/end."""
    route = mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL")
    route.mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "name": "VALVE_1.PV",
                    "name->ip_description": "Level Indicator",
                    "name->ip_input_value": 12.5,
                },
                {
                    "name": "PRESS_1.PV",
                    "name->ip_description": "Pump Speed",
                    "name->ip_input_value": 74.0,
                },
            ],
        )
    )

    frozen_time = pd.Timestamp("2025-06-20 09:00:00")
    monkeypatch.setattr("aspy21.readers.snapshot_reader.current_time", lambda tz: frozen_time)

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    df = c.read(
        tags=["VALVE_1.PV", "PRESS_1.PV"],
        start=None,
        end=None,
        read_type=ReaderType.SNAPSHOT,
        include=IncludeFields.DESCRIPTION,
        output=OutputFormat.DATAFRAME,
    )

    assert route.called
    assert isinstance(df, pd.DataFrame)
    df = cast(pd.DataFrame, df)
    assert list(df.index) == [frozen_time]
    request_body = route.calls.last.request.content.decode("utf-8")
    assert (
        "Select name, name->ip_description, name->ip_input_value, name->ip_input_quality "
        "from all_records where name in ('VALVE_1.PV', 'PRESS_1.PV')"
    ) in request_body
    assert df.loc[frozen_time, "VALVE_1.PV"] == 12.5
    assert df.loc[frozen_time, "PRESS_1.PV"] == 74.0
    c.close()


def test_read_without_range_defaults_to_snapshot(mock_api, monkeypatch):
    """Missing start/end should automatically fall back to snapshot query."""
    route = mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL")
    route.mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "name": "TAG1",
                    "name->ip_description": "Auto snapshot",
                    "name->ip_input_value": 11.0,
                    "name->ip_input_quality": 192,
                }
            ],
        )
    )

    frozen_time = pd.Timestamp("2025-06-20 10:15:30")
    monkeypatch.setattr("aspy21.readers.snapshot_reader.current_time", lambda tz: frozen_time)

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    df = c.read(["TAG1"], output=OutputFormat.DATAFRAME)

    assert route.called
    assert isinstance(df, pd.DataFrame)
    df = cast(pd.DataFrame, df)
    assert list(df.index) == [frozen_time]
    assert df.loc[frozen_time, "TAG1"] == 11.0
    c.close()


def test_read_without_range_snapshot_disallows_status(mock_api, monkeypatch):
    """Snapshot fallback should include quality when include=IncludeFields.STATUS."""
    route = mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL")
    route.mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "name": "TAG1",
                    "name->ip_description": "Auto snapshot",
                    "name->ip_input_value": 22.5,
                    "name->ip_input_quality": 128,
                }
            ],
        )
    )

    frozen_time = pd.Timestamp("2025-06-20 11:00:00")
    monkeypatch.setattr("aspy21.readers.snapshot_reader.current_time", lambda tz: frozen_time)

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    df = c.read(["TAG1"], include=IncludeFields.STATUS, output=OutputFormat.DATAFRAME)

    assert route.called
    assert isinstance(df, pd.DataFrame)
    df = cast(pd.DataFrame, df)
    assert df.loc[frozen_time, "TAG1"] == 22.5
    assert df.loc[frozen_time, "TAG1_status"] == 128

    # Verify JSON output also includes status field
    data_json = c.read(["TAG1"], include=IncludeFields.STATUS, output=OutputFormat.JSON)
    assert isinstance(data_json, list)
    assert data_json
    record = data_json[0]
    assert record["tag"] == "TAG1"
    assert record["value"] == 22.5
    assert record["status"] == 128
    assert isinstance(record["timestamp"], str)
    timestamp_str = cast(str, record["timestamp"])
    dt_value = cast(datetime, frozen_time.to_pydatetime())
    assert timestamp_str == dt_value.isoformat()
    c.close()


def test_sql_multi_tag_read_dataframe(mock_api):
    """RAW reads with datasource should use SQL endpoint and merge columns."""
    route = mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL")
    route.mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "ts": "2025-06-20T08:00:00.000000Z",
                    "name": "TAG1",
                    "name->ip_description": "Tag 1 desc",
                    "value": 1.2,
                    "status": 0,
                },
                {
                    "ts": "2025-06-20T08:00:00.000000Z",
                    "name": "TAG2",
                    "name->ip_description": "Tag 2 desc",
                    "value": 5.5,
                    "status": 8,
                },
            ],
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    df = c.read(
        ["TAG1", "TAG2"],
        start="2025-06-20 08:00:00",
        end="2025-06-20 09:00:00",
        read_type=ReaderType.RAW,
        include=IncludeFields.ALL,
        output=OutputFormat.DATAFRAME,
    )

    assert route.called
    assert isinstance(df, pd.DataFrame)
    df = cast(pd.DataFrame, df)
    assert list(df.columns) == [
        "TAG1",
        "TAG1_description",
        "TAG1_status",
        "TAG2",
        "TAG2_description",
        "TAG2_status",
    ]
    # Server-local wall-clock time; the "Z" from the server is not a real UTC marker
    ts = pd.Timestamp("2025-06-20T08:00:00")
    assert df.loc[ts, "TAG1"] == 1.2
    assert df.loc[ts, "TAG2"] == 5.5
    assert df.loc[ts, "TAG1_status"] == 0
    assert df.loc[ts, "TAG2_status"] == 8
    c.close()


def test_datasource_parameter(mock_api):
    """Every request of a RAW read names the datasource."""
    # RAW reads with datasource use SQL endpoint
    route = mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL")
    route.mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "ts": "2025-06-20T08:00:00",
                    "name": "TAG1",
                    "value": 1.0,
                }
            ],
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="MY_DATASOURCE",
    )

    df = c.read(
        tags=["TAG1"],
        start="2025-06-20 08:00:00",
        end="2025-06-20 09:00:00",
        read_type=ReaderType.RAW,
        output=OutputFormat.DATAFRAME,
    )

    # The history request and the look-up of the tag's definition both name the datasource
    queries = [ET.fromstring(call.request.content.decode()) for call in route.calls]
    assert [(query.get("g"), query.get("ds")) for query in queries] == [
        ("aspy21_history", "MY_DATASOURCE"),
        ("aspy21_definitions", "MY_DATASOURCE"),
    ]
    assert isinstance(df, pd.DataFrame)
    c.close()


def test_empty_response(mock_api):
    """Test handling of empty response from API."""
    # Mock API returning no records
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(200, json=[])
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    df = c.read(
        tags=["TAG1"],
        start="2025-06-20 08:00:00",
        end="2025-06-20 09:00:00",
        read_type=ReaderType.RAW,
        output=OutputFormat.DATAFRAME,
    )

    # Should return empty DataFrame
    assert isinstance(df, pd.DataFrame)
    assert df.empty
    c.close()


def test_snapshot_sql_empty_response(mock_api):
    """Snapshot SQL returning no data should yield empty DataFrame."""
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(200, json=[])
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    df = c.read(
        tags=["TAG1"],
        read_type=ReaderType.SNAPSHOT,
        output=OutputFormat.DATAFRAME,
    )

    assert isinstance(df, pd.DataFrame)
    df = cast(pd.DataFrame, df)
    assert df.empty
    c.close()


def test_search_by_tag_pattern(mock_api):
    """Test searching tags by name pattern with wildcards."""
    # Mock Browse endpoint (GET request)
    mock_api.get("https://aspen.local/ProcessData/AtProcessDataREST.dll/Browse").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "tags": [
                        {"t": "TEMP_101", "n": "Reactor temperature"},
                        {"t": "TEMP_102", "n": "Feed temperature"},
                        {"t": "TEMP_103", "n": "Product temperature"},
                    ]
                }
            },
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # Search with wildcard and get descriptions
    results_raw = c.search("TEMP*", include=IncludeFields.DESCRIPTION)
    # Type narrowing: include=DESCRIPTION guarantees list[dict[str, str]]
    assert isinstance(results_raw, list) and (not results_raw or isinstance(results_raw[0], dict))
    results: list[dict[str, str]] = results_raw  # type: ignore[assignment]

    assert isinstance(results, list)
    assert len(results) == 3
    assert all("name" in tag and "description" in tag for tag in results)
    assert results[0]["name"] == "TEMP_101"
    assert results[0]["description"] == "Reactor temperature"
    c.close()


def test_search_by_description(mock_api):
    """Test searching tags by description using SQL endpoint."""
    # Mock SQL endpoint (POST request with XML) - uses actual Aspen SQL response format
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "g": "aspy21_search",
                        "r": "D",
                        "cols": [
                            {"i": 0, "n": "name"},
                            {"i": 1, "n": "d"},
                            {"i": 2, "n": "name->ip_input_value"},
                        ],
                        "rows": [
                            {
                                "fld": [
                                    {"i": 0, "v": "TEMP_101"},
                                    {"i": 1, "v": "Reactor temperature"},
                                    {"i": 2, "v": "25.5"},
                                ]
                            },
                            {
                                "fld": [
                                    {"i": 0, "v": "PRESS_101"},
                                    {"i": 1, "v": "Reactor pressure"},
                                    {"i": 2, "v": "101.3"},
                                ]
                            },
                        ],
                    }
                ]
            },
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # Search by description - should use SQL endpoint and return descriptions
    results_raw = c.search(description="reactor", include=IncludeFields.DESCRIPTION)
    # Type narrowing: include=DESCRIPTION guarantees list[dict[str, str]]
    assert isinstance(results_raw, list) and (not results_raw or isinstance(results_raw[0], dict))
    results: list[dict[str, str]] = results_raw  # type: ignore[assignment]

    assert len(results) == 2
    assert results[0]["name"] == "TEMP_101"
    assert results[0]["description"] == "Reactor temperature"
    assert results[1]["name"] == "PRESS_101"
    assert results[1]["description"] == "Reactor pressure"
    c.close()


def test_search_by_description_escapes_quotes(mock_api):
    """Test that quotes in search input are escaped in the SQL sent to the server."""
    route = mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(200, json={"data": [{"rows": []}]})
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    c.search(tag="T'*", description="O'Brien' or '1'='1")

    request_body = route.calls.last.request.content.decode()
    assert "d like '%O''Brien'' or ''1''=''1%'" in request_body
    assert "name like 'T''%'" in request_body
    c.close()


def test_search_combined_filters(mock_api):
    """Test searching with both tag pattern and description using SQL endpoint."""
    # Mock SQL endpoint (POST request) - SQL WHERE clause filters server-side
    # So the mock should only return records matching BOTH name like 'AI_1%' AND d like '%reactor%'
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "g": "aspy21_search",
                        "r": "D",
                        "cols": [
                            {"i": 0, "n": "name"},
                            {"i": 1, "n": "d"},
                            {"i": 2, "n": "name->ip_input_value"},
                        ],
                        "rows": [
                            {
                                "fld": [
                                    {"i": 0, "v": "AI_101"},
                                    {"i": 1, "v": "Reactor temperature"},
                                    {"i": 2, "v": "25.5"},
                                ]
                            },
                            {
                                "fld": [
                                    {"i": 0, "v": "AI_102"},
                                    {"i": 1, "v": "Reactor pressure"},
                                    {"i": 2, "v": "101.3"},
                                ]
                            },
                            # AI_201 excluded - doesn't match name like 'AI_1%'
                        ],
                    }
                ]
            },
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # Search with both filters - SQL WHERE clause filters server-side
    results_raw = c.search("AI_1*", description="reactor", include=IncludeFields.DESCRIPTION)
    # Type narrowing: include=DESCRIPTION guarantees list[dict[str, str]]
    assert isinstance(results_raw, list) and (not results_raw or isinstance(results_raw[0], dict))
    results: list[dict[str, str]] = results_raw  # type: ignore[assignment]

    assert len(results) == 2
    assert all("AI_1" in tag["name"] for tag in results)
    assert all("reactor" in tag["description"].lower() for tag in results)
    c.close()


def test_search_case_insensitive(mock_api):
    """Test case-insensitive search by description."""
    # Mock SQL endpoint for description search
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "g": "aspy21_search",
                        "r": "D",
                        "cols": [
                            {"i": 0, "n": "name"},
                            {"i": 1, "n": "d"},
                            {"i": 2, "n": "name->ip_input_value"},
                        ],
                        "rows": [
                            {
                                "fld": [
                                    {"i": 0, "v": "Temperature_101"},
                                    {"i": 1, "v": "Reactor Temp"},
                                    {"i": 2, "v": "25.5"},
                                ]
                            },
                            {
                                "fld": [
                                    {"i": 0, "v": "PRESSURE_101"},
                                    {"i": 1, "v": "Reactor Press"},
                                    {"i": 2, "v": "101.3"},
                                ]
                            },
                        ],
                    }
                ]
            },
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # Search with lowercase description (should use SQL endpoint)
    results_raw = c.search(description="REACTOR", include=IncludeFields.DESCRIPTION)
    # Type narrowing: include=DESCRIPTION guarantees list[dict[str, str]]
    assert isinstance(results_raw, list) and (not results_raw or isinstance(results_raw[0], dict))
    results: list[dict[str, str]] = results_raw  # type: ignore[assignment]

    assert len(results) == 2  # Case-insensitive match
    c.close()


def test_search_empty_results(mock_api):
    """Test search returning no results."""
    # Mock Browse endpoint returning no tags (GET request)
    mock_api.get("https://aspen.local/ProcessData/AtProcessDataREST.dll/Browse").mock(
        return_value=httpx.Response(
            200,
            json={"data": {"tags": []}},
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    results = c.search(tag="NONEXISTENT*")

    assert isinstance(results, list)
    assert len(results) == 0
    c.close()


def test_search_return_desc_false(mock_api):
    """Test searching with return_desc=False returns just tag names."""
    # Mock Browse endpoint (GET request)
    mock_api.get("https://aspen.local/ProcessData/AtProcessDataREST.dll/Browse").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "tags": [
                        {"t": "TEMP_101", "n": "Reactor temperature"},
                        {"t": "TEMP_102", "n": "Feed temperature"},
                    ]
                }
            },
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # Search with default include=NONE - should return list of strings
    results_raw = c.search("TEMP*")
    # Type narrowing: include=NONE (default) guarantees list[str]
    assert isinstance(results_raw, list) and (not results_raw or isinstance(results_raw[0], str))
    results: list[str] = results_raw  # type: ignore[assignment]

    assert isinstance(results, list)
    assert len(results) == 2
    assert results[0] == "TEMP_101"
    assert results[1] == "TEMP_102"
    # Verify they are strings, not dicts
    assert isinstance(results[0], str)
    c.close()


def test_search_by_tag_only(mock_api):
    """Test that search() can search by tag without description using Browse endpoint."""
    # Mock Browse endpoint (GET request)
    mock_api.get("https://aspen.local/ProcessData/AtProcessDataREST.dll/Browse").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "tags": [
                        {"t": "AI_101", "n": "Analog input 1"},
                        {"t": "AI_102", "n": "Analog input 2"},
                    ]
                }
            },
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # Search by tag only (should use Browse endpoint, not SQL)
    results_raw = c.search("AI*", include=IncludeFields.DESCRIPTION)
    # Type narrowing: include=DESCRIPTION guarantees list[dict[str, str]]
    assert isinstance(results_raw, list) and (not results_raw or isinstance(results_raw[0], dict))
    results: list[dict[str, str]] = results_raw  # type: ignore[assignment]

    assert len(results) == 2
    assert results[0]["name"] == "AI_101"
    c.close()


def test_search_requires_datasource():
    """Test that search() requires datasource to be configured."""
    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        # No datasource specified
    )

    # Should raise ValueError
    with pytest.raises(ValueError, match="Datasource is required for search"):
        c.search(tag="TEMP*")

    c.close()


def test_search_hybrid_mode_dataframe(mock_api):
    """Test hybrid search mode: search + read returning DataFrame."""
    # Mock Browse endpoint for search
    mock_api.get("https://aspen.local/ProcessData/AtProcessDataREST.dll/Browse").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "tags": [
                        {"t": "TEMP_101", "n": "Reactor temperature"},
                        {"t": "TEMP_102", "n": "Feed temperature"},
                    ]
                }
            },
        )
    )

    # Mock SQL endpoint for reading data (correct format)
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"ts": "2025-01-01T00:00:00Z", "name": "TEMP_101", "value": 25.5},
                {"ts": "2025-01-01T01:00:00Z", "name": "TEMP_101", "value": 26.0},
                {"ts": "2025-01-01T00:00:00Z", "name": "TEMP_102", "value": 30.0},
                {"ts": "2025-01-01T01:00:00Z", "name": "TEMP_102", "value": 30.5},
            ],
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # Hybrid mode: search for tags AND read their data
    result = c.search(
        "TEMP*",
        start="2025-01-01 00:00:00",
        end="2025-01-01 01:00:00",
        read_type=ReaderType.RAW,
        output=OutputFormat.DATAFRAME,
    )

    # Should return DataFrame with data for found tags
    assert isinstance(result, pd.DataFrame)
    df = cast(pd.DataFrame, result)
    assert "TEMP_101" in df.columns
    assert "TEMP_102" in df.columns
    assert len(df) == 2
    c.close()


def test_search_hybrid_mode_json(mock_api):
    """Test hybrid search mode: search + read returning JSON."""
    # Mock Browse endpoint for search
    mock_api.get("https://aspen.local/ProcessData/AtProcessDataREST.dll/Browse").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "tags": [
                        {"t": "TEMP_101", "n": "Reactor temperature"},
                    ]
                }
            },
        )
    )

    # Mock SQL endpoint for reading data
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"ts": "2025-01-01T00:00:00Z", "name": "TEMP_101", "value": 25.5},
            ],
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # Hybrid mode with JSON output (default)
    result = c.search(
        "TEMP*",
        start="2025-01-01 00:00:00",
        end="2025-01-01 01:00:00",
        read_type=ReaderType.RAW,
    )

    # Should return list of dicts
    assert isinstance(result, list)
    assert len(result) == 1
    record = result[0]
    assert isinstance(record, dict)
    assert record["tag"] == "TEMP_101"
    assert record["value"] == 25.5
    assert "timestamp" in record
    c.close()


@pytest.mark.usefixtures("definitions_known")
def test_search_hybrid_mode_with_description_filter(mock_api):
    """Test hybrid mode with description-based search (SQL endpoint)."""
    # Mock SQL endpoint for description search
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").side_effect = [
        # First call: search query
        httpx.Response(
            200,
            json={
                "data": [
                    {
                        "g": "aspy21_search",
                        "r": "D",
                        "cols": [
                            {"i": 0, "n": "name"},
                            {"i": 1, "n": "d"},
                        ],
                        "rows": [
                            {
                                "fld": [
                                    {"i": 0, "v": "REACTOR_TEMP"},
                                    {"i": 1, "v": "Main reactor temperature"},
                                ]
                            }
                        ],
                    }
                ]
            },
        ),
        # Second call: read query
        httpx.Response(
            200,
            json=[
                {"ts": "2025-01-01T00:00:00Z", "name": "REACTOR_TEMP", "value": 125.5},
            ],
        ),
    ]

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # Hybrid mode with description filter
    result = c.search(
        description="reactor",
        start="2025-01-01 00:00:00",
        end="2025-01-01 01:00:00",
        output=OutputFormat.DATAFRAME,
    )

    assert isinstance(result, pd.DataFrame)
    df = cast(pd.DataFrame, result)
    assert "REACTOR_TEMP" in df.columns
    c.close()


def test_search_hybrid_mode_empty_results(mock_api):
    """Test hybrid mode when search returns no tags."""
    # Mock Browse endpoint returning no tags
    mock_api.get("https://aspen.local/ProcessData/AtProcessDataREST.dll/Browse").mock(
        return_value=httpx.Response(
            200,
            json={"data": {"tags": []}},
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # Hybrid mode with no matching tags - should return empty DataFrame
    result = c.search(
        "NONEXISTENT*",
        start="2025-01-01 00:00:00",
        output=OutputFormat.DATAFRAME,
    )

    assert isinstance(result, pd.DataFrame)
    assert len(result) == 0

    # Same for JSON output
    result_json = c.search(
        "NONEXISTENT*",
        start="2025-01-01 00:00:00",
        output=OutputFormat.JSON,
    )

    assert isinstance(result_json, list)
    assert len(result_json) == 0
    c.close()


def test_search_hybrid_mode_with_include_all(mock_api):
    """Test hybrid mode with include=ALL (status + description)."""
    # Mock Browse endpoint
    mock_api.get("https://aspen.local/ProcessData/AtProcessDataREST.dll/Browse").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "tags": [
                        {"t": "TAG1", "n": "Tag description"},
                    ]
                }
            },
        )
    )

    # Mock SQL endpoint with status and description
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "ts": "2025-01-01T00:00:00Z",
                    "name": "TAG1",
                    "name->ip_description": "Tag description",
                    "value": 100.0,
                    "status": 8,
                }
            ],
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # Hybrid mode with include=ALL
    result = c.search(
        "TAG*",
        start="2025-01-01 00:00:00",
        include=IncludeFields.ALL,
        output=OutputFormat.JSON,
    )

    assert isinstance(result, list)
    assert len(result) == 1
    # Should include description and status
    record = result[0]
    assert isinstance(record, dict)
    assert "description" in record
    assert "status" in record
    assert record["tag"] == "TAG1"
    c.close()


def test_search_only_mode_vs_hybrid_mode(mock_api):
    """Test that search behaves differently in search-only vs hybrid mode."""
    # Mock Browse endpoint
    mock_api.get("https://aspen.local/ProcessData/AtProcessDataREST.dll/Browse").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "tags": [
                        {"t": "TAG1", "n": "Description 1"},
                        {"t": "TAG2", "n": "Description 2"},
                    ]
                }
            },
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # Search-only mode (no start) - returns list of tag names
    result_search_only = c.search("TAG*")

    assert isinstance(result_search_only, list)
    assert len(result_search_only) == 2
    # Default include=NONE returns strings
    assert isinstance(result_search_only[0], str)
    assert result_search_only[0] == "TAG1"

    c.close()


def test_context_manager_basic(mock_api):
    """Test context manager enters and exits properly."""
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"ts": "2025-06-20T11:00:00.000Z", "name": "TAG1", "value": 1.0, "status": 8},
            ],
        )
    )

    # Use context manager
    with AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    ) as client:
        assert client is not None
        df = client.read(
            tags=["TAG1"],
            start="2025-06-20 08:00:00",
            end="2025-06-20 09:00:00",
            read_type=ReaderType.RAW,
            output=OutputFormat.DATAFRAME,
        )
        assert isinstance(df, pd.DataFrame)
        assert not df.empty

    # Client should be closed after context manager exits
    # Verify by checking that the underlying httpx client is closed
    assert client._client.is_closed


def test_context_manager_returns_self():
    """Test that __enter__ returns self."""
    client = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # __enter__ should return the client itself
    returned = client.__enter__()
    assert returned is client

    client.close()


def test_read_as_df_empty_response(mock_api):
    """Test output=OutputFormat.JSON with empty response returns empty list."""
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(200, json=[])
    )

    with AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    ) as client:
        data = client.read(
            tags=["TAG1"],
            start="2024-01-01 12:00:00",
            end="2024-01-01 13:00:00",
            read_type=ReaderType.RAW,
            output=OutputFormat.JSON,
        )

        # Should return empty list
        assert isinstance(data, list)
        assert len(data) == 0


def test_aggregates_min_read(mock_api):
    """Test MIN read type."""
    # Mock SQL endpoint for aggregates query
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "min": 10.5},
            ],
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    result = c.read(
        ["TAG1"],
        start="2025-01-01 00:00:00",
        end="2025-01-02 00:00:00",
        read_type=ReaderType.MIN,
        output=OutputFormat.JSON,
    )

    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0]["tag"] == "TAG1"
    assert result[0]["value"] == 10.5
    c.close()


def test_aggregates_max_read(mock_api):
    """Test MAX read type."""
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "max": 99.5},
            ],
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    result = c.read(
        ["TAG1"],
        start="2025-01-01 00:00:00",
        end="2025-01-02 00:00:00",
        read_type=ReaderType.MAX,
        output=OutputFormat.DATAFRAME,
    )

    assert isinstance(result, pd.DataFrame)
    df = cast(pd.DataFrame, result)
    assert "TAG1" in df.columns
    assert df.loc[df.index[0], "TAG1"] == 99.5
    c.close()


def test_aggregates_avg_read(mock_api):
    """Test AGG_AVG read type."""
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "avg": 55.0},
            ],
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    result = c.read(
        ["TAG1"],
        start="2025-01-01 00:00:00",
        end="2025-01-02 00:00:00",
        read_type=ReaderType.AVG,
        output=OutputFormat.JSON,
    )

    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0]["value"] == 55.0
    c.close()


def test_aggregates_rng_read(mock_api):
    """Test RNG (range) read type."""
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "rng": 89.0},
            ],
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    result = c.read(
        ["TAG1"],
        start="2025-01-01 00:00:00",
        end="2025-01-02 00:00:00",
        read_type=ReaderType.RNG,
        output=OutputFormat.JSON,
    )

    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0]["value"] == 89.0
    c.close()


def test_aggregates_multiple_tags(mock_api):
    """Test aggregates with multiple tags."""
    mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "min": 10.5},
                {"ts": "2025-01-01T00:00:00Z", "name": "TAG2", "min": 20.5},
            ],
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    result = c.read(
        ["TAG1", "TAG2"],
        start="2025-01-01 00:00:00",
        end="2025-01-02 00:00:00",
        read_type=ReaderType.MIN,
        output=OutputFormat.DATAFRAME,
    )

    assert isinstance(result, pd.DataFrame)
    df = cast(pd.DataFrame, result)
    assert "TAG1" in df.columns
    assert "TAG2" in df.columns
    c.close()


def test_aggregates_period_calculation(mock_api):
    """Test that aggregates queries calculate period correctly in tenths of seconds."""
    # Capture the actual request
    route = mock_api.post("https://aspen.local/ProcessData/AtProcessDataREST.dll/SQL")
    route.mock(
        return_value=httpx.Response(
            200,
            json=[
                {"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "min": 10.5},
            ],
        )
    )

    c = AspenClient(
        base_url="https://aspen.local/ProcessData/AtProcessDataREST.dll",
        timeout=2,
        verify_ssl=False,
        datasource="IP21",
    )

    # Read with 24-hour period
    c.read(
        ["TAG1"],
        start="2025-01-01 00:00:00",
        end="2025-01-02 00:00:00",
        read_type=ReaderType.AVG,
        include=IncludeFields.DESCRIPTION,
        output=OutputFormat.JSON,
    )

    # Verify the request was made
    assert route.called
    request = route.calls.last.request
    request_body = request.content.decode("utf-8")

    # Parse the XML to get the SQL
    import xml.etree.ElementTree as ET

    root = ET.fromstring(request_body)
    sql_query = root.text

    # Check that period is in tenths of seconds, not HH:MM format
    # 24 hours = 24*60*60*10 = 864000 tenths of seconds
    assert sql_query is not None, "SQL query should not be None"
    assert "period = 864000" in sql_query, f"Expected 'period = 864000' in SQL: {sql_query}"
    assert "period = '24:00'" not in sql_query, f"Should not use HH:MM format: {sql_query}"

    c.close()


BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"


def _browse_response(*names: str) -> httpx.Response:
    return httpx.Response(200, json={"data": {"tags": [{"t": n, "n": ""} for n in names]}})


def _sql_search_response(*rows: tuple[str, str]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "data": [
                {
                    "rows": [
                        {"fld": [{"i": 0, "v": name}, {"i": 1, "v": desc}, {"i": 2, "v": "1"}]}
                        for name, desc in rows
                    ]
                }
            ]
        },
    )


def _search_client() -> AspenClient:
    return AspenClient(base_url=BASE_URL, timeout=2, verify_ssl=False, datasource="IP21")


@pytest.mark.parametrize(
    ("pattern", "case_sensitive", "expected"),
    [
        ("FIC_101", False, ["FIC_101", "XFIC_101.PV"]),  # substring, _ literal
        ("fic_1*", False, ["FIC_101", "FIC_102"]),  # wildcards: anchored, any case
        ("fic_1*", True, []),  # names are stored upper case
        ("FIC_1*", True, ["FIC_101", "FIC_102"]),
        ("FIC?101", False, ["FIC_101", "FICX101"]),
    ],
)
def test_search_browse_filters_by_pattern(mock_api, pattern, case_sensitive, expected):
    """Browse results are filtered client-side with the documented pattern rule."""
    route = mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=_browse_response("FIC_101", "FIC_102", "FICX101", "XFIC_101.PV")
    )

    with _search_client() as c:
        assert c.search(pattern, case_sensitive=case_sensitive) == expected

    # A pattern without wildcards is sent wrapped in *...*, others as given
    # ? is widened to * because Browse does not treat ? as a wildcard
    sent = pattern if "*" in pattern or "?" in pattern else f"*{pattern}*"
    assert f"tag={sent.replace('?', '*')}&" in str(route.calls.last.request.url)


def test_search_sql_drops_rows_that_only_like_matched(mock_api):
    """The client filter is the exact rule, also if LIKE returned more."""
    route = mock_api.post(f"{BASE_URL}/SQL").mock(
        return_value=_sql_search_response(
            ("FIC_101", "Valve 50% open"),
            ("FICX101", "Valve 50% open"),  # _ matched X
            ("FIC_101.B", "Valve 500 open"),  # % matched 0
        )
    )

    with _search_client() as c:
        assert c.search("FIC_101", description="50%") == ["FIC_101"]

    body = route.calls.last.request.content.decode()
    assert "d like '%50!%%' escape '!'" in body
    assert "name like '%FIC!_101%' escape '!'" in body


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("pump*", ["P1"]),  # starts with
        ("*pump", ["P2"]),  # ends with
        ("PUMP", ["P1", "P2", "P3"]),  # substring, case-insensitive
    ],
)
def test_search_sql_description_rule(mock_api, description, expected):
    mock_api.post(f"{BASE_URL}/SQL").mock(
        return_value=_sql_search_response(
            ("P1", "Pump motor"), ("P2", "Main pump"), ("P3", "Old pump motor")
        )
    )

    with _search_client() as c:
        assert c.search(description=description) == expected


def test_search_sql_case_sensitive_applies_to_tag(mock_api):
    mock_api.post(f"{BASE_URL}/SQL").mock(
        return_value=_sql_search_response(("FIC101", "Flow"), ("fic102", "Flow"))
    )

    with _search_client() as c:
        assert c.search("FIC*", description="flow") == ["FIC101", "fic102"]
        assert c.search("FIC*", description="flow", case_sensitive=True) == ["FIC101"]


def test_search_hybrid_limit_is_rows_per_tag(mock_api):
    """In hybrid mode limit caps rows per tag, not the number of tags read."""
    browse = mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=_browse_response("FIC101", "FIC102")
    )
    sql = mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=[]))

    with _search_client() as c:
        c.search("FIC*", start="2025-01-01 00:00:00", end="2025-01-01 01:00:00", limit=1)

    assert "max=10000" in str(browse.calls.last.request.url)
    body = " ".join(call.request.content.decode() for call in sql.calls)
    assert "FIC101" in body and "FIC102" in body


def test_search_sql_row_with_null_fields(mock_api):
    """A JSON null name or description does not break the client filter."""
    mock_api.post(f"{BASE_URL}/SQL").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "rows": [
                            {"fld": [{"i": 0, "v": "FIC101"}, {"i": 1, "v": None}]},
                            {"fld": [{"i": 0, "v": None}, {"i": 1, "v": "Flow"}]},
                            {"fld": [{"i": 0, "v": "FIC102"}, {"i": 1, "v": "Flow"}]},
                        ]
                    }
                ]
            },
        )
    )

    with _search_client() as c:
        assert c.search("FIC*", description="flow") == ["FIC102"]


def test_search_browse_sends_substring_pattern(mock_api):
    """Browse gets the *-wrapped pattern, so the server returns substring matches."""
    route = mock_api.get(f"{BASE_URL}/Browse").mock(return_value=_browse_response("FIC_101.PV"))

    with _search_client() as c:
        assert c.search("IC_101.P") == ["FIC_101.PV"]

    assert "tag=*IC_101.P*&" in str(route.calls.last.request.url)


def test_search_browse_handles_non_string_entries(mock_api, caplog):
    """A non-text name drops the tag; a non-text description is read as empty."""
    mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "tags": [
                        {"t": 101, "n": "Flow"},
                        {"t": None, "n": "Flow"},
                        {"t": "FIC101", "n": 5},
                        {"t": "FIC102", "n": "Flow"},
                    ]
                }
            },
        )
    )
    # FIC101 has no text description from Browse, so it is fetched through SQL; none found
    sql = mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, content=b""))

    with _search_client() as c:
        assert c.search("*", include=IncludeFields.DESCRIPTION) == [
            {"name": "FIC101", "description": ""},
            {"name": "FIC102", "description": "Flow"},
        ]
        assert c.search("*") == ["FIC101", "FIC102"]
    assert (
        "Unexpected Browse tags: skipped 2 without a text name, "
        "read 1 non-text description(s) as empty"
    ) in caplog.text
    assert sql.call_count == 1
    assert b"'FIC101')" in sql.calls[0].request.content


def test_search_sql_handles_non_string_rows(mock_api, caplog):
    """Malformed rows and non-text names are skipped; non-text descriptions read as empty."""
    mock_api.post(f"{BASE_URL}/SQL").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "rows": [
                            {"fld": [{"i": 0, "v": "FIC101"}, {"i": 1, "v": 42}]},
                            {"fld": [{"i": 0, "v": 7}, {"i": 1, "v": "Flow"}]},
                            {"fld": [{"i": 0, "v": None}, {"i": 1, "v": "Flow"}]},
                            {"fld": ["x", "y"]},
                            {"fld": [{"i": 0, "v": "FIC102"}]},
                            {"fld": [{"i": 0, "v": "FIC103"}, {"i": 1, "v": None}]},
                            {"fld": [{"i": 0, "v": "FIC104"}, {"i": 1, "v": "Flow"}]},
                        ]
                    }
                ]
            },
        )
    )

    with _search_client() as c:
        assert c.search(description="*") == ["FIC101", "FIC103", "FIC104"]
    assert (
        "Unexpected search rows: skipped 4 without a text name, "
        "read 1 non-text description(s) as empty"
    ) in caplog.text


@pytest.mark.parametrize("hybrid", [False, True])
def test_search_exact_match_comes_first(mock_api, hybrid):
    """A pattern without wildcards asks for the full cap and puts exact names first."""
    browse = mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=_browse_response("AFIC101", "FIC101.PV", "fic101")
    )
    with _search_client() as c:
        if hybrid:
            sql = mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=[]))
            c.search("FIC101", start="2025-01-01 00:00:00", end="2025-01-01 01:00:00", max_tags=1)
            body = sql.calls.last.request.content.decode()
            assert "fic101" in body and "AFIC101" not in body
        else:
            assert c.search("FIC101", limit=1) == ["fic101"]
            assert c.search("FIC101", limit=2) == ["fic101", "AFIC101"]

    assert "max=10000" in str(browse.calls.last.request.url)


def test_search_exact_match_first_on_sql_path(mock_api):
    route = mock_api.post(f"{BASE_URL}/SQL").mock(
        return_value=_sql_search_response(("AFIC101", "Flow"), ("FIC101", "Flow"))
    )

    with _search_client() as c:
        assert c.search("FIC101", description="flow", limit=1) == ["FIC101"]

    assert 'm="10000"' in route.calls.last.request.content.decode()


def test_search_exact_match_respects_case_sensitive(mock_api):
    mock_api.get(f"{BASE_URL}/Browse").mock(return_value=_browse_response("XFIC101", "FIC101"))

    with _search_client() as c:
        assert c.search("FIC101", limit=1, case_sensitive=True) == ["FIC101"]


def test_search_wildcard_pattern_asks_server_for_limit(mock_api):
    browse = mock_api.get(f"{BASE_URL}/Browse").mock(return_value=_browse_response("FIC101"))

    with _search_client() as c:
        c.search("FIC*", limit=5)

    assert "max=5&" in str(browse.calls.last.request.url)


def test_search_hybrid_max_tags_caps_tags_read(mock_api):
    browse = mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=_browse_response("FIC101", "FIC102", "FIC103")
    )
    sql = mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=[]))

    with _search_client() as c:
        c.search("FIC*", start="2025-01-01 00:00:00", end="2025-01-01 01:00:00", max_tags=2)

    assert "max=2&" in str(browse.calls.last.request.url)
    body = " ".join(call.request.content.decode() for call in sql.calls)
    assert "FIC101" in body and "FIC102" in body and "FIC103" not in body


@pytest.mark.parametrize("max_tags", [0, -1, 0.0, 2.5, float("nan"), "10", True])
def test_search_rejects_invalid_max_tags(max_tags):
    with _search_client() as c, pytest.raises(ValueError, match="max_tags"):
        c.search("FIC*", start="2025-01-01 00:00:00", max_tags=max_tags)


def test_search_max_tags_requires_start():
    with _search_client() as c, pytest.raises(ValueError, match="max_tags applies to hybrid"):
        c.search("FIC*", max_tags=10)  # type: ignore[call-overload]


def test_search_hybrid_exact_name_with_max_tags_1_reads_only_that_tag(mock_api):
    mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=_browse_response("AFIC101", "FIC101.PV", "FIC101")
    )
    sql = mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=[]))

    with _search_client() as c:
        c.search("FIC101", start="2025-01-01 00:00:00", end="2025-01-01 01:00:00", max_tags=1)

    body = " ".join(call.request.content.decode() for call in sql.calls)
    assert "'FIC101'" in body
    assert "AFIC101" not in body and "FIC101.PV" not in body


@pytest.mark.parametrize(("hybrid", "cap"), [(False, 20_000), (True, 15_000)])
def test_search_substring_asks_server_for_more_than_default_cap(mock_api, hybrid, cap):
    """A limit or max_tags above 10,000 raises the server request for wrapped patterns."""
    browse = mock_api.get(f"{BASE_URL}/Browse").mock(return_value=_browse_response("FIC101"))

    with _search_client() as c:
        if hybrid:
            mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=[]))
            c.search("FIC", start="2025-01-01 00:00:00", end="2025-01-01 01:00:00", max_tags=cap)
        else:
            c.search("FIC", limit=cap)

    assert f"max={cap}&" in str(browse.calls.last.request.url)


def test_search_max_tags_accepts_whole_number_float(mock_api):
    browse = mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=_browse_response("FIC101", "FIC102", "FIC103")
    )
    sql = mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=[]))

    with _search_client() as c:
        c.search("FIC*", start="2025-01-01 00:00:00", end="2025-01-01 01:00:00", max_tags=2.0)

    assert "max=2&" in str(browse.calls.last.request.url)
    body = " ".join(call.request.content.decode() for call in sql.calls)
    assert "FIC102" in body and "FIC103" not in body


@pytest.mark.parametrize(
    ("pattern", "sent"), [("FIC101.P?", "FIC101.P*"), ("F?C101.PV", "F*C101.PV")]
)
def test_search_browse_question_mark_is_one_character(mock_api, pattern, sent):
    """Browse gets * in place of ?; the client keeps only names of the right length."""
    route = mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=_browse_response("FIC101.PV", "FIC101.PVX", "FIC101.P", "XFIC101.PV")
    )

    with _search_client() as c:
        assert c.search(pattern) == ["FIC101.PV"]

    url = str(route.calls.last.request.url)
    assert f"tag={sent}&" in url
    assert "%3F" not in url


def test_search_question_mark_asks_browse_for_full_cap(mock_api):
    """? is sent as *, so the server returns longer names too; ask for the full cap."""
    names = ["FIC10", "FIC100.PV", "FIC1000"] + [f"FIC10{i}" for i in range(1, 10)]
    route = mock_api.get(f"{BASE_URL}/Browse").mock(return_value=_browse_response(*names))

    with _search_client() as c:
        assert c.search("FIC10?", limit=5) == ["FIC101", "FIC102", "FIC103", "FIC104", "FIC105"]

    assert "tag=FIC10*&max=10000&" in str(route.calls.last.request.url)


@pytest.mark.parametrize(
    ("tag", "description", "m"),
    [
        ("FIC*", "flow", 5),  # exact LIKE: the server limit is the limit
        ("FIC_1*", "flow", 5),  # literal _ and % are escaped, so LIKE is exact too
        ("FIC*", "50%", 5),
        ("*", "FIC_1", 5),
        ("FIC_1", "flow", 10000),  # substring of the name: the exact match comes first
    ],
)
def test_search_sql_asks_for_full_cap_only_for_a_name_substring(mock_api, tag, description, m):
    route = mock_api.post(f"{BASE_URL}/SQL").mock(return_value=_sql_search_response())

    with _search_client() as c:
        c.search(tag, description=description, limit=5)

    assert f'm="{m}"' in route.calls.last.request.content.decode()
