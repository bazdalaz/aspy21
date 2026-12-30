"""A tag name with "]]>" cannot be in a query, which is sent in a CDATA section."""

from __future__ import annotations

import logging

import httpx
import pandas as pd
import pytest

from aspy21 import AspenClient, OutputFormat, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SPAN = {"start": "2025-01-01 00:00:00", "end": "2025-01-01 01:00:00"}


def found(names: list[str]) -> httpx.Response:
    return httpx.Response(200, json={"data": {"tags": [{"t": name} for name in names]}})


def found_by_description(names: list[str]) -> httpx.Response:
    rows = [{"fld": [{"i": 0, "v": name}, {"i": 1, "v": "pump"}]} for name in names]
    return httpx.Response(200, json={"data": [{"rows": rows}]})


@pytest.fixture
def client():
    with AspenClient(BASE_URL, datasource="IP21") as c:
        yield c


@pytest.mark.usefixtures("definitions_known")
@pytest.mark.parametrize("by_description", [False, True])
@pytest.mark.parametrize(
    ("read_type", "field"), [(ReaderType.RAW, "value"), (ReaderType.AVG, "avg")]
)
def test_search_reads_the_other_tags(mock_api, client, caplog, by_description, read_type, field):
    names = ["T1", "A]]>B", "T2"]
    rows = [{"ts": "2025-01-01T01:00:00Z", "name": name, field: 1.5} for name in ("T1", "T2")]
    data = httpx.Response(200, json=rows)
    sql = mock_api.post(f"{BASE_URL}/SQL")
    if by_description:
        sql.mock(side_effect=[found_by_description(names), data])
    else:
        mock_api.get(f"{BASE_URL}/Browse").mock(return_value=found(names))
        sql.mock(return_value=data)

    with caplog.at_level(logging.WARNING):
        result = client.search(
            "*", description="pump" if by_description else None, read_type=read_type, **SPAN
        )

    assert [record["tag"] for record in result] == ["T1", "T2"]
    assert caplog.messages == ["Not read, as a query cannot hold ']]>' in a tag name: A]]>B"]


@pytest.mark.usefixtures("definitions_known")
@pytest.mark.parametrize("by_description", [False, True])
@pytest.mark.parametrize(("max_tags", "read"), [(1, ["B"]), (2, ["B", "C"])])
def test_such_names_do_not_count_as_max_tags(
    mock_api, client, caplog, by_description, max_tags, read
):
    """The server is asked once, for a few names more."""
    names = ["A]]>", "B", "C", "D]]>"]

    def search(request: httpx.Request) -> httpx.Response:
        return found(names[: int(request.url.params["max"])])

    rows = [{"ts": "2025-01-01T01:00:00Z", "name": name, "avg": 1.5} for name in read]
    replies = [httpx.Response(200, json=rows)]
    if by_description:
        replies.insert(0, found_by_description(names))
    else:
        mock_api.get(f"{BASE_URL}/Browse").mock(side_effect=search)
    mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=replies)

    description = "pump" if by_description else None
    read_type = ReaderType.AVG
    result = client.search(
        "*", description=description, max_tags=max_tags, read_type=read_type, **SPAN
    )
    assert [record["tag"] for record in result] == read
    assert len(mock_api.calls) == 2
    assert caplog.messages == ["Not read, as a query cannot hold ']]>' in a tag name: A]]>"]


@pytest.mark.parametrize("output", list(OutputFormat))
def test_nothing_else_found(mock_api, client, caplog, output):
    """No data request is sent, and one warning names a few of the tags."""
    names = [f"T{i}]]>" for i in range(5)]
    mock_api.get(f"{BASE_URL}/Browse").mock(return_value=found(names))
    with caplog.at_level(logging.WARNING):
        result = client.search("*", output=output, **SPAN)
    assert result.empty if isinstance(result, pd.DataFrame) else result == []
    (message,) = caplog.messages
    assert message.endswith("in a tag name: T0]]>, T1]]>, T2]]> and 2 more")


@pytest.mark.parametrize("kwargs", [{}, SPAN, {**SPAN, "read_type": ReaderType.AVG}])
def test_name_given_by_the_caller_raises(client, kwargs):
    with pytest.raises(ValueError, match="must not contain"):
        client.read(["T1", "A]]>B"], **kwargs)


def test_search_without_start_returns_the_name(mock_api, client):
    mock_api.get(f"{BASE_URL}/Browse").mock(return_value=found(["A]]>B"]))
    assert client.search("*") == ["A]]>B"]
