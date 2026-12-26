"""Tests for SQL endpoint error responses and empty results.

IP.21 reports SQL errors with HTTP 200. These must raise instead of being
treated as "no data" (and then cached as an empty result).
"""

import logging
from typing import Any

import httpx
import pandas as pd
import pytest

from aspy21 import AspenClient, AspenSqlError, OutputFormat, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SQL_URL = f"{BASE_URL}/SQL"

# Exact error payload returned by a live IP.21 server for invalid SQL
ATPD_ERROR = [
    {
        "AtPD_ErrorCode": -2147467259,
        "AtPD_ErrorString": 'Expecting operator, found character constant " or name = "',
        "AtPD_ADO_ErrorCode": -2147467259,
        "AtPD_ADO_ErrorString": 'Expecting operator, found character constant " or name = "',
    }
]

# Exact error payload returned by a live IP.21 server for invalid SQL (response="Original")
ORIGINAL_ERROR = {
    "data": [
        {
            "g": "aspy21_search",
            "r": "E",
            "ec": -2147467259,
            "es": "Closing quote missing for: ",
            "aec": -2147467259,
            "aes": "Closing quote missing for: ",
            "s": "Select name from all_records where name = 'O'Brien'",
        }
    ]
}

HISTORY: dict[str, Any] = {"start": "2025-01-01 00:00:00", "end": "2025-01-01 01:00:00"}


@pytest.fixture
def client():
    with AspenClient(base_url=BASE_URL, datasource="IP21") as c:
        yield c


def test_sql_error_is_value_error():
    assert issubclass(AspenSqlError, ValueError)


@pytest.mark.parametrize(
    "read_kwargs",
    [
        pytest.param({**HISTORY, "read_type": ReaderType.RAW}, id="history"),
        pytest.param({}, id="snapshot"),
        pytest.param({**HISTORY, "read_type": ReaderType.AVG}, id="aggregates"),
    ],
)
def test_read_raises_on_atpd_error(mock_api, client, read_kwargs):
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=ATPD_ERROR))

    with pytest.raises(AspenSqlError, match="Expecting operator"):
        client.read(["T1"], **read_kwargs)


def test_aggregates_raises_on_result_error(mock_api, client):
    mock_api.post(SQL_URL).mock(
        return_value=httpx.Response(
            200, json={"data": [{"result": {"er": 1, "es": "Invalid aggregate period"}}]}
        )
    )

    with pytest.raises(AspenSqlError, match="Invalid aggregate period"):
        client.read(["T1"], **HISTORY, read_type=ReaderType.AVG)


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(ATPD_ERROR, id="atpd-list"),
        pytest.param(ATPD_ERROR[0], id="atpd-dict"),
        pytest.param({"data": [ATPD_ERROR[0]]}, id="atpd-in-data"),
    ],
)
def test_search_raises_on_atpd_error(mock_api, client, payload):
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=payload))

    with pytest.raises(AspenSqlError, match="Expecting operator"):
        client.search(description="temp")


def test_search_raises_on_original_format_error(mock_api, client):
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=ORIGINAL_ERROR))

    with pytest.raises(AspenSqlError, match="Closing quote missing"):
        client.search(description="temp")


def test_snapshot_empty_body_returns_no_data(mock_api, client):
    """IP.21 returns 200 with an empty body for a snapshot of an unknown tag."""
    mock_api.post(SQL_URL).mock(
        return_value=httpx.Response(200, content=b"", headers={"content-length": "0"})
    )

    assert client.read(["NO_SUCH_TAG"]) == []
    df = client.read(["NO_SUCH_TAG"], output=OutputFormat.DATAFRAME)
    assert isinstance(df, pd.DataFrame) and df.empty


def test_malformed_history_record_raises(mock_api, client):
    """Unexpected record shapes must not be silently turned into "no data"."""
    mock_api.post(SQL_URL).mock(
        return_value=httpx.Response(200, json=[{"name": "T1", "value": 1.0}])
    )

    with pytest.raises(AspenSqlError, match="record without 'ts' or 'value' for T1"):
        client.read(["T1"], **HISTORY, read_type=ReaderType.RAW)


@pytest.mark.usefixtures("definitions_known")
def test_error_is_not_cached(mock_api):
    route = mock_api.post(SQL_URL).mock(
        side_effect=[
            httpx.Response(200, json=ATPD_ERROR),
            httpx.Response(200, json=[{"ts": "2025-01-01T00:00:00Z", "name": "T1", "value": 1.0}]),
        ]
    )

    with AspenClient(base_url=BASE_URL, datasource="IP21", cache=True) as c:
        with pytest.raises(AspenSqlError):
            c.read(["T1"], **HISTORY, read_type=ReaderType.RAW)
        result = c.read(["T1"], **HISTORY, read_type=ReaderType.RAW)

    assert route.call_count == 2
    assert result == [{"timestamp": "2025-01-01T00:00:00", "tag": "T1", "value": 1.0}]


@pytest.mark.usefixtures("definitions_known")
def test_empty_result_is_not_cached(mock_api):
    """An empty historical read may be a transient condition; don't pin it for 24h."""
    route = mock_api.post(SQL_URL).mock(
        side_effect=[
            httpx.Response(200, json=[]),
            httpx.Response(200, json=[{"ts": "2025-01-01T00:00:00Z", "name": "T1", "value": 1.0}]),
        ]
    )

    with AspenClient(base_url=BASE_URL, datasource="IP21", cache=True) as c:
        assert c.read(["T1"], **HISTORY, read_type=ReaderType.RAW) == []
        result = c.read(["T1"], **HISTORY, read_type=ReaderType.RAW)

    assert route.call_count == 2
    assert len(result) == 1


@pytest.mark.parametrize(
    "read_kwargs",
    [
        pytest.param({**HISTORY, "read_type": ReaderType.RAW}, id="history"),
        pytest.param({}, id="snapshot"),
        pytest.param({**HISTORY, "read_type": ReaderType.AVG}, id="aggregates"),
    ],
)
def test_non_json_response_raises_sql_error(mock_api, client, read_kwargs, caplog):
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, text="<html>Error</html>"))

    with pytest.raises(AspenSqlError, match="non-JSON response: '<html>Error</html>'"):
        client.read(["TAG1"], **read_kwargs)
    # The caller gets the error; it is not also logged as an ERROR
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"unexpected": True}, id="no-data"),
        pytest.param({"data": "text"}, id="data-not-list"),
        pytest.param({"data": ["text"]}, id="result-set-not-dict"),
    ],
)
def test_malformed_aggregates_response_raises(mock_api, client, body):
    # Previously returned no data
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=body))

    with pytest.raises(AspenSqlError, match="Unexpected aggregates response"):
        client.read(["TAG1"], **HISTORY, read_type=ReaderType.AVG)


def test_trailing_error_record_raises():
    """An error record after partial rows is not dropped with the rows kept."""
    from aspy21.errors import raise_for_sql_error

    rows = [{"ts": "2025-01-01T00:00:00Z", "name": "T1", "value": 1.0}] * 3
    with pytest.raises(AspenSqlError, match="Expecting operator"):
        raise_for_sql_error([*rows, *ATPD_ERROR])


def test_history_trailing_error_record_raises(mock_api, client):
    rows = [{"ts": "2025-01-01T00:00:00Z", "name": "T1", "value": 1.0}] * 3
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[*rows, *ATPD_ERROR]))

    with pytest.raises(AspenSqlError, match="Expecting operator"):
        client.read(["T1"], **HISTORY, read_type=ReaderType.RAW)


def test_history_nameless_records_warn(mock_api, client, caplog):
    rows = [
        {"ts": "2025-01-01T00:00:00Z", "name": "T1", "value": 1.0},
        {"ts": "2025-01-01T00:01:00Z", "value": 2.0},
        {"ts": "2025-01-01T00:02:00Z", "name": "", "value": 3.0},
    ]
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=rows))

    with caplog.at_level(logging.WARNING):
        result = client.read(["T1"], **HISTORY, read_type=ReaderType.RAW)

    assert len(result) == 1
    assert "Skipped 2 record(s) without a tag name" in caplog.text


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"data": [{"samples": []}]}, id="dict"),
        pytest.param("text", id="string"),
    ],
)
def test_history_non_list_response_raises(mock_api, client, body):
    """Previously logged a warning and returned no data."""
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=body))

    with pytest.raises(AspenSqlError, match="Unexpected history SQL response"):
        client.read(["T1"], **HISTORY, read_type=ReaderType.RAW)


def test_snapshot_non_list_response_raises(mock_api, client):
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json={"data": {"x": 1}}))

    with pytest.raises(AspenSqlError, match="Unexpected snapshot SQL response"):
        client.read(["T1"])


def search_row(name: str, description: str) -> dict:
    return {"fld": [{"i": 0, "v": name}, {"i": 1, "v": description}, {"i": 2, "v": 1.0}]}


class TestDescriptionSearchResponses:
    def test_empty_body_returns_no_tags(self, mock_api, client, caplog):
        """Previously raised a raw JSONDecodeError."""
        mock_api.post(SQL_URL).mock(
            return_value=httpx.Response(200, content=b"", headers={"content-length": "0"})
        )

        with caplog.at_level(logging.WARNING):
            assert client.search(description="temp") == []
        assert "SQL search returned an empty response" in caplog.text

    def test_non_json_raises_sql_error(self, mock_api, client):
        mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, text="<html>Error</html>"))

        with pytest.raises(AspenSqlError, match="non-JSON response"):
            client.search(description="temp")

    @pytest.mark.parametrize(
        ("body", "match"),
        [
            pytest.param({"unexpected": True}, "no 'data' list", id="no-data"),
            pytest.param({"data": "text"}, "no 'data' list", id="data-not-list"),
            pytest.param([{"name": "T1"}], "no 'data' list", id="list"),
            pytest.param({"data": ["text"]}, "result set is str", id="result-set-not-dict"),
        ],
    )
    def test_unexpected_structure_raises(self, mock_api, client, body, match):
        """Previously returned no tags."""
        mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=body))

        with pytest.raises(AspenSqlError, match=match):
            client.search(description="temp")

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param({"data": []}, id="empty-data"),
            pytest.param({"data": [{"cols": []}]}, id="no-rows"),
            pytest.param({"data": [{"rows": []}]}, id="empty-rows"),
        ],
    )
    def test_no_rows_returns_no_tags(self, mock_api, client, body):
        mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=body))

        assert client.search(description="temp") == []

    def test_malformed_rows_skipped_with_one_warning(self, mock_api, client, caplog):
        rows = [
            search_row("T1", "Temp 1"),
            "text",
            {"no_fld": True},
            {"fld": [{"i": 0, "v": "T2"}]},
            {"fld": ["a", "b"]},
            search_row("T3", "Temp 3"),
        ]
        body = {"data": [{"rows": rows}]}
        mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=body))

        with caplog.at_level(logging.WARNING):
            result = client.search(description="temp")

        assert result == ["T1", "T3"]
        warnings = [r for r in caplog.records if "Unexpected search rows" in r.getMessage()]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "skipped 4 without a text name" in message
        assert "e.g. text" in message


NO_DATA_RESULTS = [
    pytest.param({"data": []}, id="empty-data"),
    pytest.param({"data": {"result": {"er": 0, "ec": 0, "es": ""}}}, id="data-dict"),
    pytest.param({"data": [{"result": {"er": 0}}]}, id="data-list"),
    pytest.param({"result": {"er": 0}}, id="top-level"),
]


@pytest.mark.parametrize("body", NO_DATA_RESULTS)
def test_history_no_error_result_is_no_data(mock_api, client, body):
    """A result object reporting no error and no rows is "no data", not malformed."""
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=body))

    assert client.read(["T1"], **HISTORY, read_type=ReaderType.RAW) == []


@pytest.mark.parametrize("body", NO_DATA_RESULTS)
def test_search_no_error_result_is_no_data(mock_api, client, body):
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=body))

    assert client.search(description="temp") == []


@pytest.mark.parametrize("body", NO_DATA_RESULTS)
def test_snapshot_no_error_result_is_no_data(mock_api, client, body):
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=body))

    assert client.read(["T1"]) == []


def test_no_error_result_with_rows_is_parsed(mock_api, client):
    """A result object next to rows does not hide them."""
    body = {"data": [{"result": {"er": 0}, "rows": [search_row("T1", "Temp 1")]}]}
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=body))

    assert client.search(description="temp") == ["T1"]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"result": {"er": 5, "es": "Bad"}}, id="error"),
        pytest.param({"result": "ok"}, id="result-not-dict"),
        pytest.param({"data": {"other": 1}}, id="no-result"),
    ],
)
def test_other_dicts_are_not_no_data(body):
    from aspy21.errors import is_no_data_result

    assert not is_no_data_result(body)


@pytest.mark.parametrize("body", NO_DATA_RESULTS)
def test_aggregates_no_error_result_is_no_data(mock_api, client, body):
    """Aggregates treat no-data shapes as history reads do."""
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=body))

    assert client.read(["T1"], **HISTORY, read_type=ReaderType.AVG) == []


@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.AVG])
def test_empty_dict_is_not_no_data(mock_api, client, read_type):
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json={}))

    with pytest.raises(AspenSqlError, match="Unexpected"):
        client.read(["T1"], **HISTORY, read_type=read_type)


def test_error_in_data_object_raises_with_message():
    """The server's message is kept for {"data": {"result": {"er": N, "es": ...}}}."""
    from aspy21.errors import raise_for_sql_error

    with pytest.raises(AspenSqlError, match="Tag not found"):
        raise_for_sql_error({"data": {"result": {"er": 3, "es": "Tag not found"}}})


def test_history_record_without_ts_raises(mock_api, client):
    mock_api.post(SQL_URL).mock(
        return_value=httpx.Response(200, json=[{"name": "T1", "value": 1.0}])
    )

    with pytest.raises(AspenSqlError, match="record without 'ts' or 'value'"):
        client.read(["T1"], **HISTORY, read_type=ReaderType.RAW)


def test_history_record_with_null_value_is_kept():
    """A null value is a value (e.g. a bad-quality sample), not a malformed record."""
    from aspy21.readers.response_parser import SqlHistoryResponseParser

    rows = [{"ts": "2025-01-01T00:00:00Z", "name": "T1", "value": None}]
    frames, _ = SqlHistoryResponseParser().parse(rows, ["T1"], include_status=False, max_rows=10)

    assert len(frames[0]) == 1


def test_snapshot_skips_non_record_items(mock_api, client, caplog):
    """Previously raised AttributeError for a null item."""
    rows = [None, "text", {"name": "T1", "name->ip_input_value": 5.0}]
    mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=rows))

    with caplog.at_level(logging.WARNING):
        result = client.read(["T1"])

    assert [record["value"] for record in result] == [5.0]
    assert "Skipped 2 non-record item(s) in snapshot SQL response" in caplog.text
