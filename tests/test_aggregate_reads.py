"""Tests for aggregate reads: row limits, empty responses and the period across DST.

The mock server behaves like IP.21 does for history queries on a live server: the m="..."
row limit applies to the whole result, and rows come back grouped by tag in query order.
"""

from __future__ import annotations

import logging
import re
import time
import xml.etree.ElementTree as ET

import httpx
import pandas as pd
import pytest

from aspy21 import AspenClient, AspenSqlError, OutputFormat, ReaderType
from aspy21.query_builder import SqlAggregatesQueryBuilder
from aspy21.readers import AggregatesReader

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SQL_URL = f"{BASE_URL}/SQL"


def original_format(rows: list[dict]) -> dict:
    """Rows in the response="Original" format: column definitions and field lists."""
    cols = [{"i": 0, "n": "ts"}, {"i": 1, "n": "name"}, {"i": 2, "n": "avg"}]
    fields = [
        {"fld": [{"i": 0, "v": r["ts"]}, {"i": 1, "v": r["name"]}, {"i": 2, "v": r["avg"]}]}
        for r in rows
    ]
    return {"data": [{"cols": cols, "rows": fields}]}


def aggregates_server(
    rows_per_tag: dict[str, int],
    limits: list[int | None] | None = None,
    nulls_per_tag: dict[str, int] | None = None,
):
    """Return a side effect answering aggregates queries like IP.21 (response format sent).

    limits records the m="..." of each request (None when left out); the first
    nulls_per_tag[tag] records of a tag have no value, as IP.21 returns periods without data.
    """
    nulls = nulls_per_tag or {}

    def respond(request: httpx.Request) -> httpx.Response:
        root = ET.fromstring(request.content.decode())
        m = root.get("m")
        limit = int(m) if m else 0
        if limits is not None:
            limits.append(int(m) if m else None)
        tags = re.findall(r"name = '([^']+)'", root.text or "")
        rows = [
            {
                "ts": f"2025-01-01T{i // 60:02d}:{i % 60:02d}:00Z",
                "name": tag,
                "avg": None if i < nulls.get(tag, 0) else float(i),
            }
            for tag in tags
            for i in range(rows_per_tag.get(tag, 0))
        ]
        rows = rows[:limit] if limit else rows
        if root.get("response") == "Original":
            return httpx.Response(200, json=original_format(rows))
        return httpx.Response(200, json=rows)

    return respond


def read_avg(
    mock_api,
    rows_per_tag: dict[str, int],
    tags: list[str],
    limit: int,
    limits=None,
    nulls_per_tag: dict[str, int] | None = None,
) -> tuple[pd.DataFrame, int]:
    """Read AVG data; return the DataFrame and the number of requests sent."""
    server = aggregates_server(rows_per_tag, limits, nulls_per_tag)
    route = mock_api.post(SQL_URL).mock(side_effect=server)
    with AspenClient(BASE_URL, datasource="IP21") as client:
        df = client.read(
            tags,
            start="2025-01-01 00:00:00",
            end="2025-01-01 12:00:00",
            interval=60,
            read_type=ReaderType.AVG,
            limit=limit,
            output=OutputFormat.DATAFRAME,
        )
    return df, route.call_count


def counts(df: pd.DataFrame, tags: list[str]) -> dict[str, int]:
    return {tag: len(df[tag].dropna()) if tag in df.columns else 0 for tag in tags}


class TestRowLimit:
    def test_limit_is_sent_for_all_tags(self, mock_api):
        limits: list[int | None] = []
        read_avg(mock_api, {"A": 5, "B": 5, "C": 5}, ["A", "B", "C"], limit=10, limits=limits)

        assert limits == [30]  # 10 rows per tag, shared by the UNION ALL

    @pytest.mark.parametrize(
        "tags", [["FAST", "SLOW"], ["SLOW", "FAST"]], ids=["dense-first", "dense-last"]
    )
    def test_every_tag_gets_its_limit(self, mock_api, tags):
        limits: list[int | None] = []
        df, calls = read_avg(mock_api, {"FAST": 120, "SLOW": 15}, tags, limit=10, limits=limits)

        assert counts(df, tags) == dict.fromkeys(tags, 10)
        assert list(df.columns) == tags
        # The batch filled up; the one tag left short is read again on its own
        assert calls == 2
        assert limits == [20, 10]

    def test_every_tag_gets_its_limit_in_original_format(self, mock_api, monkeypatch):
        """The fallback response format detects a capped result too."""
        monkeypatch.setattr(SqlAggregatesQueryBuilder, "RESPONSE_FORMAT", "Original")
        tags = ["FAST", "SLOW"]

        df, calls = read_avg(mock_api, {"FAST": 120, "SLOW": 15}, tags, limit=10)

        assert counts(df, tags) == dict.fromkeys(tags, 10)
        assert calls == 2

    def test_one_request_when_limit_not_reached(self, mock_api):
        df, calls = read_avg(mock_api, {"A": 5, "B": 7}, ["A", "B"], limit=10)

        assert counts(df, ["A", "B"]) == {"A": 5, "B": 7}
        assert calls == 1

    def test_warning_when_tag_reaches_limit(self, mock_api, caplog):
        """Previously the parser cut the rows without a warning."""
        with caplog.at_level(logging.WARNING):
            df, _ = read_avg(mock_api, {"A": 40, "B": 3}, ["A", "B"], limit=10)

        assert counts(df, ["A", "B"]) == {"A": 10, "B": 3}
        assert (
            "A: returned 10 rows, the row limit; values after 2025-01-01 00:09:00 may be missing"
            in caplog.text
        )
        assert "B: returned" not in caplog.text

    def test_no_missing_data_warning_for_tags_read_again(self, mock_api, caplog):
        with caplog.at_level(logging.WARNING):
            read_avg(mock_api, {"A": 40, "B": 30}, ["A", "B"], limit=10)

        assert "No data in SQL aggregates response" not in caplog.text

    def test_zero_limit_leaves_m_out(self, mock_api):
        """No limit: m is left out, as before (what m="0" does is not verified).

        read() rejects limit=0, so the reader is called directly.
        """
        limits: list[int | None] = []
        route = mock_api.post(SQL_URL).mock(
            side_effect=aggregates_server({"A": 40, "B": 30}, limits)
        )
        with httpx.Client() as http:
            reader = AggregatesReader(BASE_URL, "IP21", http)
            frames, _ = reader.read(
                ["A", "B"],
                start="2025-01-01 00:00:00",
                end="2025-01-01 12:00:00",
                interval=60,
                read_type=ReaderType.AVG,
                include_status=False,
                max_rows=0,
                with_description=False,
            )

        assert [len(frame) for frame in frames] == [40, 30]
        assert limits == [None]
        assert route.call_count == 1

    def test_null_values_at_the_limit_one_tag(self, mock_api, caplog):
        """A tag that reached the limit warns even if some periods had no value."""
        with caplog.at_level(logging.WARNING):
            df, calls = read_avg(mock_api, {"A": 40}, ["A"], limit=10, nulls_per_tag={"A": 3})

        assert counts(df, ["A"]) == {"A": 7}  # 10 records, 3 without a value
        assert calls == 1
        assert "A: returned 10 rows, the row limit; values after 2025-01-01 00:09:00" in (
            caplog.text
        )

    def test_null_values_at_the_limit_several_tags(self, mock_api, caplog):
        """A tag with null values that reached the limit in the batch is not read again."""
        limits: list[int | None] = []
        with caplog.at_level(logging.WARNING):
            df, calls = read_avg(
                mock_api,
                {"A": 40, "B": 15},
                ["A", "B"],
                limit=10,
                limits=limits,
                nulls_per_tag={"A": 3},
            )

        assert counts(df, ["A", "B"]) == {"A": 7, "B": 10}
        assert limits == [20, 10]  # only B is read again
        assert calls == 2
        assert (
            "2 tags returned 10 rows, the row limit; values of A after 2025-01-01 00:09:00, "
            "B after 2025-01-01 00:09:00 may be missing (raise limit to read them)" in caplog.text
        )

    def test_only_null_values_at_the_limit(self, mock_api, caplog):
        with caplog.at_level(logging.WARNING):
            df, _ = read_avg(mock_api, {"A": 40}, ["A"], limit=10, nulls_per_tag={"A": 40})

        assert df.empty
        assert "A: returned 10 rows, the row limit; values may be missing" in caplog.text


class TestResponses:
    def test_empty_body_returns_no_data(self, mock_api, caplog):
        """Previously raised AspenSqlError; history and snapshot reads return no data."""
        mock_api.post(SQL_URL).mock(
            return_value=httpx.Response(200, content=b"", headers={"content-length": "0"})
        )

        with AspenClient(BASE_URL, datasource="IP21") as client, caplog.at_level(logging.WARNING):
            result = client.read(
                ["T1"],
                start="2025-01-01 00:00:00",
                end="2025-01-01 01:00:00",
                read_type=ReaderType.AVG,
            )

        assert result == []
        assert "empty response for aggregates" in caplog.text

    def test_original_format_still_parsed(self, mock_api):
        """The parser keeps reading the column/row format (fallback response format)."""
        body = {
            "data": [
                {
                    "cols": [{"i": 0, "n": "ts"}, {"i": 1, "n": "name"}, {"i": 2, "n": "avg"}],
                    "rows": [
                        {
                            "fld": [
                                {"i": 0, "v": "2025-01-01T01:00:00Z"},
                                {"i": 1, "v": "T1"},
                                {"i": 2, "v": 2.5},
                            ]
                        }
                    ],
                }
            ]
        }
        mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=body))

        with AspenClient(BASE_URL, datasource="IP21") as client:
            result = client.read(
                ["T1"],
                start="2025-01-01 00:00:00",
                end="2025-01-01 01:00:00",
                read_type=ReaderType.AVG,
            )

        assert result == [{"timestamp": "2025-01-01T01:00:00", "tag": "T1", "value": 2.5}]

    def test_trailing_error_after_rows_raises(self, mock_api):
        rows = [{"ts": "2025-01-01T01:00:00Z", "name": "T1", "avg": 1.0}] * 3
        error = {"AtPD_ErrorCode": -1, "AtPD_ErrorString": "Query aborted"}
        mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[*rows, error]))

        with (
            AspenClient(BASE_URL, datasource="IP21") as client,
            pytest.raises(AspenSqlError, match="Query aborted"),
        ):
            client.read(
                ["T1"],
                start="2025-01-01 00:00:00",
                end="2025-01-01 01:00:00",
                read_type=ReaderType.AVG,
            )


def period_of(sql: str | None) -> int:
    """The period of an aggregates query, in tenths of seconds: the same for every tag."""
    (period,) = set(re.findall(r"\bperiod = (\d+)", sql or ""))
    return int(period)


def build_xml(**kwargs) -> ET.Element:
    args = {
        "tags": ["T1", "T2"],
        "start": "2025-01-01 00:00:00",
        "end": "2025-01-02 00:00:00",
        "datasource": "IP21",
        "read_type": ReaderType.AVG,
    }
    args.update(kwargs)
    return ET.fromstring(SqlAggregatesQueryBuilder().build(**args))


class TestQueryBuilder:
    def test_envelope_matches_history_queries(self):
        root = build_xml(max_rows=500)

        assert root.tag == "SQL"
        assert root.get("ds") == "IP21"
        assert root.get("m") == "500"
        assert root.get("response") == "Record"
        assert root.get("s") == "1"
        assert (root.text or "").count("UNION ALL") == 1

    def test_no_limit_leaves_m_out(self):
        assert "m" not in build_xml(max_rows=0).attrib

    def test_response_format_is_one_setting(self, monkeypatch):
        """Switching to the "Original" format is a one-line change."""
        monkeypatch.setattr(SqlAggregatesQueryBuilder, "RESPONSE_FORMAT", "Original")

        assert build_xml().get("response") == "Original"

    @pytest.mark.parametrize(
        ("start", "end"),
        [
            pytest.param("2025-03-30 00:00:00", "2025-03-31 00:00:00", id="spring-forward"),
            pytest.param("2025-10-26 00:00:00", "2025-10-27 00:00:00", id="fall-back"),
            pytest.param("2025-06-01 00:00:00", "2025-06-02 00:00:00", id="no-change"),
        ],
    )
    def test_period_is_wall_clock_with_server_timezone(self, start, end):
        """IP.21 computes periods on wall-clock time: a 23 or 25 hour day is 24 h."""
        root = build_xml(start=start, end=end, server_timezone="Europe/Berlin")

        assert period_of(root.text) == 24 * 3600 * 10

    def test_period_is_wall_clock_without_server_timezone(self):
        root = build_xml(start="2025-10-26 00:00:00", end="2025-10-27 00:00:00")

        assert period_of(root.text) == 24 * 3600 * 10

    def test_range_and_period_use_the_same_server_times(self):
        """Aware UTC ends are converted once: the range and the period agree (24 h)."""
        sql = (
            build_xml(
                start="2025-10-25T22:00:00Z",
                end="2025-10-26T23:00:00Z",
                server_timezone="Europe/Berlin",
            ).text
            or ""
        )

        assert "BETWEEN '26-Oct-25 00:00:00' AND '27-Oct-25 00:00:00'" in sql
        assert period_of(sql) == 24 * 3600 * 10

    # The machine zone comes from datetime.astimezone() with no argument, a method of the
    # C datetime type that cannot be patched, so only the TZ variable and time.tzset (POSIX
    # only) can change it.
    @pytest.mark.skipif(not hasattr(time, "tzset"), reason="time.tzset is not available on Windows")
    def test_aware_times_without_server_timezone_use_this_machines_zone(self, monkeypatch):
        monkeypatch.setenv("TZ", "Europe/Berlin")
        time.tzset()
        try:
            sql = build_xml(start="2025-10-25T22:00:00Z", end="2025-10-26T23:00:00Z").text or ""
        finally:
            monkeypatch.undo()
            time.tzset()

        assert "BETWEEN '26-Oct-25 00:00:00' AND '27-Oct-25 00:00:00'" in sql
        assert period_of(sql) == 24 * 3600 * 10

    def test_builder_converts_aware_times_to_server_time(self):
        """00:00 +02:00 to 04:00 +01:00 is 00:00-04:00 server time: 4 h on the clock."""
        root = build_xml(
            start="2025-10-26T00:00:00+02:00",
            end="2025-10-26T04:00:00+01:00",
            server_timezone="Europe/Berlin",
        )

        assert period_of(root.text) == 4 * 3600 * 10

    def test_interval_ignores_server_timezone(self):
        root = build_xml(
            start="2025-10-26 00:00:00",
            end="2025-10-27 00:00:00",
            interval=600,
            server_timezone="Europe/Berlin",
        )

        assert period_of(root.text) == 6000

    def test_reader_sends_wall_clock_period_for_25_hour_day(self, mock_api):
        route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[]))

        with AspenClient(BASE_URL, datasource="IP21", server_timezone="Europe/Berlin") as client:
            client.read(
                ["T1"],
                start="2025-10-26 00:00:00",
                end="2025-10-27 00:00:00",
                read_type=ReaderType.AVG,
            )

        sql = ET.fromstring(route.calls[0].request.content.decode()).text or ""
        assert period_of(sql) == 24 * 3600 * 10


def period_sent(mock_api, start: str, end: str, server_timezone: str | None) -> int:
    """Read AVG without interval; return the period sent, in tenths of seconds."""
    route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[]))
    with AspenClient(BASE_URL, datasource="IP21", server_timezone=server_timezone) as c:
        c.read(["T1"], start=start, end=end, read_type=ReaderType.AVG)
    sql = ET.fromstring(route.calls[-1].request.content.decode()).text or ""
    return period_of(sql)


class TestPeriodAcrossFallBack:
    """2025-10-26 in Europe/Berlin: 02:00-03:00 happens twice (+02:00, then +01:00).

    The period is the wall-clock difference, as IP.21 computes it (verified live: across
    the repeated hour, the wall-clock period returns a value and the elapsed one nothing).
    """

    START = "2025-10-26T00:00:00+02:00"

    def test_repeated_hour_uses_wall_clock(self, mock_api):
        """00:00-02:30 across the repeated hour is 2.5 h on the clock, 3.5 h elapsed."""
        period = period_sent(
            mock_api, "2025-10-26 00:00:00", "2025-10-26 02:30:00", "Europe/Berlin"
        )
        assert period == 25 * 3600

    @pytest.mark.parametrize(
        "end",
        [
            pytest.param("2025-10-26T03:00:00+01:00", id="aware"),
            pytest.param("2025-10-26T02:00:00+00:00", id="aware-utc"),
            pytest.param("2025-10-26T03:00:00", id="naive"),
        ],
    )
    def test_aware_ends_are_converted_first(self, mock_api, end):
        """All are 03:00 server time: the period is 3 h for each."""
        assert period_sent(mock_api, self.START, end, "Europe/Berlin") == 30 * 3600

    def test_end_after_the_change_uses_wall_clock(self, mock_api):
        """00:00 +02:00 to 04:00 +01:00 is 5 h elapsed but 4 h on the clock."""
        assert period_sent(mock_api, self.START, "2025-10-26T04:00:00+01:00", "Europe/Berlin") == (
            40 * 3600
        )

    def test_without_server_timezone_wall_clock(self, mock_api):
        period = period_sent(mock_api, "2025-10-26T00:00:00", "2025-10-26T02:30:00", None)
        assert period == 25 * 3600


class TestPeriodAroundSkippedHour:
    """2026-03-29 in Europe/Berlin: 02:00-03:00 does not exist."""

    def period(self, start: str, end: str) -> int:
        sql = build_xml(start=start, end=end, server_timezone="Europe/Berlin").text or ""
        return period_of(sql)

    def test_range_across_skipped_hour_uses_wall_clock(self):
        """00:00-05:00 is 4 h elapsed but 5 h on the clock."""
        assert self.period("2026-03-29 00:00:00", "2026-03-29 05:00:00") == 50 * 3600

    def test_start_in_skipped_hour_is_the_end_of_it(self):
        """02:30 did not exist: the range starts at 03:00."""
        assert self.period("2026-03-29 02:30:00", "2026-03-29 05:00:00") == 20 * 3600

    def test_range_inside_skipped_hour_raises(self, mock_api):
        """Both ends are 03:00: there is no time between them."""
        with (
            AspenClient(BASE_URL, datasource="IP21", server_timezone="Europe/Berlin") as c,
            pytest.raises(ValueError, match=r"got 2026-03-29 03:00:00 to 2026-03-29 03:00:00 in"),
        ):
            c.read(
                ["T1"],
                start="2026-03-29T02:00:00",
                end="2026-03-29T02:15:00",
                read_type=ReaderType.AVG,
            )

        assert not mock_api.calls


class TestPeriodUnderOneSecond:
    """A wall-clock span under 1 second raises before any request."""

    @pytest.mark.parametrize(
        ("start", "end"),
        [
            pytest.param("2025-10-26T02:00:00", "2025-10-26T02:00:00", id="zero"),
            pytest.param("2025-10-26T02:00:00.100", "2025-10-26T02:00:00.900", id="same-second"),
            pytest.param("2025-10-26T02:30:00", "2025-10-26T02:00:00", id="negative"),
        ],
    )
    def test_read_raises_before_any_request(self, mock_api, start, end):
        # No route: a request would fail as unmatched
        with (
            AspenClient(BASE_URL, datasource="IP21", server_timezone="Europe/Berlin") as client,
            pytest.raises(ValueError, match="at least 1 second|is before start"),
        ):
            client.read(["T1"], start=start, end=end, read_type=ReaderType.AVG)

        assert not mock_api.calls

    def test_builder_never_sends_period_zero(self):
        with pytest.raises(ValueError, match="at least 1 second"):
            build_xml(start="2025-10-26 02:00:00", end="2025-10-26 02:00:00")

    @pytest.mark.parametrize("read_type", [ReaderType.AVG, ReaderType.RNG])
    def test_interval_longer_than_the_range_raises(self, mock_api, read_type):
        """IP.21 returns no value for such a period, and no error."""
        with AspenClient(BASE_URL, datasource="IP21", server_timezone="Europe/Berlin") as client:
            for start, end, interval, seconds in (
                ("2026-06-01T08:00:00", "2026-06-01T09:00:00", 3601, 3600),
                ("2026-06-01T08:00:00", "2026-06-01T08:00:00.500", 60, 0),
                # 02:00 is 03:00 on this day
                ("2026-03-29T02:00:00", "2026-03-29T04:00:00", 7200, 3600),
                # 4 hours, but 3 on the clock
                ("2026-10-24T23:00:00Z", "2026-10-25T03:00:00Z", 14400, 10800),
            ):
                arguments = {"start": start, "end": end, "read_type": read_type}
                message = rf"interval \({interval} s\) is longer .* \({seconds} s\).*leave out"
                with pytest.raises(ValueError, match=message):
                    client.read(["T1"], interval=interval, **arguments)
                with pytest.raises(ValueError, match=message):
                    client.search("T*", interval=interval, **arguments)

        assert not mock_api.calls

    @pytest.mark.parametrize("interval", [1500, 3600])
    def test_interval_up_to_the_range_is_sent(self, mock_api, interval):
        route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[]))

        with AspenClient(BASE_URL, datasource="IP21") as client:
            client.read(
                ["T1"],
                start="2026-06-01T08:00:00",
                end="2026-06-01T09:00:00",
                interval=interval,
                read_type=ReaderType.AVG,
            )

        sql = ET.fromstring(route.calls[0].request.content.decode()).text or ""
        assert period_of(sql) == interval * 10

    def test_interpolated_values_can_have_a_longer_interval(self, mock_api):
        """They begin at the start of the range."""
        mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[]))

        with AspenClient(BASE_URL, datasource="IP21") as client:
            assert (
                client.read(["T1"], start="2026-06-01", end="2026-06-01T00:10", interval=3600) == []
            )


def test_hybrid_search_period_matches_the_range_read(mock_api, monkeypatch):
    """An omitted end is the time of the read, not of the check before the search."""
    times = iter([pd.Timestamp("2025-01-01 01:00:00"), pd.Timestamp("2025-01-01 01:01:00")])
    monkeypatch.setattr("aspy21.client.server_now", lambda tz: next(times))
    mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=httpx.Response(200, json={"data": {"tags": [{"t": "T1", "n": "d"}]}})
    )
    route = mock_api.post(SQL_URL).mock(return_value=httpx.Response(200, json=[]))

    with AspenClient(BASE_URL, datasource="IP21") as client:
        client.search("T*", start="2025-01-01 00:00:00", read_type=ReaderType.AVG)

    sql = ET.fromstring(route.calls[-1].request.content.decode()).text or ""
    assert sql.endswith("AND '01-Jan-25 01:01:00' AND period = 36600")  # 61 minutes
