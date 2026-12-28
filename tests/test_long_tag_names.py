"""Tags with names longer than 24 characters, which IP.21 cuts in SQL replies.

The mock server compares the whole name in the WHERE clause, as IP.21 does, but returns only
its first 24 characters unless the query selects the name with a width.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from typing import Any

import httpx
import pandas as pd
import pytest
import respx

from aspy21 import AspenClient, IncludeFields, OutputFormat, ReaderType
from aspy21.query_builder import (
    SqlAggregatesQueryBuilder,
    SqlDefinitionQueryBuilder,
    SqlDescriptionQueryBuilder,
    SqlHistoryQueryBuilder,
    SqlSearchQueryBuilder,
    SqlSnapshotQueryBuilder,
)

from .conftest import reply_name

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
RANGE: dict[str, Any] = {"start": "2025-01-01 00:00:00", "end": "2025-01-01 01:00:00"}

CUT = "REACTOR 5 INLET PRESSURE"  # 24 characters: the start of both long names
LONG = f"{CUT} CONTROLLER OUTPUT"
OTHER = f"{CUT} CONTROLLER SETPOINT"
assert len(CUT) == 24

READ_TYPES = [
    ReaderType.SNAPSHOT,
    ReaderType.RAW,
    ReaderType.INT,
    ReaderType.AVG,
    ReaderType.MIN,
    ReaderType.MAX,
    ReaderType.RNG,
]
each_read = pytest.mark.parametrize("read_type", READ_TYPES)
each_history = pytest.mark.parametrize("read_type", READ_TYPES[1:])
each_output = pytest.mark.parametrize("output", list(OutputFormat))


class Server:
    """Answers Browse and every SQL query of the library for a set of tags."""

    def __init__(self) -> None:
        self.values: dict[str, list[Any]] = {}  # by stored name
        self.definitions: dict[str, str] = {}
        self.unreadable: set[str] = set()  # tags whose history gives an SQL error
        self.queries: list[str] = []

    def add(self, name: str, *values: Any, definition: str = "IP_AnalogDef") -> None:
        self.values[name] = list(values)
        self.definitions[name] = definition

    def sent(self, kind: str) -> list[str]:
        return [query for query in self.queries if f'g="aspy21_{kind}"' in query]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            tags = [{"t": name, "m": "IP_AnalogMap"} for name in self.values]
            return httpx.Response(200, json={"data": {"tags": tags}})
        query = request.content.decode()
        self.queries.append(query)
        # IP.21 returns the tags in the order of the query, by their stored names
        stored = {name.upper(): name for name in self.values}
        if 'g="aspy21_search"' in query:
            names = list(self.values)
        else:
            asked = [
                literal
                for clause in re.findall(
                    r"where name ?(?:=|in) ?(.*?)(?: and |\]\]>)", query, re.IGNORECASE
                )
                for literal in re.findall(r"'([^']*)'", clause)
            ]
            names = [stored[name.upper()] for name in asked if name.upper() in stored]
        history = 'g="aspy21_history"' in query or 'g="aspy21_aggregates"' in query
        if history and self.unreadable.intersection(names):
            error = {"AtPD_ErrorCode": -1, "AtPD_ErrorString": f"Cannot read {names[0]}"}
            return httpx.Response(200, json=[error])
        rows = [row for name in names for row in self.rows(name, query)]
        limit = re.search(r' m="(\d+)"', query)
        if limit:
            rows = rows[: int(limit[1])]
        if 'response="Original"' not in query:
            return httpx.Response(200, json=rows)
        fields = list(rows[0]) if rows else []
        result = {
            "cols": [{"i": i, "n": field} for i, field in enumerate(fields)],
            "rows": [
                {"fld": [{"i": i, "v": row[f]} for i, f in enumerate(fields)]} for row in rows
            ],
        }
        return httpx.Response(200, json={"data": [result]})

    def rows(self, name: str, query: str) -> list[dict[str, Any]]:
        shown = reply_name(name, query)
        if 'g="aspy21_definitions"' in query:
            return [{"name": shown, "DEFINITION": self.definitions[name]}]
        if 'g="aspy21_search"' in query or 'g="aspy21_descriptions"' in query:
            return [{"name": shown, "d": f"about {name}"}]
        description = {"name->ip_description": f"about {name}"} if "ip_description" in query else {}
        if 'g="aspy21_snapshot"' in query:
            value = self.values[name][0]
            return [
                {
                    "name": shown,
                    **description,
                    "name->ip_input_value": value,
                    "name->ip_input_quality": f"status {value}",
                }
            ]
        aggregate = re.search(r"SELECT ts, name(?: width \d+)?, (\w+)", query)
        column = aggregate[1] if aggregate and "aggregates " in query else "value"
        return [
            {"ts": f"2025-01-01T00:{i:02d}:00Z", "name": shown, **description, column: value}
            for i, value in enumerate(self.values[name])
        ]


@pytest.fixture
def server() -> Iterator[Server]:
    fake = Server()
    with respx.mock:
        respx.route(host="aspen.local").mock(side_effect=fake)
        yield fake


def new_client(**kwargs: Any) -> AspenClient:
    return AspenClient(BASE_URL, datasource="IP21", **kwargs)


def read(tags: list[str], read_type: ReaderType, output: OutputFormat, **kwargs: Any) -> Any:
    if read_type is not ReaderType.SNAPSHOT:
        kwargs = {**RANGE, **kwargs}
    with new_client() as client:
        return client.read(tags, read_type=read_type, output=output, **kwargs)


def values(result: Any) -> dict[str, list[Any]]:
    """The values that are not missing by tag, from either output format."""
    if isinstance(result, pd.DataFrame):
        return {str(tag): result[tag].dropna().tolist() for tag in result.columns}
    found: dict[str, list[Any]] = {}
    for record in result:
        found.setdefault(record["tag"], []).append(record["value"])
    return found


@each_output
@each_read
class TestReads:
    def test_a_long_name_is_read(self, server, read_type, output):
        server.add(LONG, 1.5)

        assert values(read([LONG], read_type, output)) == {LONG: [1.5]}

    @pytest.mark.parametrize("tags", [[CUT, LONG], [LONG, CUT]])
    def test_a_short_name_does_not_get_the_values_of_a_long_one(
        self, server, read_type, output, tags
    ):
        server.add(CUT, 1.5)
        server.add(LONG, 2.5)

        assert values(read(tags, read_type, output)) == {CUT: [1.5], LONG: [2.5]}

    def test_a_short_name_without_data_stays_empty(self, server, read_type, output):
        server.add(LONG, 2.5)

        assert values(read([CUT, LONG], read_type, output)) == {LONG: [2.5]}

    def test_two_long_names_with_the_same_start(self, server, read_type, output):
        server.add(LONG, 1.5)
        server.add(OTHER, 2.5)

        assert values(read([OTHER, LONG], read_type, output)) == {LONG: [1.5], OTHER: [2.5]}

    def test_letter_case_is_ignored(self, server, read_type, output):
        server.add(LONG, 1.5)
        tag = LONG.lower()

        assert values(read([tag], read_type, output)) == {tag: [1.5]}

    def test_descriptions(self, server, read_type, output):
        server.add(CUT, 1.5)
        server.add(LONG, 2.5)

        result = read([CUT, LONG], read_type, output, include=IncludeFields.DESCRIPTION)

        if output is OutputFormat.DATAFRAME:
            found = result.attrs["tag_descriptions"]
        else:
            found = {record["tag"]: record["description"] for record in result}
        assert found == {CUT: f"about {CUT}", LONG: f"about {LONG}"}


def test_snapshot_status_belongs_to_its_tag(server):
    server.add(CUT, 1.5)
    server.add(LONG, 2.5)

    result = read([CUT, LONG], ReaderType.SNAPSHOT, OutputFormat.JSON, include=IncludeFields.STATUS)

    assert {r["tag"]: r["status"] for r in result} == {CUT: "status 1.5", LONG: "status 2.5"}


@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.AVG])
class TestRowLimits:
    """The names in the reply tell which tags the shared row limit cut short."""

    TAGS = (CUT, LONG, OTHER, "SHORT")

    def test_each_tag_gets_its_limit(self, server, read_type):
        for n, tag in enumerate(self.TAGS):
            server.add(tag, *[n + i / 100 for i in range(30)])

        result = read(list(self.TAGS), read_type, OutputFormat.DATAFRAME, limit=10)

        assert values(result) == {
            tag: [n + i / 100 for i in range(10)] for n, tag in enumerate(self.TAGS)
        }

    def test_tags_are_read_again_in_rounds(self, server, read_type, caplog):
        lengths = dict(zip(self.TAGS, (12, 12, 12, 3), strict=True))
        for tag, length in lengths.items():
            server.add(tag, *[float(i) for i in range(length)])

        with caplog.at_level(logging.DEBUG, logger="aspy21"):
            result = read(list(self.TAGS), read_type, OutputFormat.DATAFRAME, limit=5)

        assert {tag: len(v) for tag, v in values(result).items()} == {
            tag: min(length, 5) for tag, length in lengths.items()
        }
        assert "not grouped" not in caplog.text
        assert "3 tags returned 5 rows, the row limit; values of " in caplog.text
        (warning,) = [m for m in caplog.messages if "the row limit" in m]
        assert f"{LONG} after " in warning
        assert "SHORT" not in warning


@each_output
@pytest.mark.parametrize("read_type", [ReaderType.SNAPSHOT, ReaderType.RAW, ReaderType.INT])
def test_the_definition_of_a_long_name_decides_its_type(server, read_type, output):
    server.add(CUT, "2")
    server.add(LONG, "2", definition="IP_DiscreteDef")

    found = values(read([CUT, LONG], read_type, output))

    assert found == {CUT: [2], LONG: ["2"]}
    assert not isinstance(found[CUT][0], str)


def test_a_known_definition_is_not_asked_for_again(server):
    server.add(LONG, 1.5)
    for _ in range(2):
        read([LONG], ReaderType.RAW, OutputFormat.JSON)

    assert len(server.sent("definitions")) == 1


@each_output
def test_a_repeated_read_is_cached(server, output):
    server.add(CUT, 1.5)
    server.add(LONG, 2.5)
    with new_client(cache=True) as client:
        first = client.read([CUT, LONG], **RANGE, read_type=ReaderType.RAW, output=output)
        sent = len(server.queries)
        again = client.read([CUT, LONG], **RANGE, read_type=ReaderType.RAW, output=output)
        alone = client.read([CUT], **RANGE, read_type=ReaderType.RAW, output=output)

        assert values(first) == values(again) == {CUT: [1.5], LONG: [2.5]}
        assert values(alone) == {CUT: [1.5]}
        assert len(server.queries) == sent + 1  # only the read of the other tag list
        assert client.invalidate_cache(tags=[LONG]) == 1


class TestSearch:
    def test_by_description_returns_whole_names(self, server):
        server.add(CUT, 1.5)
        server.add(LONG, 2.5)
        with new_client() as client:
            assert client.search(description="about") == [CUT, LONG]
            assert client.search("*OUTPUT", description="about") == [LONG]

    def test_by_name_finds_the_descriptions(self, server):
        server.add(CUT, 1.5)
        server.add(LONG, 2.5)
        with new_client() as client:
            found = client.search("REACTOR*", include=IncludeFields.DESCRIPTION)

        assert found == [
            {"name": CUT, "description": f"about {CUT}"},
            {"name": LONG, "description": f"about {LONG}"},
        ]

    @each_output
    @each_history
    @pytest.mark.parametrize("description", [None, "about"])
    def test_hybrid(self, server, read_type, output, description):
        server.add(CUT, 1.5)
        server.add(LONG, 2.5)
        with new_client() as client:
            result = client.search(
                "REACTOR*", description=description, read_type=read_type, output=output, **RANGE
            )

        assert values(result) == {CUT: [1.5], LONG: [2.5]}


class TestNamesTooLong:
    """No name in a reply is longer than 256 characters, the largest width known to work."""

    LONGEST = "N" * 256
    TOO_LONG = "N" * 257

    @each_read
    def test_read_raises_before_any_request(self, server, read_type):
        with pytest.raises(ValueError, match="256 characters"):
            read([CUT, self.TOO_LONG], read_type, OutputFormat.JSON)

        assert not server.queries

    def test_the_longest_name_is_read(self, server):
        server.add(self.LONGEST, 1.5)

        result = read([self.LONGEST], ReaderType.RAW, OutputFormat.JSON)

        assert values(result) == {self.LONGEST: [1.5]}

    def test_search_leaves_the_description_empty_with_a_warning(self, server, caplog):
        server.add(self.LONGEST, 1.5)
        server.add(self.TOO_LONG, 2.5)
        with new_client() as client:
            found = client.search("N*", include=IncludeFields.DESCRIPTION)

        assert found == [
            {"name": self.LONGEST, "description": f"about {self.LONGEST}"},
            {"name": self.TOO_LONG, "description": ""},
        ]
        assert "longer than 256 characters" in caplog.text

    def test_search_by_description_warns_that_a_name_may_be_cut(self, server, caplog):
        server.add(LONG, 1.5)
        with new_client() as client:
            client.search(description="about")
            assert "are cut" not in caplog.text

            server.add(self.TOO_LONG, 2.5)
            assert client.search(description="about") == [LONG, self.LONGEST]

        assert "1 tag name(s) found have 256 characters" in caplog.text


HISTORY = {"start": RANGE["start"], "end": RANGE["end"], "datasource": "IP21"}


def queries(tags: list[str]) -> dict[str, str]:
    """Every query that names its tags, without the XML around it."""
    built = {
        "raw": SqlHistoryQueryBuilder().build(tags, read_type=ReaderType.RAW, **HISTORY),
        "avg": SqlAggregatesQueryBuilder().build(tags, read_type=ReaderType.AVG, **HISTORY),
        "snapshot": SqlSnapshotQueryBuilder().build(tags, "IP21"),
        "descriptions": SqlDescriptionQueryBuilder().build(tags, "IP21"),
        "definitions": SqlDefinitionQueryBuilder().build(tags, "IP21"),
    }
    return {kind: xml.split("<![CDATA[")[1].split("]]>")[0] for kind, xml in built.items()}


def test_queries_of_short_names_have_no_width():
    """Up to 24 characters the queries are the ones sent before widths were used."""
    tags = ["A", CUT]
    names = f"'A', '{CUT}'"
    span = "'01-Jan-25 00:00:00' {} '01-Jan-25 01:00:00'"

    assert queries(tags) == {
        "raw": f"Select ts, name, value from history(80) where name in ({names}) "
        f"and ts between {span.format('and')} and request=4",
        "avg": " UNION ALL ".join(
            f"SELECT ts, name, avg FROM aggregates WHERE name = '{tag}' "
            f"AND ts BETWEEN {span.format('AND')} AND period = 36000"
            for tag in tags
        ),
        "snapshot": "Select name, name->ip_input_value, name->ip_input_quality "
        f"from all_records where name in ({names})",
        "descriptions": "Select name, name->ip_description d from all_records "
        f"where name in ({names})",
        "definitions": f"Select name, definition from all_records where name in ({names})",
    }


def test_one_long_name_sets_the_width_for_the_whole_query():
    short, long = queries([CUT, "A"]), queries([CUT, LONG])
    for kind, query in long.items():
        assert query.replace("name width 256", "name").replace(LONG, "A") == short[kind]
        assert query.count("name width 256") == (2 if kind == "avg" else 1)


def test_search_by_description_always_sets_the_width():
    xml = SqlSearchQueryBuilder().build("IP21", "pump")

    assert "Select name width 256, name->ip_description d, name->ip_input_value from" in xml
