"""Tests for value types decided by the tag's definition.

Analog tags are numbers; text and discrete tags are strings, also when every value of a
read looks like a number. The definitions are read once per tag and remembered.
"""

from __future__ import annotations

import logging
import random
import re
import threading
from collections.abc import Iterator
from typing import Any

import httpx
import numpy as np
import pandas as pd
import pytest
import respx

import aspy21.client as client_module
from aspy21 import (
    AspenCache,
    AspenClient,
    AspenSqlError,
    IncludeFields,
    OutputFormat,
    ReaderType,
    tag_types,
)
from aspy21.tag_types import TagType, TagTypeStore, parse_definitions

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SQL_URL = f"{BASE_URL}/SQL"
RANGE: dict[str, Any] = {"start": "2025-01-01 00:00:00", "end": "2025-01-01 01:00:00"}
DATAFRAME, JSON = OutputFormat.DATAFRAME, OutputFormat.JSON
SQL_ERROR = [{"AtPD_ErrorCode": -1, "AtPD_ErrorString": "no such column"}]


class Server:
    """A mocked IP.21 server that answers data, definition and Browse requests."""

    def __init__(self) -> None:
        self.values: dict[str, list] = {}
        self.statuses: dict[str, list] = {}
        self.definitions: dict[str, object] = {}
        self.definition_field = "DEFINITION"  # IP.21 returns this name in capitals
        self.definition_reply: httpx.Response | Exception | None = None
        self.lookups: list[list[str]] = []  # tag names of each definition request
        self.lookup_requests: list[httpx.Request] = []
        self.data_requests = 0

    def add(self, name: str, definition: object, values: list, statuses: list | None = None):
        self.values[name] = values
        if statuses is not None:
            self.statuses[name] = statuses
        if definition is not None:
            self.definitions[name] = definition

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            tags = [{"t": name, "m": "IP_MAP"} for name in self.values]
            return httpx.Response(200, json={"data": {"tags": tags}})
        query = request.content.decode()
        asked = {name.upper() for name in re.findall(r"'([^']*)'", query.split("where")[-1])}
        if "definition" in query:
            self.lookups.append(sorted(asked))
            self.lookup_requests.append(request)
            if isinstance(self.definition_reply, Exception):
                raise self.definition_reply
            if self.definition_reply is not None:
                return self.definition_reply
            rows = [
                {"name": name.lower(), self.definition_field: definition}
                for name, definition in self.definitions.items()
                if name.upper() in asked
            ]
            return httpx.Response(200, json=rows)
        self.data_requests += 1
        records = []
        if "all_records" in query:
            for name, values in self.values.items():
                if name.upper() in asked:
                    record = {"name": name, "name->ip_input_value": values[0]}
                    record["name->ip_input_quality"] = self.statuses.get(name, [0])[0]
                    records.append(record)
        elif "FROM aggregates" in query:
            for name, values in self.values.items():
                if f"'{name}'" in query:
                    ts = "2025-01-01T01:00:00Z"
                    records += [{"ts": ts, "name": name, "avg": value} for value in values]
        else:
            for name, values in self.values.items():
                if name.upper() not in asked:
                    continue
                for i, value in enumerate(values):
                    record = {"ts": f"2025-01-01T00:{i:02d}:00Z", "name": name, "value": value}
                    if name in self.statuses:
                        record["status"] = self.statuses[name][i]
                    records.append(record)
        limit = re.search(r' m="(\d+)"', query)
        if limit:
            records = records[: int(limit[1])]
        return httpx.Response(200, json=records)


@pytest.fixture
def server() -> Iterator[Server]:
    fake = Server()
    with respx.mock:
        respx.route(host="aspen.local").mock(side_effect=fake)
        yield fake


def new_client(**kwargs: Any) -> AspenClient:
    return AspenClient(BASE_URL, datasource="IP21", **kwargs)


def read(tags: list[str], read_type: ReaderType, output: OutputFormat, **kwargs: Any) -> Any:
    client_args = kwargs.pop("client", {})
    if read_type is not ReaderType.SNAPSHOT:
        kwargs = {**RANGE, **kwargs}
    with new_client(**client_args) as client:
        return client.read(tags, read_type=read_type, output=output, **kwargs)


def values_of(result: Any, tag: str) -> list:
    """The values of a tag that are not missing, from either output format."""
    if isinstance(result, pd.DataFrame):
        return result[tag].dropna().tolist()
    return [r["value"] for r in result if r["tag"] == tag and r["value"] is not None]


READ_TYPES = [ReaderType.RAW, ReaderType.INT, ReaderType.SNAPSHOT]
each_read = pytest.mark.parametrize("read_type", READ_TYPES)
each_history = pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.INT])
each_output = pytest.mark.parametrize("output", [JSON, DATAFRAME])
each_text = pytest.mark.parametrize("definition", ["IP_TextDef", "IP_DiscreteDef"])


@each_output
@each_read
@each_text
class TestTextAndDiscreteTags:
    @pytest.mark.parametrize("value", ["2", "01", "2.50", "1E5", "-3", "12345678901234567890"])
    def test_numeric_looking_text_stays_text(self, server, definition, read_type, output, value):
        server.add("VALVE", definition, [f"  {value}  "])

        assert values_of(read(["VALVE"], read_type, output), "VALVE") == [value]

    @pytest.mark.parametrize(
        ("number", "text"),
        [(2, "2"), (0, "0"), (2.0, "2"), (2.5, "2.5"), (-1, "-1"), (0.0000001, "0.0000001")],
    )
    def test_json_numbers_become_text(self, server, definition, read_type, output, number, text):
        server.add("VALVE", definition, [number])

        values = values_of(read(["VALVE"], read_type, output), "VALVE")

        assert values == [text]
        assert type(values[0]) is str

    @pytest.mark.parametrize("value", [">>>>", "<<<<", "?x", "> 5"])
    def test_other_markers_are_never_touched(self, server, definition, read_type, output, value):
        server.add("VALVE", definition, [value])

        assert values_of(read(["VALVE"], read_type, output), "VALVE") == [value]


def value_and_status(result: Any, tag: str) -> tuple[object, object]:
    """The only value of a tag, None if missing, and its status."""
    if isinstance(result, pd.DataFrame):
        value = result[tag].iloc[0]
        return (None if pd.isna(value) else value), result[f"{tag}_status"].iloc[0]
    (record,) = result
    return record["value"], record["status"]


@each_output
@each_text
@pytest.mark.parametrize("missing", [None, "", "   ", "?", "  ????????  ", "nan"])
def test_missing_text_snapshot(server, definition, output, missing):
    server.add("VALVE", definition, [missing], statuses=[8])

    result = read(["VALVE"], ReaderType.SNAPSHOT, output, include=IncludeFields.STATUS)

    assert value_and_status(result, "VALVE") == (None, 8)


@each_output
@each_history
@each_text
class TestTextHistory:
    @pytest.mark.parametrize("value", ["", "   ", "?", "  ????????  ", "nan"])
    def test_blanks_and_question_marks_are_values(
        self, server, definition, read_type, output, value
    ):
        """Kept also when the read holds nothing else: a blank can be a real state."""
        server.add("VALVE", definition, [value], statuses=[8])

        result = read(["VALVE"], read_type, output, include=IncludeFields.STATUS)

        assert value_and_status(result, "VALVE") == (value.strip(), 8)
        assert values_of(read(["VALVE"], read_type, output), "VALVE") == [value.strip()]

    def test_null_is_missing(self, server, definition, read_type, output):
        server.add("VALVE", definition, [None], statuses=[8])

        result = read(["VALVE"], read_type, output, include=IncludeFields.STATUS)

        assert value_and_status(result, "VALVE") == (None, 8)

    def test_type_does_not_depend_on_the_values_read(self, server, definition, read_type, output):
        server.add("VALVE", definition, ["OPEN", "2"])
        both = values_of(read(["VALVE"], read_type, output), "VALVE")
        server.add("VALVE", definition, ["2"])
        alone = values_of(read(["VALVE"], read_type, output), "VALVE")

        assert both == ["OPEN", "2"]
        assert alone == ["2"]

    def test_missing_values_among_text_and_numbers(self, server, definition, read_type, output):
        server.add("VALVE", definition, [" OPEN ", "", None, "????", 2, 3.0, "4"])

        result = read(["VALVE"], read_type, output)

        assert values_of(result, "VALVE") == ["OPEN", "", "????", "2", "3", "4"]
        assert len(result) == (7 if output is DATAFRAME else 6)

    def test_json_numbers_with_a_null(self, server, definition, read_type, output):
        server.add("VALVE", definition, [2, None, 3])

        assert values_of(read(["VALVE"], read_type, output), "VALVE") == ["2", "3"]


@each_output
@each_text
@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.INT])
@pytest.mark.parametrize("other", [None, 1.5])
@pytest.mark.parametrize("number", [2**53 + 1, -(2**53) - 1, 1234567890123456789, 10**24 + 1])
def test_long_json_integer_keeps_every_digit(server, definition, output, read_type, other, number):
    """Also next to a null or a fraction, which would make a float column.

    2**53 + 1 is the first integer that a float cannot hold.
    """
    server.add("BATCH", definition, [number, other, 7])

    values = values_of(read(["BATCH"], read_type, output), "BATCH")

    assert values == [str(number), *(["1.5"] if other else []), "7"]


@each_output
@each_text
def test_long_json_integer_in_a_snapshot_keeps_every_digit(server, definition, output):
    server.add("BATCH", definition, [2**53 + 1])
    server.add("OTHER", definition, [None])

    result = read(["BATCH", "OTHER"], ReaderType.SNAPSHOT, output)

    assert values_of(result, "BATCH") == ["9007199254740993"]


@pytest.mark.parametrize("definition", ["IP_AnalogDef", "MyOwnDef", None])
@pytest.mark.parametrize("others", [[None], [1.5] * 20])
def test_long_json_integer_of_other_tags_is_a_float(server, caplog, definition, others):
    """Numbers stay a float column, without a warning about text."""
    server.add("X", definition, [2**53 + 1, *others])

    df = read(["X"], ReaderType.RAW, DATAFRAME)
    data = read(["X"], ReaderType.RAW, JSON)

    assert df["X"].dtype == np.float64
    assert df["X"].isna().sum() == others.count(None)
    assert [type(value) for value in values_of(data, "X")] == [float] * len(data)
    assert "returned as text" not in caplog.text


@each_text
def test_column_without_values_has_the_dtype_of_text(server, definition):
    server.add("EMPTY", definition, [None, None])
    server.add("VALVE", definition, ["OPEN", "2"])

    df = read(["EMPTY", "VALVE"], ReaderType.RAW, DATAFRAME)

    assert df["EMPTY"].dtype == df["VALVE"].dtype == pd.Series(["text"]).dtype
    assert df["EMPTY"].isna().all()


class TestAnalogTags:
    @each_output
    @each_history
    @pytest.mark.parametrize("marker", [">", ">>>>>>>>", " <<<< "])
    def test_out_of_format_values_are_missing_in_history(self, server, read_type, output, marker):
        server.add("TEMP", "IP_AnalogDef", ["  1.5", marker, "   2"], statuses=[0, 0, 0])

        result = read(["TEMP"], read_type, output)
        with_status = read(["TEMP"], read_type, output, include=IncludeFields.STATUS)

        assert values_of(result, "TEMP") == [1.5, 2.0]
        assert len(with_status) == 3
        if output is DATAFRAME:
            assert result["TEMP"].dtype == np.float64
            assert with_status["TEMP_status"].tolist() == [0, 0, 0]
        else:
            assert [r["value"] for r in with_status] == [1.5, None, 2.0]

    @each_output
    @pytest.mark.parametrize("marker", [">>>>>>>>", "<<<<"])
    def test_snapshot_keeps_the_text(self, server, output, marker):
        server.add("TEMP", "IP_AnalogDef", [f" {marker} "])
        server.add("PRESS", "IP_AnalogDef", ["  1.5"])

        result = read(["TEMP", "PRESS"], ReaderType.SNAPSHOT, output)

        assert values_of(result, "TEMP") == [marker]
        assert values_of(result, "PRESS") == [1.5]

    @each_output
    @each_read
    @pytest.mark.parametrize(
        ("text", "number"),
        [
            ("  52.8", 52.8),
            ("1E5", 1e5),
            ("-1.5e-03", -0.0015),
            ("007", 7.0),
            ("0.12345678901234567", 0.12345678901234567),
        ],
    )
    def test_every_number_is_a_number(self, server, read_type, output, text, number):
        server.add("TEMP", "IP_AnalogDef", [text])

        assert values_of(read(["TEMP"], read_type, output), "TEMP") == [number]

    @each_output
    @each_history
    def test_question_marks_and_blanks_are_missing(self, server, read_type, output):
        server.add("TEMP", "IP_AnalogDef", ["1.5", "????", "", None, "2"])

        assert values_of(read(["TEMP"], read_type, output), "TEMP") == [1.5, 2.0]

    @each_history
    def test_other_text_keeps_the_column_as_text(self, server, read_type, caplog):
        """Markers are missing all the same, and do not count for the warning."""
        server.add("TEMP", "IP_AnalogDef", [*["1.5"] * 9, "Bad", ">>>>", "????", ""])

        values = values_of(read(["TEMP"], read_type, JSON), "TEMP")

        assert values == ["1.5"] * 9 + ["Bad"]
        assert "9 of 10 values are numbers, but 'Bad' is not a number" in caplog.text

    @each_output
    @each_history
    @pytest.mark.parametrize("marker", [">>>>", " <<<< ", "????", "", "   ", "nan", None])
    def test_markers_are_missing_next_to_other_text(self, server, read_type, output, marker):
        server.add("TEMP", "IP_AnalogDef", [" 1.5", marker, "Bad ", "2"], statuses=[0, 8, 0, 0])

        result = read(["TEMP"], read_type, output)
        with_status = read(["TEMP"], read_type, output, include=IncludeFields.STATUS)

        assert values_of(result, "TEMP") == ["1.5", "Bad", "2"]
        assert values_of(with_status, "TEMP") == ["1.5", "Bad", "2"]
        if output is DATAFRAME:
            assert result["TEMP"].isna().tolist() == [False, True, False, False]
            assert with_status["TEMP_status"].tolist() == [0, 8, 0, 0]
        else:
            assert len(result) == 3
            assert (with_status[1]["value"], with_status[1]["status"]) == (None, 8)

    @each_history
    def test_unknown_definition_keeps_markers_next_to_text(self, server, read_type):
        server.add("X", "MyOwnDef", ["1.5", ">>>>", "", "????", "Bad"])

        values = values_of(read(["X"], read_type, JSON), "X")

        assert values == ["1.5", ">>>>", "", "????", "Bad"]

    @pytest.mark.parametrize("storage", ["python", "pyarrow"])
    def test_text_with_a_marker_character_is_not_missing(self, server, storage):
        if storage == "pyarrow":
            pytest.importorskip("pyarrow")
        values = ["1.5", "x<", "?bad", ">x", "3"]
        server.add("TEMP", "IP_AnalogDef", values)

        with pd.option_context("mode.string_storage", storage):
            result = read(["TEMP"], ReaderType.RAW, JSON)

        assert values_of(result, "TEMP") == values

    def test_json_integers_stay_integers(self, server):
        server.add("COUNT", "IP_AnalogDef", [1, 2])

        values = values_of(read(["COUNT"], ReaderType.RAW, JSON), "COUNT")

        assert [type(value) for value in values] == [int, int]


class TestOtherDefinitions:
    """Without one of the three definitions the values decide, as before."""

    @pytest.mark.parametrize("definition", [None, "MyOwnDef", "", 7])
    def test_values_decide(self, server, definition):
        server.add("X", definition, ["OPEN", "2"])
        assert values_of(read(["X"], ReaderType.RAW, JSON), "X") == ["OPEN", "2"]
        server.add("X", definition, ["2", ">>>>"])
        assert values_of(read(["X"], ReaderType.RAW, JSON), "X") == ["2", ">>>>"]
        server.add("X", definition, ["2"])
        assert values_of(read(["X"], ReaderType.RAW, JSON), "X") == [2.0]

    @pytest.mark.parametrize("definition", [" ip_textdef ", "IP_TEXTDEF"])
    def test_definition_case_and_padding_do_not_matter(self, server, definition):
        server.add("X", definition, ["2"])
        assert values_of(read(["X"], ReaderType.RAW, JSON), "X") == ["2"]

    @pytest.mark.parametrize("field", ["definition", "Definition", "DEFINITION"])
    def test_field_name_case_does_not_matter(self, server, field):
        server.definition_field = field
        server.add("X", "IP_TextDef", ["2"])
        assert values_of(read(["X"], ReaderType.RAW, JSON), "X") == ["2"]


class TestLookup:
    def test_one_request_for_all_new_tags(self, server):
        for i in range(5):
            server.add(f"T{i}", "IP_TextDef", ["1"])

        read(["T0", "T1"], ReaderType.RAW, JSON)
        read(["T0", "T1", "T2", "T3", "T4"], ReaderType.INT, JSON)
        read(["T4", "T0"], ReaderType.SNAPSHOT, JSON)

        assert server.lookups == [["T0", "T1"], ["T2", "T3", "T4"]]

    def test_tag_names_are_case_insensitive(self, server):
        server.add("VALVE.PV", "IP_TextDef", ["2"])

        first = read(["valve.pv"], ReaderType.RAW, JSON)
        second = read(["Valve.PV"], ReaderType.RAW, DATAFRAME)

        assert values_of(first, "valve.pv") == ["2"]
        assert values_of(second, "Valve.PV") == ["2"]
        assert len(server.lookups) == 1

    @pytest.mark.parametrize("cache", [False, True])
    def test_shared_by_all_clients_with_the_same_identity(self, server, cache):
        server.add("T", "IP_TextDef", ["1"])
        for auth in [("a", "secret"), ("a", "secret"), ("b", "secret"), None, None]:
            read(["T"], ReaderType.RAW, JSON, client={"auth": auth, "cache": cache})

        assert len(server.lookups) == 3
        assert "secret" not in repr(tag_types.TAG_TYPES._entries)

    def test_kept_apart_by_datasource(self, server):
        server.add("T", "IP_TextDef", ["1"])
        with new_client() as client:
            client.read(["T"], **RANGE)
            client.datasource = "OTHER"
            client.read(["T"], **RANGE)

        assert len(server.lookups) == 2
        assert b'ds="OTHER"' in server.lookup_requests[1].content

    def test_datasource_changed_during_the_read(self, server, monkeypatch):
        """The definitions come from the datasource that the values came from."""
        server.add("T", "IP_TextDef", ["007"])
        with new_client() as client:
            reader = client._readers[-1]
            original = reader.read

            def changing_read(**kwargs):
                result = original(**kwargs)
                client.datasource = "OTHER"
                return result

            monkeypatch.setattr(reader, "read", changing_read)
            client.read(["T"], **RANGE)

        assert b'ds="IP21"' in server.lookup_requests[0].content

    def test_a_name_without_a_definition_is_asked_for_again_after_10_minutes(
        self, server, monkeypatch
    ):
        now = 1000.0
        monkeypatch.setattr(tag_types.time, "monotonic", lambda: now)
        server.add("OLD", "IP_TextDef", ["1"])
        assert values_of(read(["OLD", "NEW"], ReaderType.RAW, JSON), "NEW") == []

        server.add("NEW", "IP_TextDef", ["1"])
        now += 599
        assert values_of(read(["OLD", "new"], ReaderType.RAW, JSON), "new") == [1.0]
        assert server.lookups == [["NEW", "OLD"]]
        now += 1
        assert values_of(read(["OLD", "new"], ReaderType.RAW, JSON), "new") == ["1"]
        assert server.lookups == [["NEW", "OLD"], ["NEW"]]

    def test_clear_cache_forgets_names_without_a_definition(self, server):
        with new_client() as client:
            client.read(["T"], **RANGE)
            server.add("T", "IP_TextDef", ["1"])
            client.clear_cache()
            assert values_of(client.read(["T"], **RANGE), "T") == ["1"]

    def test_custom_definition_is_remembered(self, server):
        server.add("T", "MyOwnDef", ["1"])
        read(["T"], ReaderType.RAW, JSON)
        read(["T"], ReaderType.RAW, JSON)

        assert len(server.lookups) == 1

    @each_read
    def test_definitions_are_looked_up_before_the_values(self, server, read_type):
        """A server that does not answer is noticed before the values are read."""
        server.add("T", "IP_TextDef", ["1"])
        server.definition_reply = httpx.Response(503)
        with pytest.raises(httpx.HTTPStatusError):
            read(["T"], read_type, JSON)
        assert server.data_requests == 0

    def test_a_misspelt_name_is_looked_up_once(self, server):
        server.add("T", "IP_TextDef", ["1"])
        for _ in range(3):
            read(["T", "NONE"], ReaderType.RAW, JSON)
            read(["none"], ReaderType.RAW, JSON)

        assert server.lookups == [["NONE", "T"]]

    @each_output
    def test_aggregates_need_no_lookup(self, server, output):
        server.add("T", "IP_TextDef", [1.5])

        result = read(["T"], ReaderType.AVG, output)

        assert values_of(result, "T") == [1.5]
        assert server.lookups == []

    def test_tag_name_is_escaped(self, server):
        server.add("O'B&<", "IP_TextDef", ["1"])
        with new_client() as client:
            client.read(["O'B&<"], **RANGE)

        assert b"'O''B&<'" in server.lookup_requests[0].content

    def test_hybrid_search(self, server):
        server.add("VALVE1", "IP_DiscreteDef", ["2"])
        server.add("VALVE2", "IP_AnalogDef", ["2"])
        with new_client() as client:
            data = client.search("VALVE*", **RANGE)

        assert values_of(data, "VALVE1") == ["2"]
        assert values_of(data, "VALVE2") == [2.0]
        assert server.lookups == [["VALVE1", "VALVE2"]]

    def test_provided_http_client(self, server):
        """The look-up sends the credentials of the read, also those from base_url."""
        server.add("T", "IP_TextDef", ["1"])
        url = BASE_URL.replace("https://", "https://user:pass@")
        with httpx.Client() as http:
            for _ in range(2):
                client = AspenClient(url, datasource="IP21", http_client=http)
                assert values_of(client.read(["T"], **RANGE), "T") == ["1"]

        assert len(server.lookups) == 1
        assert server.lookup_requests[0].headers["Authorization"].startswith("Basic ")

    def test_invalidate_cache_without_arguments_forgets(self, server):
        server.add("T", "IP_TextDef", ["1"])
        with new_client() as client:
            client.read(["T"], **RANGE)
            client.invalidate_cache(tags=["T"])
            client.read(["T"], **RANGE)
            assert len(server.lookups) == 1
            client.invalidate_cache()
            client.read(["T"], **RANGE)
            assert len(server.lookups) == 2
            client.clear_cache()
            client.read(["T"], **RANGE)
            assert len(server.lookups) == 3

    def test_clear_cache_during_a_lookup(self, server, monkeypatch):
        """A reply asked for before clear_cache() must not bring the old type back."""
        server.add("T", "IP_TextDef", ["2"])
        with new_client() as client:

            def send_and_clear(*args: Any, **kwargs: Any) -> httpx.Response:
                response = send(*args, **kwargs)
                client.clear_cache()
                return response

            send = client_module.send
            monkeypatch.setattr(client_module, "send", send_and_clear)
            assert values_of(client.read(["T"], **RANGE), "T") == ["2"]
            monkeypatch.setattr(client_module, "send", send)
            server.add("T", "IP_AnalogDef", ["2"])

            assert values_of(client.read(["T"], **RANGE), "T") == [2.0]


class TestLookupFailures:
    @pytest.mark.parametrize(
        "reply",
        [
            httpx.Response(200, json=SQL_ERROR),
            httpx.Response(200, text="<html>"),
            httpx.Response(200, json={"rows": 1}),
            httpx.Response(200, json=[{"name": "a"}, {"name": "b", "DESCRIPTION": "x"}]),
            httpx.Response(500),
            httpx.Response(403),
            httpx.Response(404),
        ],
    )
    def test_rejected_lookup_warns_once_and_values_decide(self, server, caplog, reply):
        for name in ("A", "B"):
            server.add(name, "IP_TextDef", ["1"])
        server.definition_reply = reply

        with caplog.at_level(logging.WARNING):
            data = read(["A", "B"], ReaderType.RAW, JSON)

        assert values_of(data, "A") == values_of(data, "B") == [1.0]
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "definition" in warnings[0]

    @pytest.mark.parametrize("definition", [None, "", "  "])
    def test_empty_definitions_are_no_rejection(self, server, caplog, definition):
        server.add("A", "IP_TextDef", ["1"])
        server.definition_reply = httpx.Response(
            200, json=[{"name": "a", "DEFINITION": definition}]
        )
        assert values_of(read(["A"], ReaderType.RAW, JSON), "A") == [1.0]
        assert not [r for r in caplog.records if r.levelname == "WARNING"]
        assert read(["A"], ReaderType.RAW, JSON)
        assert len(server.lookups) == 1

    @pytest.mark.parametrize(
        ("reply", "error"),
        [
            (httpx.Response(403), httpx.HTTPStatusError),
            (httpx.Response(500), httpx.HTTPStatusError),
            (httpx.Response(200, json=SQL_ERROR), AspenSqlError),
        ],
    )
    def test_a_server_that_refuses_the_values_as_well(
        self, server, monkeypatch, caplog, reply, error
    ):
        """It did not refuse the definitions: they are asked for again with the next read."""
        server.add("A", "IP_TextDef", ["1"])
        respx.mock.clear()
        route = respx.route(host="aspen.local").mock(return_value=reply)
        with pytest.raises(error):
            read(["A"], ReaderType.RAW, JSON)
        assert route.call_count == 2
        assert "definitions unavailable" not in caplog.text
        route.mock(side_effect=server)

        assert values_of(read(["A"], ReaderType.RAW, JSON), "A") == ["1"]

    def test_a_wrong_password_is_sent_once(self, server):
        server.definition_reply = httpx.Response(401)
        with pytest.raises(httpx.HTTPStatusError, match="401"):
            read(["A"], ReaderType.RAW, JSON, client={"auth": ("a", "wrong")})

        assert (len(server.lookups), server.data_requests) == (1, 0)

    def test_rejected_lookup_keeps_the_types_already_known(self, server):
        server.add("A", "IP_TextDef", ["1"])
        server.add("B", "IP_TextDef", ["1"])
        read(["A"], ReaderType.RAW, JSON)
        server.definition_reply = httpx.Response(200, json=SQL_ERROR)

        data = read(["A", "B"], ReaderType.RAW, JSON)

        assert values_of(data, "A") == ["1"]
        assert values_of(data, "B") == [1.0]

    def test_rejection_is_remembered_for_10_minutes(self, server, caplog, monkeypatch):
        now = 1000.0
        monkeypatch.setattr(tag_types.time, "monotonic", lambda: now)
        server.add("A", "IP_TextDef", ["1"])
        server.add("B", "IP_TextDef", ["1"])
        read(["A"], ReaderType.RAW, JSON)
        server.definition_reply = httpx.Response(200, json=SQL_ERROR)

        def values() -> list:
            data = read(["A", "B"], ReaderType.RAW, JSON)
            return [values_of(data, "A"), values_of(data, "B")]

        assert values() == [["1"], [1.0]]
        server.definition_reply = None
        now += 599
        assert values() == [["1"], [1.0]]
        assert len(server.lookups) == 2
        assert caplog.text.count("definitions unavailable") == 1
        now += 1
        assert values() == [["1"], ["1"]]
        assert len(server.lookups) == 3

    def test_rejection_is_remembered_per_identity(self, server):
        server.add("A", "IP_TextDef", ["1"])
        server.definition_reply = httpx.Response(403)
        read(["A"], ReaderType.RAW, JSON, client={"auth": ("a", "x")})
        server.definition_reply = None

        other = read(["A"], ReaderType.RAW, JSON, client={"auth": ("b", "x")})
        same = read(["A"], ReaderType.RAW, JSON, client={"auth": ("a", "x")})

        assert values_of(other, "A") == ["1"]
        assert values_of(same, "A") == [1.0]

    def test_clear_cache_forgets_the_rejection(self, server):
        server.add("A", "IP_TextDef", ["1"])
        server.definition_reply = httpx.Response(200, json=SQL_ERROR)
        with new_client() as client:
            client.read(["A"], **RANGE)
            server.definition_reply = None
            client.clear_cache()
            assert values_of(client.read(["A"], **RANGE), "A") == ["1"]

    def test_transient_error_is_not_remembered(self, server):
        server.add("A", "IP_TextDef", ["1"])
        server.definition_reply = httpx.Response(503)
        with pytest.raises(httpx.HTTPStatusError):
            read(["A"], ReaderType.RAW, JSON)
        server.definition_reply = None

        assert values_of(read(["A"], ReaderType.RAW, JSON), "A") == ["1"]

    def test_empty_reply_means_unknown(self, server, caplog):
        server.add("A", "IP_TextDef", ["1"])
        server.definition_reply = httpx.Response(200, content=b"")

        assert values_of(read(["A"], ReaderType.RAW, JSON), "A") == [1.0]
        assert not [r for r in caplog.records if r.levelname == "WARNING"]

    @pytest.mark.parametrize(
        ("reply", "error", "attempts"),
        [
            (httpx.ConnectError("down"), httpx.ConnectError, 3),
            (httpx.ReadTimeout("slow"), httpx.ReadTimeout, 1),
            *((httpx.Response(code), httpx.HTTPStatusError, 3) for code in (429, 502, 503, 504)),
        ],
    )
    def test_transient_errors_raise(self, server, reply, error, attempts):
        server.add("A", "IP_TextDef", ["1"])
        server.definition_reply = reply

        with pytest.raises(error):
            read(["A"], ReaderType.RAW, JSON)
        assert len(server.lookups) == attempts


class TestResultCache:
    @each_output
    def test_same_types_with_and_without_cache(self, server, output):
        server.add("VALVE", "IP_DiscreteDef", ["2", 3, ""])
        server.add("TEMP", "IP_AnalogDef", ["1.5", ">>>>", "2"])
        cache = AspenCache()
        results = []
        for tags in (["VALVE"], ["VALVE", "TEMP"], ["TEMP"]):
            for client in ({}, {"cache": cache}, {"cache": cache}):
                results.append(read(tags, ReaderType.RAW, output, client=client))

        assert cache.get_stats()["hits"] == 3
        for result in results[:6]:
            assert values_of(result, "VALVE") == ["2", "3", ""]
        for result in results[3:]:
            assert values_of(result, "TEMP") == [1.5, 2.0]

    def test_not_cached_after_a_rejected_lookup(self, server, monkeypatch):
        now = 1000.0
        monkeypatch.setattr(tag_types.time, "monotonic", lambda: now)
        server.add("VALVE", "IP_DiscreteDef", ["2"])
        with new_client(cache=True) as client:
            server.definition_reply = httpx.Response(200, json=SQL_ERROR)
            for _ in range(2):  # the second read sends no look-up
                assert values_of(client.read(["VALVE"], **RANGE), "VALVE") == [2.0]
            assert (server.data_requests, len(server.lookups)) == (2, 1)
            server.definition_reply = None
            now += 600
            assert values_of(client.read(["VALVE"], **RANGE), "VALVE") == ["2"]

    @pytest.mark.parametrize(
        "reply",
        [
            httpx.Response(200, content=b""),
            httpx.Response(200, json={"data": []}),
            httpx.Response(200, json=[{"name": "valve", "DEFINITION": None}]),
        ],
    )
    def test_not_cached_when_the_reply_lacks_a_tag_with_data(self, server, monkeypatch, reply):
        """The tag has just returned data, so a later look-up may well find it."""
        now = 1000.0
        monkeypatch.setattr(tag_types.time, "monotonic", lambda: now)
        server.add("VALVE", "IP_DiscreteDef", ["2"])
        with new_client(cache=True) as client:
            server.definition_reply = reply
            for _ in range(2):
                assert values_of(client.read(["VALVE"], **RANGE), "VALVE") == [2.0]
            assert (server.data_requests, len(server.lookups)) == (2, 1)
            server.definition_reply = None
            now += 600
            assert values_of(client.read(["VALVE"], **RANGE), "VALVE") == ["2"]

    @each_output
    def test_cached_with_a_misspelt_name(self, server, output):
        server.add("VALVE", "IP_DiscreteDef", ["2"])
        with new_client(cache=True) as client:
            for _ in range(5):
                result = client.read(["VALVE", "VLAVE"], output=output, **RANGE)
                assert values_of(result, "VALVE") == ["2"]

        assert (server.data_requests, len(server.lookups)) == (1, 1)

    def test_custom_definition_is_cached(self, server):
        server.add("X", "MyOwnDef", ["2"])
        with new_client(cache=True) as client:
            client.read(["X"], **RANGE)
            client.read(["X"], **RANGE)

        assert server.data_requests == 1

    def test_cached_read_sends_nothing(self, server):
        server.add("VALVE", "IP_DiscreteDef", ["2"])
        with new_client(cache=True) as client:
            first = client.read(["VALVE"], **RANGE)
            assert client.read(["VALVE"], **RANGE) == first

        assert (server.data_requests, len(server.lookups)) == (1, 1)


@each_output
def test_row_limit_with_re_reads(server, output, caplog):
    """The definitions of all tags are asked for once, however many data requests it takes."""
    server.add("VALVE1", "IP_DiscreteDef", ["1", "2", "3"])
    server.add("VALVE2", "IP_DiscreteDef", ["4", "5", "6"])
    server.add("TEMP", "IP_AnalogDef", ["7", ">>>>", "9"])

    result = read(["VALVE1", "VALVE2", "TEMP"], ReaderType.RAW, output, limit=2)

    assert values_of(result, "VALVE1") == ["1", "2"]
    assert values_of(result, "VALVE2") == ["4", "5"]
    assert values_of(result, "TEMP") == [7.0]
    assert server.data_requests > 1
    assert server.lookups == [["TEMP", "VALVE1", "VALVE2"]]
    assert "3 tags returned 2 rows, the row limit; values of VALVE1 after " in caplog.text


class TestStore:
    IDENTITY = ("https://server", "IP21", None)

    def test_types_do_not_expire(self, monkeypatch):
        now = 1000.0
        monkeypatch.setattr(tag_types.time, "monotonic", lambda: now)
        store = TagTypeStore(max_size=10)
        store.add(self.IDENTITY, {"A": TagType.TEXT})
        now += 10 * 365 * 24 * 3600
        store.add(self.IDENTITY, {"B": TagType.ANALOG})
        assert store.get(self.IDENTITY, ["A", "B"]) == {"A": TagType.TEXT, "B": TagType.ANALOG}

    def test_oldest_entries_leave_when_full(self):
        store = TagTypeStore(max_size=3)
        store.add(self.IDENTITY, {"A": TagType.TEXT, "B": TagType.TEXT, "C": TagType.TEXT})
        store.add(self.IDENTITY, {"A": TagType.ANALOG, "D": TagType.TEXT})

        assert store.get(self.IDENTITY, ["A", "B", "C", "D"]) == {
            "A": TagType.ANALOG,
            "C": TagType.TEXT,
            "D": TagType.TEXT,
        }
        assert len(store) == 3

    def test_names_without_a_definition(self, monkeypatch):
        now = 1000.0
        monkeypatch.setattr(tag_types.time, "monotonic", lambda: now)
        store = TagTypeStore(max_size=3)
        store.add(self.IDENTITY, {"A": TagType.TEXT}, undefined=["B", "C", "D", "E"])
        assert store.undefined(self.IDENTITY, "ABCDE") == {"C", "D", "E"}
        assert store.undefined(("other",), "ABCDE") == set()
        assert store.get(self.IDENTITY, "ABCDE") == {"A": TagType.TEXT}
        now += 300
        store.add(self.IDENTITY, {"C": TagType.TEXT}, undefined=["D"])
        assert store.undefined(self.IDENTITY, "ABCDE") == {"D", "E"}
        now += 300
        assert store.undefined(self.IDENTITY, "ABCDE") == {"D"}
        generation = store.generation
        store.clear()
        store.add(self.IDENTITY, {}, generation, undefined=["D"])
        assert store.undefined(self.IDENTITY, "ABCDE") == set()

    def test_many_new_tags_in_a_full_store(self):
        """The ones added or renewed last stay, whatever the number of new ones."""
        store = TagTypeStore(max_size=100)
        expected: dict[str, None] = {}  # in the order of their last add()
        rng = random.Random(0)
        for size in (1, 100, 99, 250, 3, 40, 100, 1):
            tags = [f"T{rng.randrange(400)}" for _ in range(size)]
            store.add(self.IDENTITY, dict.fromkeys(tags, TagType.TEXT))
            for tag in dict.fromkeys(tags):
                expected.pop(tag, None)
                expected[tag] = None
            expected = dict.fromkeys(list(expected)[-100:])
            assert [key for _, key in store._entries] == list(expected)

    def test_threads(self):
        store = TagTypeStore(max_size=50)
        errors: list[Exception] = []

        def work(number: int) -> None:
            try:
                for i in range(300):
                    key = f"T{number}-{i}"
                    store.add(self.IDENTITY, {key: TagType.TEXT})
                    store.get(self.IDENTITY, [key, "T0-1"])
                    if i % 100 == 0:
                        store.clear()
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        assert len(store) <= 50


def test_parse_definitions_skips_malformed_rows():
    rows = [
        {"name": "a", "DEFINITION": "IP_AnalogDef"},
        {"NAME": "B", "definition": "ip_textdef"},
        {"Name": "C", "Definition": "IP_DISCRETEDEF"},
        {"name": "D", "DEFINITION": "Other"},
        {"name": "E", "DEFINITION": None},
        {"name": "F", "DEFINITION": "  "},
        {"name": None, "DEFINITION": "IP_TextDef"},
        {"DEFINITION": "IP_TextDef"},
        {"name": "G"},
        "row",
    ]
    assert parse_definitions(rows) == {
        "A": TagType.ANALOG,
        "B": TagType.TEXT,
        "C": TagType.TEXT,
        "D": TagType.OTHER,
    }


def test_parse_definitions_without_the_field_is_an_error():
    """The message names the fields, not their values."""
    with pytest.raises(AspenSqlError, match=r"no definition field in 2 row\(s\).*DESC, name") as e:
        parse_definitions([{"name": "secret", "DESC": "hidden"}, "row"])
    assert "secret" not in str(e.value)
    assert "hidden" not in str(e.value)
    assert parse_definitions([]) == {}
