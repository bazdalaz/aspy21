"""search() through Browse fetches descriptions through the SQL endpoint."""

from __future__ import annotations

import base64
import re
from typing import Any

import httpx
import pytest

from aspy21 import AspenClient, IncludeFields
from aspy21.query_builder import SqlDescriptionQueryBuilder

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"


def _client(**kwargs: Any) -> AspenClient:
    kwargs.setdefault("base_url", BASE_URL)
    kwargs.setdefault("datasource", "IP21")
    return AspenClient(**kwargs)


def _browse(mock_api, names: list[str]):
    entries = [{"t": name, "m": "IP_AnalogDef"} for name in names]
    return mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=httpx.Response(200, json={"data": {"tags": entries}})
    )


def _rows(pairs: list[tuple[str, Any]]) -> dict:
    return {
        "data": [
            {
                "g": "aspy21_descriptions",
                "r": "D",
                "cols": [{"i": 0, "n": "name"}, {"i": 1, "n": "d"}],
                "rows": [{"fld": [{"i": 0, "v": n}, {"i": 1, "v": d}]} for n, d in pairs],
            }
        ]
    }


def _requested_names(request: httpx.Request) -> list[str]:
    in_list = re.search(r"name in \((.*)\)\]\]>", request.content.decode()).group(1)  # type: ignore[union-attr]
    return re.findall(r"'((?:[^']|'')*)'", in_list)


def _echo_descriptions(request: httpx.Request) -> httpx.Response:
    """Answer with the stored (upper-case) name and a description for each name."""
    names = _requested_names(request)
    return httpx.Response(200, json=_rows([(n.upper(), f"desc {n.upper()}") for n in names]))


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def test_names_only_sends_no_sql_request(mock_api):
    # No /SQL route: respx fails the test on any request that is not mocked
    _browse(mock_api, ["TEMP_101", "TEMP_102"])
    with _client() as c:
        assert c.search("TEMP*") == ["TEMP_101", "TEMP_102"]


def test_description_filled_with_one_request_case_insensitive(mock_api):
    _browse(mock_api, ["temp_101", "TEMP_102"])
    sql = mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=_echo_descriptions)
    with _client() as c:
        results = c.search("TEMP*", include=IncludeFields.DESCRIPTION)
    assert results == [
        {"name": "temp_101", "description": "desc TEMP_101"},
        {"name": "TEMP_102", "description": "desc TEMP_102"},
    ]
    assert sql.call_count == 1
    body = sql.calls[0].request.content.decode()
    assert "Select name, name->ip_description d from all_records" in body
    assert _requested_names(sql.calls[0].request) == ["temp_101", "TEMP_102"]


def test_include_all_fills_descriptions(mock_api):
    _browse(mock_api, ["TEMP_101"])
    mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=_echo_descriptions)
    with _client() as c:
        results = c.search("TEMP*", include=IncludeFields.ALL)
    assert results == [{"name": "TEMP_101", "description": "desc TEMP_101"}]


def test_chunks_of_500_names(mock_api):
    names = [f"TAG{i:04d}" for i in range(1200)]
    _browse(mock_api, names)
    sql = mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=_echo_descriptions)
    with _client() as c:
        results = c.search("TAG*", include=IncludeFields.DESCRIPTION, limit=5000)
    assert sql.call_count == 3
    sent = [_requested_names(call.request) for call in sql.calls]
    assert [len(chunk) for chunk in sent] == [500, 500, 200]
    assert [n for chunk in sent for n in chunk] == names
    assert 'm="500"' in sql.calls[0].request.content.decode()
    assert [r["name"] for r in results] == names  # type: ignore[index]
    assert all(r["description"] == f"desc {r['name']}" for r in results)  # type: ignore[index]


def test_tag_missing_from_sql_answer_gets_empty(mock_api):
    _browse(mock_api, ["TEMP_101", "TEMP_102"])
    mock_api.post(f"{BASE_URL}/SQL").mock(
        return_value=httpx.Response(200, json=_rows([("TEMP_102", "Feed"), ("TEMP_101", None)]))
    )
    with _client() as c:
        results = c.search("TEMP*", include=IncludeFields.DESCRIPTION)
    assert results == [
        {"name": "TEMP_101", "description": ""},
        {"name": "TEMP_102", "description": "Feed"},
    ]

    _browse(mock_api, ["TEMP_101", "TEMP_103"])
    mock_api.post(f"{BASE_URL}/SQL").mock(
        return_value=httpx.Response(200, json=_rows([("TEMP_101", "Reactor")]))
    )
    with _client() as c:
        results = c.search("TEMP*", include=IncludeFields.DESCRIPTION)
    assert results == [
        {"name": "TEMP_101", "description": "Reactor"},
        {"name": "TEMP_103", "description": ""},
    ]


@pytest.mark.parametrize(
    "response",
    [httpx.Response(200, content=b""), httpx.Response(200, json={"data": []})],
    ids=["empty-body", "no-data"],
)
def test_empty_answer_means_no_descriptions(mock_api, response):
    _browse(mock_api, ["TEMP_101"])
    mock_api.post(f"{BASE_URL}/SQL").mock(return_value=response)
    with _client() as c:
        results = c.search("TEMP*", include=IncludeFields.DESCRIPTION)
    assert results == [{"name": "TEMP_101", "description": ""}]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403, text="Forbidden"),
        httpx.Response(404, text="Not Found"),
        httpx.Response(500, text="Server Error"),
        httpx.Response(200, json={"data": [{"r": "E", "ec": 1, "es": "bad query"}]}),
        httpx.Response(200, text="<html>not json</html>"),
        httpx.Response(200, json={"unexpected": True}),
    ],
    ids=["403", "404", "500", "sql-error", "not-json", "bad-shape"],
)
def test_failed_description_query_keeps_search_result(mock_api, caplog, response):
    browse = _browse(mock_api, ["TEMP_101", "TEMP_102"])
    sql = mock_api.post(f"{BASE_URL}/SQL").mock(return_value=response)
    with _client(cache=True) as c:
        first = c.search("TEMP*", include=IncludeFields.DESCRIPTION)
        second = c.search("TEMP*", include=IncludeFields.DESCRIPTION)
    expected = [
        {"name": "TEMP_101", "description": ""},
        {"name": "TEMP_102", "description": ""},
    ]
    assert first == second == expected
    assert "descriptions unavailable" in caplog.text
    # Not cached: the second search asks the server again
    assert browse.call_count == 2
    assert sql.call_count >= 2


def test_connection_error_propagates(mock_api):
    _browse(mock_api, ["TEMP_101"])
    mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=httpx.ConnectError("refused"))
    with _client() as c, pytest.raises(httpx.ConnectError):
        c.search("TEMP*", include=IncludeFields.DESCRIPTION)


def test_name_with_cdata_terminator_left_out(mock_api):
    _browse(mock_api, ["BAD]]>TAG", "TEMP_101"])
    sql = mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=_echo_descriptions)
    with _client() as c:
        results = c.search("*", include=IncludeFields.DESCRIPTION)
    assert results == [
        {"name": "BAD]]>TAG", "description": ""},
        {"name": "TEMP_101", "description": "desc TEMP_101"},
    ]
    assert sql.call_count == 1
    assert _requested_names(sql.calls[0].request) == ["TEMP_101"]


def test_only_names_with_cdata_terminator_send_no_request(mock_api):
    _browse(mock_api, ["BAD]]>TAG"])  # no /SQL route mocked
    with _client() as c:
        results = c.search("*", include=IncludeFields.DESCRIPTION)
    assert results == [{"name": "BAD]]>TAG", "description": ""}]


def test_non_empty_n_is_used_and_not_queried(mock_api):
    mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "tags": [{"t": "TEMP_101", "n": "From Browse"}, {"t": "TEMP_102", "n": ""}]
                }
            },
        )
    )
    sql = mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=_echo_descriptions)
    with _client() as c:
        results = c.search("TEMP*", include=IncludeFields.DESCRIPTION)
    assert results == [
        {"name": "TEMP_101", "description": "From Browse"},
        {"name": "TEMP_102", "description": "desc TEMP_102"},
    ]
    assert _requested_names(sql.calls[0].request) == ["TEMP_102"]


def test_empty_browse_result_sends_no_sql_request(mock_api):
    _browse(mock_api, [])  # no /SQL route mocked
    with _client() as c:
        assert c.search("TEMP*", include=IncludeFields.DESCRIPTION) == []


def test_description_request_uses_the_call_auth(mock_api):
    with _client(auth=("alice", "a")) as c:

        def browse(_request: httpx.Request) -> httpx.Response:
            # Another thread replaces the client's auth during the search
            c._client.auth = httpx.BasicAuth("bob", "b")
            entries = [{"t": "TEMP_101", "m": "IP_AnalogDef"}]
            return httpx.Response(200, json={"data": {"tags": entries}})

        mock_api.get(f"{BASE_URL}/Browse").mock(side_effect=browse)
        sql = mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=_echo_descriptions)
        c.search("TEMP*", include=IncludeFields.DESCRIPTION)
    assert sql.calls[0].request.headers["Authorization"] == _basic("alice", "a")


def test_cached_search_holds_descriptions(mock_api):
    browse = _browse(mock_api, ["TEMP_101"])
    sql = mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=_echo_descriptions)
    with _client(cache=True) as c:
        first = c.search("TEMP*", include=IncludeFields.DESCRIPTION)
        second = c.search("TEMP*", include=IncludeFields.DESCRIPTION)
    expected = [{"name": "TEMP_101", "description": "desc TEMP_101"}]
    assert first == second == expected
    assert browse.call_count == 1
    assert sql.call_count == 1


def test_hybrid_mode_sends_no_description_query(mock_api):
    _browse(mock_api, ["TEMP_101"])
    sql = mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=[]))
    with _client() as c:
        c.search("TEMP*", start="2025-01-01 00:00:00", end="2025-01-01 01:00:00")
    assert all(b"aspy21_descriptions" not in call.request.content for call in sql.calls)


def test_query_builder_quotes_names():
    xml = SqlDescriptionQueryBuilder().build(tags=["O'BRIEN", "TAG1"], datasource='IP"21')
    assert "name in ('O''BRIEN', 'TAG1')" in xml
    assert 'ds="IP&quot;21"' in xml
    assert 'm="2"' in xml
    with pytest.raises(ValueError):
        SqlDescriptionQueryBuilder().build(tags=["A]]>B"], datasource="IP21")
    with pytest.raises(ValueError):
        SqlDescriptionQueryBuilder().build(tags=[], datasource="IP21")
