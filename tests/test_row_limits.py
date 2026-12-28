"""Tests for the per-tag row limit of multi-tag history reads.

The mock server behaves like IP.21 does on a live server: the m="..." row limit applies to
the whole result, and rows come back grouped by tag in the order of the query's tag list.
"""

from __future__ import annotations

import itertools
import logging
import random
import re

import httpx
import pandas as pd
import pytest

from aspy21 import AspenClient, IncludeFields, OutputFormat, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"


def history_server(rows_per_tag: dict[str, int], *, reverse: bool = False, upper: bool = False):
    """Return a side effect answering history queries like IP.21.

    reverse returns the tags in reverse query order (unlike IP.21); upper returns the
    names in upper case, as IP.21 returns the stored names. m="0" means no limit.
    """

    def respond(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        limit = int(re.search(r' m="(\d+)"', body).group(1))  # type: ignore[union-attr]
        sql = body[body.index("<![CDATA[") :]
        tags = re.findall(r"'([^']+)'", sql.split(" and ts between")[0])
        if reverse:
            tags = tags[::-1]
        rows: list[dict] = []
        for tag in tags:
            for i in range(rows_per_tag.get(tag, 0)):
                if limit and len(rows) >= limit:
                    return httpx.Response(200, json=rows)
                rows.append(
                    {
                        # One value per minute, from 2025-01-01 00:00
                        "ts": f"2025-01-{1 + i // 1440:02d}T{i // 60 % 24:02d}:{i % 60:02d}:00Z",
                        "name": tag.upper() if upper else tag,
                        "value": i,
                    }
                )
        return httpx.Response(200, json=rows)

    return respond


def read(
    mock_api, rows_per_tag: dict[str, int], tags: list[str], limit: int
) -> tuple[pd.DataFrame, int]:
    """Read RAW data; return the DataFrame and the number of requests sent."""
    route = mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=history_server(rows_per_tag))
    with AspenClient(BASE_URL, datasource="IP21") as client:
        df = client.read(
            tags,
            start="2025-01-01 00:00:00",
            end="2025-01-01 12:00:00",
            read_type=ReaderType.RAW,
            limit=limit,
            output=OutputFormat.DATAFRAME,
        )
    return df, route.call_count


def counts(df: pd.DataFrame, tags: list[str]) -> dict[str, int]:
    return {tag: len(df[tag].dropna()) if tag in df.columns else 0 for tag in tags}


@pytest.mark.usefixtures("definitions_known")
@pytest.mark.parametrize(
    "tags",
    [["FAST", "MEDIUM", "SLOW"], ["SLOW", "MEDIUM", "FAST"]],
    ids=["dense-first", "dense-last"],
)
def test_every_tag_gets_its_limit(mock_api, tags):
    """The real-world case: previously the first tag got 10 rows and the others none."""
    rows = {"FAST": 120, "MEDIUM": 60, "SLOW": 38}

    df, calls = read(mock_api, rows, tags, limit=10)

    assert counts(df, tags) == dict.fromkeys(tags, 10)
    assert list(df.columns) == tags
    # The batch held only the first (dense) tag: the other two are read one per query
    assert calls == 3


def test_tag_with_fewer_rows_than_limit_is_complete(mock_api):
    df, _ = read(mock_api, {"A": 40, "B": 3}, ["A", "B"], limit=10)

    assert counts(df, ["A", "B"]) == {"A": 10, "B": 3}


@pytest.mark.usefixtures("definitions_known")
def test_one_request_when_limit_not_reached(mock_api):
    df, calls = read(mock_api, {"A": 5, "B": 7}, ["A", "B"], limit=10)

    assert counts(df, ["A", "B"]) == {"A": 5, "B": 7}
    assert calls == 1


@pytest.mark.usefixtures("definitions_known")
def test_one_request_for_one_tag(mock_api):
    df, calls = read(mock_api, {"A": 40}, ["A"], limit=10)

    assert counts(df, ["A"]) == {"A": 10}
    assert calls == 1


def test_warning_when_tag_reaches_limit(mock_api, caplog):
    with caplog.at_level(logging.WARNING):
        read(mock_api, {"A": 40, "B": 3}, ["A", "B"], limit=10)

    # The 10th row's server-local time, without the "+00:00" of the server's "Z" label
    assert (
        "A: returned 10 rows, the row limit; values after 2025-01-01 00:09:00 may be missing"
        in caplog.text
    )
    assert "B: returned" not in caplog.text


@pytest.mark.usefixtures("definitions_known")
def test_one_warning_for_many_tags_at_the_limit(mock_api, caplog):
    """It names a few tags and says how many more there are."""
    tags = [f"T{i}" for i in range(50)]
    with caplog.at_level(logging.WARNING):
        read(mock_api, dict.fromkeys(tags, 40), tags, limit=10)

    last = "after 2025-01-01 00:09:00"
    (warning,) = caplog.messages
    assert warning == (
        f"50 tags returned 10 rows, the row limit; values of T0 {last}, T1 {last}, T2 {last} "
        "and 47 more may be missing (raise limit to read them)"
    )


def test_no_missing_data_warning_for_tags_read_again(mock_api, caplog):
    """Tags cut short by the batch are not reported as having no data."""
    with caplog.at_level(logging.WARNING):
        read(mock_api, {"A": 40, "B": 30}, ["A", "B"], limit=10)

    assert "No data in SQL response" not in caplog.text


def test_tag_without_data_still_reported(mock_api, caplog):
    with caplog.at_level(logging.WARNING):
        df, _ = read(mock_api, {"A": 40}, ["A", "NONE"], limit=10)

    assert counts(df, ["A", "NONE"]) == {"A": 10, "NONE": 0}
    assert "No data in SQL response" in caplog.text


def limits_sent(route) -> list[int]:
    return [
        int(re.search(r' m="(\d+)"', call.request.content.decode()).group(1))  # type: ignore[union-attr]
        for call in route.calls
    ]


def read_with_route(mock_api, side_effect, tags: list[str], limit: int):
    route = mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=side_effect)
    with AspenClient(BASE_URL, datasource="IP21") as client:
        df = client.read(
            tags,
            start="2025-01-01 00:00:00",
            end="2025-01-01 12:00:00",
            read_type=ReaderType.RAW,
            limit=limit,
            output=OutputFormat.DATAFRAME,
        )
    return df, route


class TestReReadRounds:
    @pytest.mark.usefixtures("definitions_known")
    def test_200_sparse_tags_take_two_requests(self, mock_api):
        """Previously one request per tag after the batch: 134 requests."""
        tags = [f"T{i:03d}" for i in range(200)]

        df, route = read_with_route(mock_api, history_server(dict.fromkeys(tags, 30)), tags, 10)

        assert counts(df, tags) == dict.fromkeys(tags, 10)
        assert route.call_count == 2
        # Round 1: 66 tags whole (30 records), T066 cut at 20. Round 2: 30 records per
        # tag, 20% headroom, for the 133 tags left
        assert limits_sent(route) == [2000, 4788]

    @pytest.mark.usefixtures("definitions_known")
    def test_a_small_limit_needs_few_requests(self, mock_api):
        """Tags above the limit cost little when they are short: not one request for each."""
        tags = [f"T{i:03d}" for i in range(500)]

        df, route = read_with_route(mock_api, history_server(dict.fromkeys(tags, 27)), tags, 5)

        assert counts(df, tags) == dict.fromkeys(tags, 5)
        # Round 1: 92 tags whole, T092 cut at 16. Round 2 has room for all 407 tags left
        assert limits_sent(route) == [2500, 13186]

    @pytest.mark.usefixtures("definitions_known")
    def test_dense_tags_read_one_per_query(self, mock_api):
        """Tags far above the limit: a few small queries in between find out if all are dense."""
        tags = [f"T{i:03d}" for i in range(200)]

        df, route = read_with_route(
            mock_api, history_server(dict.fromkeys(tags, 1_000_000)), tags, 10
        )

        assert counts(df, tags) == dict.fromkeys(tags, 10)
        # Each query for several tags returns one of them: 1, 2, 4 ... tags alone after it
        alone = [[10] * n for n in (1, 2, 4, 8, 16, 32, 64)]
        assert limits_sent(route) == [
            2000,
            *itertools.chain(*(a + [260] for a in alone)),
            *[10] * 65,
        ]

    @pytest.mark.usefixtures("definitions_known")
    def test_large_limit_moves_no_whole_tags(self, mock_api):
        """With 3 times the limit in each tag, whole tags cost more than a query for each."""
        tags = [f"T{i:03d}" for i in range(30)]
        returned: list[int] = []
        server = history_server(dict.fromkeys(tags, 3000))

        def counting_server(request: httpx.Request) -> httpx.Response:
            response = server(request)
            returned.append(len(response.json()))
            return response

        df, _ = read_with_route(mock_api, counting_server, tags, 1000)

        assert counts(df, tags) == dict.fromkeys(tags, 1000)
        # The first query returns 30,000 rows for 10 tags. 20 tags are left
        assert sum(returned) <= 30_000 + 20 * 1000 + 5 * 250

    @pytest.mark.usefixtures("definitions_known")
    def test_tags_10_times_above_a_small_limit_are_read_together(self, mock_api):
        tags = [f"T{i:03d}" for i in range(200)]

        df, route = read_with_route(mock_api, history_server(dict.fromkeys(tags, 100)), tags, 10)

        assert counts(df, tags) == dict.fromkeys(tags, 10)
        # Round 1: 20 tags whole. They returned 1,800 rows in vain, but saved 19 queries. The
        # next one may return as many rows in vain as 19 queries cost: 10 + 200 + 19 * 250
        assert limits_sent(route) == [2000, 4960, 12_760, 240]

    @pytest.mark.usefixtures("definitions_known")
    def test_mixed_sparse_then_dense_tags(self, mock_api):
        tags = [f"T{i:03d}" for i in range(200)]
        rows = {tag: 5 if i < 100 else 1_000_000 for i, tag in enumerate(tags)}

        df, route = read_with_route(mock_api, history_server(rows), tags, 10)

        assert counts(df, tags) == {tag: 5 if i < 100 else 10 for i, tag in enumerate(tags)}
        # Round 1: the 100 sparse tags whole, then T100 cut with 1,500 records, less than 100
        # queries cost. Round 2 returns one tag: then 1, 2, 4 ... tags alone
        assert limits_sent(route)[:5] == [2000, 990, 10, 260, 10]
        assert limits_sent(route).count(10) >= 90

    @pytest.mark.usefixtures("definitions_known")
    def test_alternating_sparse_and_dense_tags(self, mock_api):
        """Sparse tags returned whole must not hide the dense ones cut after them."""
        tags = [f"T{i:03d}" for i in range(200)]
        rows = {tag: 5 if i % 2 == 0 else 1_000_000 for i, tag in enumerate(tags)}
        returned: list[int] = []
        server = history_server(rows)

        def counting_server(request: httpx.Request) -> httpx.Response:
            response = server(request)
            returned.append(len(response.json()))
            return response

        df, route = read_with_route(mock_api, counting_server, tags, 10)

        assert counts(df, tags) == {tag: 5 if i % 2 == 0 else 10 for i, tag in enumerate(tags)}
        # Round 1: T000 whole (5), T001 cut with 1,995 records, more than the query saved. A
        # small query answers two tags, a sparse and a dense one
        assert limits_sent(route)[:3] == [2000, 10, 260]
        assert route.call_count < 199
        assert sum(returned) <= 2000 + 260 * route.call_count  # not rounds of ~2,000 rows

    @pytest.mark.usefixtures("definitions_known")
    def test_sparse_tags_before_the_cut_are_not_read_again(self, mock_api):
        rows = {"A": 3, "B": 50, "C": 3}

        df, route = read_with_route(mock_api, history_server(rows), ["A", "B", "C"], 10)

        assert counts(df, ["A", "B", "C"]) == {"A": 3, "B": 10, "C": 3}
        # A (3 rows) came before the cut: complete. B reached 10 rows: complete. Only C
        # is read again
        assert route.call_count == 2
        assert "'C'" in route.calls[1].request.content.decode()
        assert "'A'" not in route.calls[1].request.content.decode()

    @pytest.mark.usefixtures("definitions_known")
    def test_tag_names_compared_without_case(self, mock_api):
        """The server returns stored (upper case) names for lower case requests."""
        server = history_server({"a": 3, "b": 50, "c": 3}, upper=True)

        df, route = read_with_route(mock_api, server, ["a", "b", "c"], 10)

        assert counts(df, ["a", "b", "c"]) == {"a": 3, "b": 10, "c": 3}
        assert route.call_count == 2

    @pytest.mark.usefixtures("definitions_known")
    def test_no_data_tag_before_the_cut_still_reported(self, mock_api, caplog):
        with caplog.at_level(logging.WARNING):
            df, route = read_with_route(
                mock_api, history_server({"A": 40, "C": 40}), ["NONE", "A", "C"], 10
            )

        assert counts(df, ["NONE", "A", "C"]) == {"NONE": 0, "A": 10, "C": 10}
        assert "No data in SQL response for tag NONE" in caplog.text
        # One more to be sure that NONE has no data
        assert route.call_count == 3

    @pytest.mark.usefixtures("definitions_known")
    def test_result_out_of_query_order_falls_back_to_one_tag_at_a_time(self, mock_api, caplog):
        reversed_server = history_server({"A": 40, "B": 30, "C": 5}, reverse=True)

        with caplog.at_level(logging.DEBUG, logger="aspy21"):
            df, route = read_with_route(mock_api, reversed_server, ["A", "B", "C"], 10)

        assert counts(df, ["A", "B", "C"]) == {"A": 10, "B": 10, "C": 5}
        assert "not grouped by tag in query order" in caplog.text
        # Same requests as reading each short tag alone: the batch (C, then B), then A and C
        assert route.call_count == 3

    @pytest.mark.usefixtures("definitions_known")
    def test_worst_case_one_tag_per_round_terminates(self, mock_api):
        """Each tag is denser than the estimate from the tags before it."""
        tags = ["T0", "T1", "T2", "T3", "T4"]
        rows = dict(zip(tags, [10, 30, 100, 300, 1000], strict=True))

        df, route = read_with_route(mock_api, history_server(rows), tags, 1)

        assert counts(df, tags) == dict.fromkeys(tags, 1)
        # The batch returned only T0, cut: T1 is read alone. The next query returns T2 whole
        # and cuts T3, which has its row
        assert limits_sent(route) == [5, 1, 251, 1]

    @pytest.mark.usefixtures("definitions_known")
    @pytest.mark.parametrize(
        ("rows", "second"),
        [
            pytest.param([30] * 40, 936, id="room-for-the-tags-left"),
            pytest.param([2] * 20 + [1000] + [1] * 19, 190, id="the-limit-for-each-tag"),
            pytest.param([100] * 40, 800, id="what-the-last-query-was-worth"),
        ],
    )
    def test_row_limit_of_the_next_query(self, mock_api, rows, second):
        tags = [f"T{i:02d}" for i in range(40)]
        per_tag = dict(zip(tags, rows, strict=True))

        df, route = read_with_route(mock_api, history_server(per_tag), tags, 10)

        assert counts(df, tags) == {tag: min(n, 10) for tag, n in per_tag.items()}
        assert limits_sent(route)[:2] == [400, second]

    @pytest.mark.usefixtures("definitions_known")
    def test_dense_tags_before_tags_just_below_the_limit(self, mock_api):
        """The tags read alone show that the dense ones are over."""
        rows = {f"T{i}": 3990 if i < 10 else 700 for i in range(60)}

        df, route = read_with_route(mock_api, history_server(rows), list(rows), 1000)

        assert counts(df, list(rows)) == {tag: min(n, 1000) for tag, n in rows.items()}
        assert route.call_count <= 12

    @pytest.mark.usefixtures("definitions_known")
    @pytest.mark.parametrize("limit", [10, 100])
    def test_tag_without_rows_in_a_cut_result_is_not_taken_as_empty(self, mock_api, limit):
        """A server that returns B, D, A, C for A, B, C, D: the cut result looks ordered."""
        rows = {"A": 5, "B": 2 * limit, "C": 7, "D": 3 * limit}
        server = history_server(rows)

        def respond(request: httpx.Request) -> httpx.Response:
            body = request.content.decode()
            if all(f"'{tag}'" in body for tag in rows):
                body = body.replace("'A', 'B', 'C', 'D'", "'B', 'D', 'A', 'C'")
            return server(httpx.Request("POST", request.url, content=body))

        df, _ = read_with_route(mock_api, respond, list(rows), limit)

        assert counts(df, list(rows)) == {tag: min(n, limit) for tag, n in rows.items()}

    @pytest.mark.usefixtures("definitions_known")
    @pytest.mark.parametrize("limit", [10, 1000])
    def test_tags_without_data_are_asked_for_again_only_once(self, mock_api, limit):
        rows = {f"D{i}": 100_000 for i in range(12)}
        empty = [f"NONE{i}" for i in range(30)]

        df, route = read_with_route(mock_api, history_server(rows), [*empty, *rows], limit)

        assert counts(df, list(rows)) == dict.fromkeys(rows, limit)
        bodies = [call.request.content.decode() for call in route.calls]
        assert [sum(f"'{tag}'" in body for body in bodies) for tag in empty] == [2] * 30
        assert len(bodies) <= 14

    @pytest.mark.usefixtures("definitions_known")
    def test_random_sizes_and_limits(self, mock_api):
        """Every tag gets its first rows, whatever the requests were."""
        rng = random.Random(0)
        for _ in range(60):
            limit = rng.choice([1, 2, 5, 20, 100])
            sizes = [0, limit - 1, limit, limit + 1, 3 * limit, 20 * limit]
            rows = {f"T{i}": rng.choice(sizes) for i in range(rng.choice([2, 3, 12, 40]))}
            rows["T0"] += 1  # an empty result has no columns

            df, _ = read_with_route(mock_api, history_server(rows), list(rows), limit)

            for tag, size in rows.items():
                values = df[tag].dropna().tolist() if tag in df.columns else []
                assert values == list(range(min(size, limit)))


def test_history_reader_without_limit_sends_one_query(mock_api):
    """max_rows=0 (no limit) keeps the single query; read() itself requires limit >= 1."""
    from aspy21.readers import SqlHistoryReader

    route = mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=history_server({"A": 40, "B": 30}))
    with httpx.Client() as http:
        frames, _ = SqlHistoryReader(BASE_URL, "IP21", http).read(
            ["A", "B"],
            start="2025-01-01 00:00:00",
            end="2025-01-01 12:00:00",
            interval=None,
            read_type=ReaderType.RAW,
            include_status=False,
            max_rows=0,
            with_description=False,
        )

    assert [len(frame) for frame in frames] == [40, 30]
    assert route.call_count == 1


ALICE = httpx.BasicAuth("alice", "a")
BOB = httpx.BasicAuth("bob", "b")


@pytest.mark.usefixtures("definitions_known")
@pytest.mark.parametrize(
    ("rows", "limits"),
    [
        pytest.param({"A": 30, "B": 30, "C": 30, "D": 30}, [40, 72], id="rounds"),
        pytest.param({"A": 100, "B": 100, "C": 100}, [30, 10, 10], id="one-per-query"),
    ],
)
@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.AVG])
def test_re_reads_keep_the_starting_auth(mock_api, rows, limits, read_type):
    """Every query of one read, re-reads included, goes out with the auth it started with."""
    tags = list(rows)
    history = history_server(rows)

    def respond(request: httpx.Request) -> httpx.Response:
        http.auth = BOB  # another thread changes the client's auth during the read
        if read_type == ReaderType.RAW:
            return history(request)
        # Aggregates: answer with the history rows renamed to the avg column
        body = request.content.decode()
        sql = body[body.index("<![CDATA[") :]
        tags_asked = re.findall(r"name = '([^']+)'", sql)
        limit = int(re.search(r' m="(\d+)"', body).group(1))  # type: ignore[union-attr]
        records = [
            {"ts": f"2025-01-01T{i // 60:02d}:{i % 60:02d}:00Z", "name": tag, "avg": float(i)}
            for tag in tags_asked
            for i in range(rows[tag])
        ]
        return httpx.Response(200, json=records[:limit])

    route = mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=respond)
    with (
        httpx.Client(auth=ALICE) as http,
        AspenClient(BASE_URL, datasource="IP21", http_client=http) as client,
    ):
        df = client.read(
            tags,
            start="2025-01-01 00:00:00",
            end="2025-01-01 12:00:00",
            interval=60 if read_type == ReaderType.AVG else None,
            read_type=read_type,
            limit=10,
            output=OutputFormat.DATAFRAME,
        )

    assert counts(df, tags) == dict.fromkeys(tags, 10)
    assert limits_sent(route) == limits
    alice = httpx.Request("GET", BASE_URL)
    ALICE.auth_flow(alice).__next__()
    for call in route.calls:
        assert call.request.headers["Authorization"] == alice.headers["Authorization"]


@pytest.mark.usefixtures("definitions_known")
def test_rows_after_the_limit_do_not_change_the_result(mock_api):
    """A null status after the limit would turn the others into floats."""
    rows = [
        {"ts": f"2025-01-01T00:0{i}:00Z", "name": tag, "value": 1.5, "status": status}
        for tag in ("A", "B")
        for i, status in enumerate([8, 0, None])
    ]
    mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=rows))
    with AspenClient(BASE_URL, datasource="IP21") as client:
        data = client.read(
            ["A", "B"], start="2025-01-01", end="2025-01-02", limit=2, include=IncludeFields.STATUS
        )

    assert [repr(record["status"]) for record in data] == ["8", "8", "0", "0"]
