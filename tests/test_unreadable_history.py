"""Tests for the error of a read when IP.21 cannot read the history of a tag.

One such tag fails the whole request, and the server does not say which one it is.
"""

from __future__ import annotations

import re

import httpx
import pytest

from aspy21 import AspenClient, AspenSqlError, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SQL_URL = f"{BASE_URL}/SQL"
SERVER_MESSAGE = "Error reading historical repeat area: Cannot read disk history"
HISTORY_TYPES = [ReaderType.RAW, ReaderType.INT]
AGGREGATE_TYPES = [ReaderType.MIN, ReaderType.MAX, ReaderType.AVG, ReaderType.RNG]
VALUE_FIELDS = ("value", "min", "max", "avg", "rng")

pytestmark = pytest.mark.usefixtures("definitions_known")


def error_response(message: str) -> httpx.Response:
    return httpx.Response(200, json=[{"AtPD_ErrorCode": -1, "AtPD_ErrorString": message}])


def server(rows_per_tag: dict[str, int], bad: str, *, reverse: bool = False):
    """Answer like IP.21, with an error if the rows of the bad tag are reached.

    reverse returns the tags in reverse query order (unlike IP.21).
    """

    def respond(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        limit = int(re.search(r' m="(\d+)"', body).group(1))  # type: ignore[union-attr]
        asked = [tag for tag in re.findall(r"'([^']+)'", body) if tag in {*rows_per_tag, bad}]
        rows: list[dict] = []
        for tag in reversed(asked) if reverse else asked:
            if tag == bad:
                return error_response(SERVER_MESSAGE)
            for i in range(rows_per_tag[tag]):
                if len(rows) >= limit:
                    return httpx.Response(200, json=rows)
                ts = f"2025-01-01T00:{i:02d}:00Z"
                rows.append({"ts": ts, "name": tag, **dict.fromkeys(VALUE_FIELDS, i)})
        return httpx.Response(200, json=rows)

    return respond


def read_error(
    tags: list[str], read_type: ReaderType = ReaderType.RAW, limit: int = 100_000
) -> str:
    """Read the tags, which must fail, and return the message."""
    with (
        AspenClient(BASE_URL, datasource="IP21") as client,
        pytest.raises(AspenSqlError) as e,
    ):
        client.read(
            tags,
            start="2025-01-01 00:00:00",
            end="2025-01-01 01:00:00",
            interval=None if read_type is ReaderType.RAW else 60,
            read_type=read_type,
            limit=limit,
        )
    assert type(e.value) is AspenSqlError
    return str(e.value)


@pytest.mark.parametrize("read_type", HISTORY_TYPES + AGGREGATE_TYPES)
def test_several_tags_get_a_hint(mock_api, read_type):
    route = mock_api.post(SQL_URL).mock(return_value=error_response(SERVER_MESSAGE))

    assert read_error(["A", "B", "C"], read_type) == (
        f"SQL API error: {SERVER_MESSAGE} - one or more of the tags may have unreadable "
        "history; read them in smaller groups to find out which"
    )
    assert route.call_count == 1  # no search for the tag


@pytest.mark.parametrize("read_type", HISTORY_TYPES + AGGREGATE_TYPES)
def test_one_tag_keeps_the_message(mock_api, read_type):
    mock_api.post(SQL_URL).mock(return_value=error_response(SERVER_MESSAGE))

    assert read_error(["A"], read_type) == f"SQL API error: {SERVER_MESSAGE}"


def test_same_tag_twice_is_one_tag(mock_api):
    mock_api.post(SQL_URL).mock(return_value=error_response(SERVER_MESSAGE))

    assert read_error(["A", "A"]) == f"SQL API error: {SERVER_MESSAGE}"


@pytest.mark.parametrize(
    "message", ["CANNOT READ DISK HISTORY", "[17] cannot read disk history (file 3)."]
)
def test_case_and_surrounding_words_do_not_matter(mock_api, message):
    mock_api.post(SQL_URL).mock(return_value=error_response(message))

    assert read_error(["A", "B"]).startswith(f"SQL API error: {message} - one or more of the tags")


@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.AVG])
def test_other_errors_are_unchanged(mock_api, read_type):
    mock_api.post(SQL_URL).mock(return_value=error_response("Error reading history: timeout"))

    assert read_error(["A", "B"], read_type) == "SQL API error: Error reading history: timeout"


@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.AVG])
class TestReadAgainAfterRowLimit:
    """The tags that the shared row limit cut short are read again, without the others."""

    def test_one_tag_is_named(self, mock_api, read_type):
        route = mock_api.post(SQL_URL).mock(side_effect=server({"A": 30}, "BAD"))

        assert read_error(["A", "BAD"], read_type, limit=10) == (
            f"SQL API error: {SERVER_MESSAGE} - the history of BAD may be unreadable; "
            "read the other tags without it"
        )
        assert route.call_count == 2

    def test_one_tag_is_named_when_rows_are_not_in_query_order(self, mock_api, read_type):
        # The history of A fails only when it is read alone
        respond = server({"A": 0, "B": 15, "C": 15}, "", reverse=True)

        def fail_alone(request: httpx.Request) -> httpx.Response:
            body = request.content.decode()
            return respond(request) if "'B'" in body else error_response(SERVER_MESSAGE)

        mock_api.post(SQL_URL).mock(side_effect=fail_alone)

        assert "the history of A may be unreadable" in read_error(
            ["A", "B", "C"], read_type, limit=10
        )

    def test_several_tags_are_named(self, mock_api, read_type):
        # The first query returns A and B whole and cuts C; C, D and BAD are read together
        rows = {"A": 20, "B": 25, "C": 25, "D": 1}
        route = mock_api.post(SQL_URL).mock(side_effect=server(rows, "BAD"))

        assert "one or more of these 3 tags (C, D, BAD) may have" in read_error(
            ["A", "B", "C", "D", "BAD"], read_type, limit=10
        )
        assert route.call_count == 2

    def test_repeated_tags_do_not_mislead(self, mock_api, read_type):
        mock_api.post(SQL_URL).mock(side_effect=server({"A": 15, "B": 20, "C": 15}, "BAD"))

        assert "one or more of these 2 tags (C, BAD) may have" in read_error(
            ["A", "B", "C", "BAD", "a", "C"], read_type, limit=10
        )

    def test_long_list_is_cut(self, mock_api, read_type):
        # The dense tags fill the row limit of the first query: 16 tags, 160 rows
        dense = ["A", "B", "C", "D"]
        many = [f"T{i}" for i in range(11)]
        mock_api.post(SQL_URL).mock(
            side_effect=server({**dict.fromkeys(dense, 40), **dict.fromkeys(many, 1)}, "BAD")
        )

        message = read_error([*dense, *many, "BAD"], read_type, limit=10)

        assert "of these 12 tags (T0, T1, T2, T3, T4, T5, T6, T7, T8, T9 and 2 more) may" in message
