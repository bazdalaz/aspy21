"""Missing statuses and descriptions, and blanks in front of a description."""

from __future__ import annotations

import httpx
import pytest

from aspy21 import AspenClient, IncludeFields, OutputFormat, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SPAN = {"start": "2025-01-01 00:00:00", "end": "2025-01-01 01:00:00"}
KINDS = {
    "RAW": ({**SPAN, "read_type": ReaderType.RAW}, "value"),
    "AVG": ({**SPAN, "read_type": ReaderType.AVG}, "avg"),
    "SNAPSHOT": ({}, "name->ip_input_value"),
}
DATAFRAME = OutputFormat.DATAFRAME

pytestmark = pytest.mark.usefixtures("definitions_known")


@pytest.fixture
def client():
    with AspenClient(BASE_URL, datasource="IP21") as c:
        yield c


def reply(mock_api, rows: object) -> None:
    mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=rows))


@pytest.mark.parametrize("missing", [{"status": None}, {}])
def test_status_keeps_its_type(mock_api, client, missing):
    """0 once became 0.0 next to a missing status."""
    statuses = [{"status": 0}, missing, {"status": 8}]
    rows = [
        {"ts": f"2025-01-01T00:0{i}:00Z", "name": "T1", "value": 1.5, **status}
        for i, status in enumerate(statuses)
    ]
    reply(mock_api, rows)
    read = {**KINDS["RAW"][0], "include": IncludeFields.STATUS}

    records = client.read(["T1"], **read)
    assert [repr(record.get("status", "no key")) for record in records] == ["0", "'no key'", "8"]
    column = client.read(["T1"], output=DATAFRAME, **read)["T1_status"]
    assert [repr(value) for value in column.tolist()] == ["0", "nan", "8"]


def test_complete_status_is_a_number_column(mock_api, client):
    reply(mock_api, [{"ts": "2025-01-01T00:00:00Z", "name": "T1", "value": 1.5, "status": 0}])
    df = client.read(["T1"], include="STATUS", output=DATAFRAME, **KINDS["RAW"][0])
    assert df["T1_status"].dtype == "int64"


@pytest.mark.parametrize("kind", KINDS)
def test_missing_description(mock_api, client, kind):
    kwargs, field = KINDS[kind]
    ts = {} if kind == "SNAPSHOT" else {"ts": "2025-01-01T00:30:00Z"}
    texts = {"T1": " Pump ", "T2": None, "T3": ""}
    reply(
        mock_api,
        [{**ts, "name": t, "name->ip_description": d, field: 1.5} for t, d in texts.items()],
    )
    read = {**kwargs, "include": IncludeFields.DESCRIPTION}
    tags = [*texts, "NONE"]

    shown = {record["tag"]: record["description"] for record in client.read(tags, **read)}
    assert shown == {"T1": " Pump ", "T2": "", "T3": ""}
    df = client.read(tags, output=DATAFRAME, **read)
    assert dict(df.attrs["tag_descriptions"]) == shown
    assert df["T2_description"].isna().all()


@pytest.mark.parametrize("kind", KINDS)
def test_descriptions_of_an_empty_result(mock_api, client, kind):
    reply(mock_api, [])
    for include, attrs in ((IncludeFields.ALL, {"tag_descriptions": {}}), (IncludeFields.NONE, {})):
        df = client.read(["T1"], include=include, output=DATAFRAME, **KINDS[kind][0])
        assert df.empty
        assert df.attrs == attrs


def test_descriptions_when_nothing_is_found(mock_api, client):
    nothing = {"data": {"result": {"er": 0}}}
    mock_api.get(f"{BASE_URL}/Browse").mock(return_value=httpx.Response(200, json=nothing))
    df = client.search("X*", include=IncludeFields.DESCRIPTION, output=DATAFRAME, **SPAN)
    assert df.attrs == {"tag_descriptions": {}}


@pytest.mark.parametrize(
    ("pattern", "names"),
    [
        ("pump*", ["T1", "T2"]),
        ("PUMP ?", ["T1", "T2"]),
        (" pump*", ["T2"]),
        ("*pump*", ["T1", "T2", "T3"]),
        ("pump", ["T1", "T2", "T3"]),
        (" pump", ["T2", "T3"]),
    ],
)
def test_blanks_before_a_description(mock_api, client, pattern, names):
    """The server gets a wider condition; the result has the text as sent."""
    texts = {"T1": "Pump 1", "T2": " Pump 2", "T3": " My pump"}
    rows = [{"fld": [{"i": 0, "v": n}, {"i": 1, "v": t}]} for n, t in texts.items()]
    reply(mock_api, {"data": [{"rows": rows}]})
    found = client.search(description=pattern, include=IncludeFields.DESCRIPTION)
    assert found == [{"name": name, "description": texts[name]} for name in names]
