"""Replies that are not what IP.21 sends raise AspenError, and are never taken as no data."""

from __future__ import annotations

import json
import random

import httpx
import pytest
import respx

from aspy21 import (
    AspenBrowseError,
    AspenClient,
    AspenError,
    AspenSqlError,
    IncludeFields,
    OutputFormat,
    ReaderType,
)

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SPAN = {"start": "2025-01-01 00:00:00", "end": "2025-01-01 01:00:00"}
RAW = {**SPAN, "read_type": ReaderType.RAW}
AVG = {**SPAN, "read_type": ReaderType.AVG}
ERROR = {"AtPD_ErrorCode": -1, "AtPD_ErrorString": "Cannot read disk history"}
# Python before 3.14 cannot decode this, later versions can
DEEP = "[" * 100_000 + "]" * 100_000


def history(name: object = "T1", ts: object = "2025-01-01T00:00:00Z", **fields: object) -> dict:
    return {"ts": ts, "name": name, "value": "1.5", **fields}


def average(name: object = "T1", ts: object = "2025-01-01T01:00:00Z", **fields: object) -> dict:
    return {"ts": ts, "name": name, "avg": 1.5, **fields}


def current(name: object = "T1", **fields: object) -> dict:
    return {"name": name, "name->ip_input_value": "1.5", **fields}


READS = [
    pytest.param(RAW, history, id="raw"),
    pytest.param(AVG, average, id="avg"),
    pytest.param({}, current, id="snapshot"),
]


@pytest.fixture
def mock_api():
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
def reply(mock_api):
    """Sets the body of every reply, given as text or as the object to encode."""

    def set_reply(body: object) -> None:
        text = body if isinstance(body, str) else json.dumps(body)
        response = httpx.Response(200, text=text)
        mock_api.post(f"{BASE_URL}/SQL").mock(return_value=response)
        mock_api.get(f"{BASE_URL}/Browse").mock(return_value=response)

    return set_reply


@pytest.fixture
def client(definitions_known):
    with AspenClient(BASE_URL, datasource="IP21") as c:
        yield c


@pytest.mark.parametrize(("kwargs", "row"), READS)
class TestReads:
    def test_deep_nesting(self, reply, client, kwargs, row):
        reply(DEEP)
        with pytest.raises(AspenSqlError, match="Unexpected SQL"):
            client.read(["T1"], **kwargs)

    @pytest.mark.parametrize("other", [None, "text", 7, ["T1", 1.5]])
    def test_row_that_is_not_an_object(self, reply, client, kwargs, row, other):
        reply([row(), other, row()])
        with pytest.raises(AspenSqlError, match="expected records, got"):
            client.read(["T1"], **kwargs)

    @pytest.mark.parametrize("position", [0, 1, 3])
    def test_error_record_anywhere(self, reply, client, kwargs, row, position):
        rows = [row(), row("T2"), row("T3")]
        rows.insert(position, ERROR)
        reply(rows)
        with pytest.raises(AspenSqlError, match="Cannot read disk history"):
            client.read(["T1", "T2", "T3"], **kwargs)

    @pytest.mark.parametrize("name", [None, "", 7, ["T1"], {"T1": 1}])
    def test_row_without_a_name(self, reply, client, kwargs, row, name):
        reply([row(), row(name)])
        with pytest.raises(AspenSqlError, match="without a tag name"):
            client.read(["T1"], **kwargs)

    def test_unknown_record(self, reply, client, kwargs, row):
        reply([{"message": "maintenance"}])
        with pytest.raises(AspenSqlError, match="without a tag name"):
            client.read(["T1"], **kwargs)

    @pytest.mark.parametrize("nested", [[1.5], {"v": 1.5}])
    @pytest.mark.parametrize("output", list(OutputFormat))
    def test_nested_field(self, reply, client, kwargs, row, nested, output):
        value = next(field for field in row() if field in ("value", "avg", "name->ip_input_value"))
        for field in (value, "name->ip_description"):
            reply([row(**{field: nested})])
            with pytest.raises(AspenSqlError, match="is (list|dict)"):
                client.read(["T1"], include=IncludeFields.ALL, output=output, **kwargs)


@pytest.mark.parametrize(("kwargs", "row"), READS[:2])
class TestTimes:
    @pytest.mark.parametrize("ts", [None, True, 7, 1.5, ["2025-01-01"], {}, "", "NaT", "garbage"])
    def test_not_a_time(self, reply, client, kwargs, row, ts):
        """A number once gave a time in 1970."""
        reply([row(), row(ts=ts)])
        with pytest.raises(AspenSqlError, match="timestamp|without a time"):
            client.read(["T1"], **kwargs)

    def test_missing(self, reply, client, kwargs, row):
        reply([{key: value for key, value in row().items() if key != "ts"}])
        with pytest.raises(AspenSqlError, match="without"):
            client.read(["T1"], **kwargs)


FIELDS_OF_A_READ = {
    "raw": (RAW, history(status=0)),
    "int": ({**SPAN, "read_type": ReaderType.INT, "interval": 600}, history(status=0)),
    "avg": (AVG, average()),
    "snapshot": ({}, current(**{"name->ip_input_quality": 0})),
}


@pytest.mark.parametrize("output", list(OutputFormat))
@pytest.mark.parametrize(
    ("kind", "field", "outcome"),
    [
        ("raw", "name", "raises"),
        ("raw", "ts", "raises"),
        ("raw", "value", "raises"),
        ("raw", "status", "read"),
        ("raw", "name->ip_description", "read"),
        ("int", "name", "raises"),
        ("int", "ts", "raises"),
        ("int", "value", "raises"),
        ("int", "status", "read"),
        ("int", "name->ip_description", "read"),
        ("avg", "name", "raises"),
        ("avg", "ts", "raises"),
        ("avg", "avg", "no data"),
        ("avg", "name->ip_description", "read"),
        ("snapshot", "name", "raises"),
        ("snapshot", "name->ip_input_value", "no data"),
        ("snapshot", "name->ip_input_quality", "read"),
        ("snapshot", "name->ip_description", "read"),
    ],
)
def test_missing_field(reply, client, caplog, kind, field, outcome, output):
    """A field that is not in the record of one of two tags."""
    kwargs, record = FIELDS_OF_A_READ[kind]
    record = {**record, "name->ip_description": "Pump"}
    damaged = {k: v for k, v in {**record, "name": "T2"}.items() if k != field}
    reply([record, damaged])

    def tags_read() -> set:
        result = client.read(["T1", "T2"], include=IncludeFields.ALL, output=output, **kwargs)
        if isinstance(result, list):
            return {row["tag"] for row in result}
        return {"T1", "T2"} & set(result.columns)

    if outcome == "raises":
        with pytest.raises(AspenSqlError, match="record without"):
            tags_read()
        return
    assert tags_read() == ({"T1", "T2"} if outcome == "read" else {"T1"})
    assert ("No data for T2" in caplog.messages) is (outcome == "no data")


@pytest.mark.parametrize("without", [{}, {"avg": None}])
def test_period_without_a_value(reply, client, caplog, without):
    """A missing field is the same as null."""
    empty = {"ts": "2025-01-01T00:30:00Z", "name": "T1", **without}
    reply([empty, average()])
    assert [record["value"] for record in client.read(["T1"], **AVG)] == [1.5]
    assert caplog.messages == ["Skipped 1 record(s) without a value for T1"]


@pytest.mark.parametrize(("kwargs", "row"), READS[1:])
def test_no_record_has_a_value(reply, client, caplog, kwargs, row):
    reply([{k: v for k, v in row(name).items() if k in ("ts", "name")} for name in ("T1", "T2")])
    assert client.read(["T1", "T2"], **kwargs) == []
    assert caplog.messages == ["No data for T1, T2"]


def test_nested_status(reply, client):
    reply([history(status=0), history(status=[0])])
    with pytest.raises(AspenSqlError, match="status of T1 is list"):
        client.read(["T1"], include=IncludeFields.STATUS, **RAW)


def test_partial_result_is_not_cached(mock_api):
    """An error record between rows once gave a result without the other tags."""
    route = mock_api.post(f"{BASE_URL}/SQL")
    route.mock(return_value=httpx.Response(200, json=[average(), ERROR, average("T2")]))
    with AspenClient(BASE_URL, datasource="IP21", cache=True) as client:
        for _ in range(2):
            with pytest.raises(AspenSqlError):
                client.read(["T1", "T2"], **AVG)
    assert route.call_count == 2


def test_strange_definitions_keep_the_values(mock_api, client):
    """The values were read already: their types are decided without the definitions."""
    for text in (DEEP, '["text"]', json.dumps([{"name": "T1", "DEFINITION": "x"}, ERROR])):
        mock_api.post(f"{BASE_URL}/SQL").mock(
            side_effect=[httpx.Response(200, json=[history()]), httpx.Response(200, text=text)]
        )
        assert [record["value"] for record in client.read(["T1"], **RAW)] == [1.5]
        client.clear_cache()  # forgets the rejected look-up


COLS = [{"i": 0, "n": "ts"}, {"i": 1, "n": "name"}, {"i": 2, "n": "avg"}]
FIELDS = [{"i": 0, "v": "2025-01-01T01:00:00Z"}, {"i": 1, "v": "T1"}, {"i": 2, "v": 1.5}]


class TestResultSets:
    """The format with a result set, which aggregates understand as well."""

    def test_good_reply(self, reply, client):
        reply({"data": [{"cols": COLS, "rows": [{"fld": FIELDS}]}]})
        assert [record["value"] for record in client.read(["T1"], **AVG)] == [1.5]

    def test_row_without_a_value(self, reply, client, caplog):
        """The column is declared, so the row has no value for it."""
        reply({"data": [{"cols": COLS, "rows": [{"fld": FIELDS[:2]}, {"fld": FIELDS}]}]})
        assert [record["value"] for record in client.read(["T1"], **AVG)] == [1.5]
        assert caplog.messages == ["Skipped 1 record(s) without a value for T1"]

    def test_undeclared_value_column(self, reply, client):
        reply({"data": [{"cols": COLS[:2], "rows": [{"fld": FIELDS}]}]})
        with pytest.raises(AspenSqlError, match="no column 'avg', columns"):
            client.read(["T1"], **AVG)

    @pytest.mark.parametrize(
        "result_set",
        [
            {"cols": None, "rows": [{"fld": FIELDS}]},
            {"cols": COLS, "rows": None},
            {"cols": COLS, "rows": 5},
            {"cols": COLS, "rows": {"fld": FIELDS}},
            {"cols": COLS, "rows": [{"fld": None}]},
            {"cols": COLS, "rows": [{"fld": FIELDS}, {"other": 1}]},
            {"cols": COLS, "rows": [{"fld": FIELDS}, "text"]},
            {"cols": COLS, "rows": [{"fld": [{"i": [0], "v": 1}, 5]}]},
            {"cols": [{"i": [0], "n": "ts"}, *COLS[1:]], "rows": [{"fld": FIELDS}]},
        ],
    )
    def test_malformed(self, reply, client, result_set):
        reply({"data": [result_set]})
        with pytest.raises(AspenSqlError, match="Unexpected"):
            client.read(["T1"], **AVG)


class TestDescriptionSearch:
    @pytest.mark.parametrize(
        "rows",
        [
            5,
            None,
            {"fld": []},
            ["text"],
            [{"no_fld": 1}],
            [{"fld": None}],
            [{"fld": []}],
            [{"fld": [{"i": 1, "v": "Pump"}]}],
            [{"fld": ["T1", "Pump"]}],
            [{"fld": [{"i": 0, "v": None}, {"i": 1, "v": "Pump"}]}],
        ],
    )
    def test_malformed(self, reply, client, rows):
        reply({"data": [{"rows": rows}]})
        with pytest.raises(AspenSqlError, match="Unexpected SQL search response"):
            client.search(description="pump")

    def test_deep_nesting(self, reply, client):
        reply(DEEP)
        with pytest.raises(AspenSqlError, match="Unexpected SQL"):
            client.search(description="pump")

    def test_row_with_only_a_name(self, reply, client):
        """It is a tag without a description, and the others keep theirs."""
        named = {"fld": [{"i": 0, "v": "T1"}, {"i": 1, "v": "Pump"}]}
        reply({"data": [{"rows": [{"fld": [{"i": 0, "v": "T2"}]}, named]}]})
        found = [{"name": "T2", "description": ""}, {"name": "T1", "description": "Pump"}]
        assert client.search(description="*", include=IncludeFields.DESCRIPTION) == found
        assert client.search(description="pump") == ["T1"]

    def test_only_a_name_in_a_search_by_name(self, mock_api, client, caplog):
        tags = {"data": {"tags": [{"t": "T1"}, {"t": "T2"}]}}
        mock_api.get(f"{BASE_URL}/Browse").mock(return_value=httpx.Response(200, json=tags))
        named = {"fld": [{"i": 0, "v": "T1"}, {"i": 1, "v": "Pump"}]}
        rows = [named, {"fld": [{"i": 0, "v": "T2"}]}]
        reply = httpx.Response(200, json={"data": [{"rows": rows}]})
        mock_api.post(f"{BASE_URL}/SQL").mock(return_value=reply)
        assert client.search("T*", include=IncludeFields.DESCRIPTION) == [
            {"name": "T1", "description": "Pump"},
            {"name": "T2", "description": ""},
        ]
        assert not caplog.messages


class TestBrowse:
    @pytest.mark.parametrize(
        "body",
        [
            {"data": {}},
            {"data": {"message": "maintenance"}},
            {"data": {"result": {}}},
            {"data": {"result": "ok"}},
            {"data": {"tags": None}},
            {"data": {"tags": [{"t": None}, {"name": "T1"}]}},
            pytest.param(DEEP, id="deep"),
        ],
    )
    @pytest.mark.parametrize("hybrid", [False, True])
    def test_malformed(self, reply, client, body, hybrid):
        reply(body)
        with pytest.raises(AspenBrowseError, match="Unexpected Browse response"):
            client.search("T*", **(SPAN if hybrid else {}))

    def test_error_without_text(self, reply, client):
        reply({"data": {"result": {"er": 5, "es": ["x"]}}})
        with pytest.raises(AspenBrowseError, match="Unknown error"):
            client.search("T*")


def test_random_replies_raise_only_aspen_errors(mock_api):
    """Any JSON in any place of a reply gives a result or an AspenError."""
    rng = random.Random(1)
    odd = [None, True, 0, -1, 1.5, 2**70, "", "x", "NaT", [], [1], {}, {"i": 0}, [[None]]]
    odd += ["2025-01-01T00:30:00", "2025-01-01T00:30:00+05:00", "01-Jan-25 00:10:00", "9999-12-31"]
    bodies = [
        [history(status=0), history("T2"), average(), current()],
        {"data": [{"cols": COLS, "rows": [{"fld": FIELDS}, {"fld": FIELDS}]}]},
        {"data": {"tags": [{"t": "T1", "n": "x"}, {"t": "T2"}], "result": {"er": 0, "es": ""}}},
    ]

    def damage(value):
        if rng.random() < 0.08:
            return rng.choice(odd)
        if isinstance(value, list):
            return [damage(item) for item in value]
        if isinstance(value, dict):
            return {k: damage(v) for k, v in value.items() if rng.random() > 0.04}
        return value

    sql, browse = mock_api.post(f"{BASE_URL}/SQL"), mock_api.get(f"{BASE_URL}/Browse")
    failed = 0
    with AspenClient(BASE_URL, datasource="IP21", server_timezone="Europe/Berlin") as client:
        for _ in range(400):
            response = httpx.Response(200, json=damage(rng.choice(bodies)))
            sql.mock(return_value=response)
            browse.mock(return_value=response)
            read = {"include": IncludeFields.ALL, "output": rng.choice(list(OutputFormat))}
            for call in (
                lambda read=read: client.read(["T1", "T2"], **RAW, **read, limit=1),
                lambda read=read: client.read(["T1", "T2"], **AVG, **read),
                lambda read=read: client.read(["T1", "T2"], **read),
                lambda: client.search("T*"),
                lambda: client.search(description="x", include=IncludeFields.ALL),
            ):
                try:
                    call()
                except AspenError:
                    failed += 1
            client.clear_cache()
    assert failed > 400
