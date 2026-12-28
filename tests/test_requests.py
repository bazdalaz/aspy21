"""The requests sent to IP.21, compared in full: attributes, SQL text and headers."""

from __future__ import annotations

import base64
import xml.etree.ElementTree as ET
from typing import Any

import httpx
import pytest

from aspy21 import AspenClient, IncludeFields, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SQL_URL = f"{BASE_URL}/SQL"
DATASOURCE = "PLANT_B"
AUTH = ("reader", "pass word")
AUTHORIZATION = "Basic " + base64.b64encode(b"reader:pass word").decode()

RANGE: dict[str, Any] = {"start": "2025-03-04 05:06:07", "end": "2025-11-12 13:14:15"}
START, END = "04-Mar-25 05:06:07", "12-Nov-25 13:14:15"
# From START to END on the clock: 253 days, 8 hours, 8 minutes and 8 seconds
WHOLE_RANGE = (253 * 86_400 + 8 * 3600 + 8 * 60 + 8) * 10


def answer(request: httpx.Request) -> httpx.Response:
    """Answer each kind of request with data for the tags T1 and T2."""
    if request.method == "GET":
        return httpx.Response(200, json={"data": {"tags": [{"t": "T1"}, {"t": "T2"}]}})
    kind = ET.fromstring(request.content.decode()).attrib["g"]
    names = ["T1", "T2"]
    if kind in ("aspy21_search", "aspy21_descriptions"):
        rows = [{"fld": [{"i": 0, "v": n}, {"i": 1, "v": f"Flow of {n}"}]} for n in names]
        return httpx.Response(200, json={"data": [{"rows": rows}]})
    ts = "2025-03-04T06:00:00.000000Z"
    fields: dict[str, dict[str, object]] = {
        "aspy21_definitions": {"DEFINITION": "IP_AnalogDef"},
        "aspy21_snapshot": {"name->ip_input_value": 1.5, "name->ip_input_quality": 0},
        "aspy21_history": {"ts": ts, "value": 1.5, "status": 0},
        "aspy21_aggregates": {"ts": ts, "avg": 1.5, "min": 1.5, "max": 1.5, "rng": 1.5},
    }
    return httpx.Response(200, json=[{"name": n, **fields[kind]} for n in names])


@pytest.fixture
def sent(mock_api):
    """Return a function giving the only SQL request of a kind: its attributes and SQL text.

    The headers, which are the same for every kind, are checked here.
    """
    mock_api.route().mock(side_effect=answer)

    def only(kind: str) -> tuple[dict[str, str], str]:
        found = []
        for call in mock_api.calls:
            request = call.request
            if request.method != "POST":
                continue
            root = ET.fromstring(request.content.decode())
            if root.attrib["g"] == kind:
                assert str(request.url) == SQL_URL
                assert request.headers["Content-Type"] == "text/xml"
                assert request.headers["Authorization"] == AUTHORIZATION
                found.append((dict(root.attrib), root.text or ""))
        assert len(found) == 1, f"{len(found)} requests of kind {kind}"
        return found[0]

    return only


def client() -> AspenClient:
    return AspenClient(BASE_URL, datasource=DATASOURCE, auth=AUTH)


def attributes(kind: str, rows: int, response: str = "Record") -> dict[str, str]:
    return {
        "g": kind,
        "t": "SQLplus",
        "ds": DATASOURCE,
        "dso": "CHARINT=N;CHARFLOAT=N;CHARTIME=N;CONVERTERRORS=N",
        "m": str(rows),
        "to": "30",
        "response": response,
        "s": "1",
    }


@pytest.mark.parametrize(
    ("include", "columns"),
    [
        (IncludeFields.NONE, "ts, name, value"),
        (IncludeFields.STATUS, "ts, name, value, status"),
        (IncludeFields.DESCRIPTION, "ts, name, name->ip_description, value"),
        (IncludeFields.ALL, "ts, name, name->ip_description, value, status"),
    ],
)
@pytest.mark.parametrize(("read_type", "code"), [(ReaderType.RAW, 4), (ReaderType.INT, 1)])
def test_history(sent, read_type, code, include, columns):
    with client() as c:
        c.read(["T1", "T2"], **RANGE, read_type=read_type, include=include, limit=70)

    assert sent("aspy21_history") == (
        attributes("aspy21_history", 140),  # the limit is per tag
        (
            f"Select {columns} from history(80) where name in ('T1', 'T2') "
            f"and ts between '{START}' and '{END}' and request={code}"
        ),
    )


def test_history_of_one_tag_with_interval(sent):
    with client() as c:
        c.read(["T1"], **RANGE, interval=45, limit=70)

    assert sent("aspy21_history") == (
        attributes("aspy21_history", 70),
        (
            "Select ts, name, value from history(80) where name='T1' "
            f"and ts between '{START}' and '{END}' and request=1 and period=450"
        ),
    )


@pytest.mark.parametrize(
    ("include", "columns"),
    [
        (IncludeFields.NONE, "name, name->ip_input_value"),
        (IncludeFields.STATUS, "name, name->ip_input_value, name->ip_input_quality"),
        (IncludeFields.DESCRIPTION, "name, name->ip_description, name->ip_input_value"),
        (
            IncludeFields.ALL,
            "name, name->ip_description, name->ip_input_value, name->ip_input_quality",
        ),
    ],
)
def test_snapshot(sent, include, columns):
    with client() as c:
        c.read(["T1", "T2"], include=include)

    assert sent("aspy21_snapshot") == (
        attributes("aspy21_snapshot", 2),
        f"Select {columns} from all_records where name in ('T1', 'T2')",
    )


@pytest.mark.parametrize("include", [IncludeFields.NONE, IncludeFields.DESCRIPTION])
@pytest.mark.parametrize(("interval", "period"), [(None, WHOLE_RANGE), (45, 450)])
@pytest.mark.parametrize("read_type", ["AVG", "MIN", "MAX", "RNG"])
def test_aggregates(sent, read_type, interval, period, include):
    with client() as c:
        c.read(
            ["T1", "T2"],
            **RANGE,
            read_type=ReaderType(read_type),
            interval=interval,
            include=include,
            limit=70,
        )

    columns = f"ts, name, {read_type.lower()}"
    if include == IncludeFields.DESCRIPTION:
        columns += ", name->ip_description"
    assert sent("aspy21_aggregates") == (
        attributes("aspy21_aggregates", 140),
        " UNION ALL ".join(
            f"SELECT {columns} FROM aggregates WHERE name = '{tag}' "
            f"AND ts BETWEEN '{START}' AND '{END}' AND period = {period}"
            for tag in ("T1", "T2")
        ),
    )


@pytest.mark.parametrize("read_args", [RANGE, {}], ids=["history", "snapshot"])
def test_definitions(sent, read_args):
    with client() as c:
        c.read(["T1", "T2"], **read_args)

    assert sent("aspy21_definitions") == (
        attributes("aspy21_definitions", 2),
        "Select name, definition from all_records where name in ('T1', 'T2')",
    )


@pytest.mark.parametrize(
    ("tag", "limit", "rows", "name_filter"),
    [
        ("*", 7, 7, ""),
        ("T*", 7, 7, " and name like 'T%'"),
        ("T", 7, 10_000, " and name like '%T%'"),  # a substring search asks for the full cap
    ],
)
def test_search_by_description(sent, tag, limit, rows, name_filter):
    with client() as c:
        assert c.search(tag, description="flow", limit=limit) == ["T1", "T2"]

    assert sent("aspy21_search") == (
        attributes("aspy21_search", rows, response="Original"),
        (
            "Select name width 256, name->ip_description d "
            f"from all_records where d like '%flow%'{name_filter}"
        ),
    )


def test_descriptions_of_tags_found_by_name(sent, mock_api):
    with client() as c:
        found = c.search("T*", limit=7, include=IncludeFields.DESCRIPTION)

    assert found == [
        {"name": "T1", "description": "Flow of T1"},
        {"name": "T2", "description": "Flow of T2"},
    ]
    assert sent("aspy21_descriptions") == (
        attributes("aspy21_descriptions", 2, response="Original"),
        "Select name, name->ip_description d from all_records where name in ('T1', 'T2')",
    )
    browse = mock_api.calls[0].request
    assert browse.method == "GET"
    assert browse.url.copy_with(query=None) == f"{BASE_URL}/Browse"
    assert dict(browse.url.params) == {
        "dataSource": DATASOURCE,
        "tag": "T*",
        "max": "7",
        "getTrendable": "0",
    }
    assert browse.headers["Authorization"] == AUTHORIZATION


@pytest.mark.parametrize(
    ("defaults", "others"),
    [
        ({"key": "a b&c"}, [("key", "a b&c")]),
        ({"dataSource": "OTHER", "tag": "X*", "max": "1", "getTrendable": "1"}, []),
        ([("role", "a"), ("tag", "X*"), ("role", "b")], [("role", "a"), ("role", "b")]),
    ],
)
def test_browse_with_default_params_of_the_http_client(mock_api, defaults, others):
    """They are sent, but do not replace the query."""
    mock_api.route().mock(side_effect=answer)
    with httpx.Client(params=defaults) as http:
        client = AspenClient(BASE_URL, datasource="A B", http_client=http)
        assert client.search("T?x*", limit=7) == []
        client.read(["T1"])

    browse, *posts = [call.request for call in mock_api.calls]
    assert sorted(browse.url.params.multi_items()) == sorted(
        [("dataSource", "A B"), ("tag", "T*x*"), ("max", "10000"), ("getTrendable", "0"), *others]
    )
    for post in posts:
        assert httpx.QueryParams(defaults) == post.url.params


@pytest.mark.parametrize(
    ("pattern", "browse", "like"),
    [
        ("T***1", "T*1", "T%1"),
        ("***", "*", None),
        ("", "*", None),
        ("T**?*??1", "T*1", "T%_%__1"),
        ("*T_**", "*T_*", "%T!_%"),
    ],
)
def test_a_run_of_stars_is_sent_as_one(sent, mock_api, pattern, browse, like):
    with client() as c:
        c.search(pattern)
        c.search(pattern, description="a**b")

    assert mock_api.calls[0].request.url.params["tag"] == browse
    sql = sent("aspy21_search")[1]
    assert "d like 'a%b'" in sql
    assert f"name like '{like}'" in sql if like else "name like" not in sql


@pytest.mark.parametrize(
    ("defaults", "others"),
    [
        ({}, b""),
        ({"key": "a&b=c *", "tag": "X"}, b"&key=a%26b%3Dc%20*"),
        ({"k y": "\u00e9+#%2A"}, b"&k%20y=%C3%A9%2B%23%252A"),
    ],
)
def test_raw_browse_query_with_retry_auth_and_hooks(mock_api, defaults, others):
    """IP.21 needs the * itself. Everything else is as in any other request."""
    route = mock_api.get(url__startswith=f"{BASE_URL}/Browse")
    route.mock(side_effect=[httpx.Response(503), httpx.Response(200, json={"data": {"tags": []}})])
    hooked: list[bytes] = []
    hooks = {"request": [lambda request: hooked.append(request.url.query)]}
    with httpx.Client(params=defaults, auth=AUTH, event_hooks=hooks) as http:
        AspenClient(BASE_URL, datasource="A B", http_client=http).search("T #?1*", limit=7)

    query = b"dataSource=A%20B&tag=T%20%23*1*&max=10000&getTrendable=0" + others
    assert hooked == [query, query]
    for call in mock_api.calls:
        assert call.request.url.query == query
        assert call.request.headers["Authorization"] == AUTHORIZATION


def test_browse_without_default_params_keeps_the_star(sent, mock_api):
    with client() as c:
        c.search("T #*", limit=7)

    assert mock_api.calls[0].request.url.query == (
        b"dataSource=PLANT_B&tag=T%20%23*&max=7&getTrendable=0"
    )
