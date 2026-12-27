"""Comprehensive tests for response parsers, focusing on error handling and edge cases."""

from __future__ import annotations

import logging

import pandas as pd
import pytest

from aspy21 import AspenSqlError
from aspy21.readers.response_parser import (
    SqlAggregatesResponseParser,
    SqlHistoryResponseParser,
    SqlSnapshotResponseParser,
    StatusKey,
)


def warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def rows_of(frame: pd.DataFrame) -> list[tuple[str, list]]:
    """The rows of a frame: the time as text, and the values."""
    return [(str(time), list(values)) for time, *values in frame.itertuples()]


class TestSqlSnapshotResponseParser:
    """Tests for SqlSnapshotResponseParser error handling and edge cases."""

    def test_response_not_a_list(self):
        """A dict is not a Record-format response: raised, not taken as no data."""
        parser = SqlSnapshotResponseParser()
        with pytest.raises(AspenSqlError, match="expected a list, got dict"):
            parser.parse(
                response={"error": "invalid"},
                tag_names=["TAG1"],
                include_status=False,
                snapshot_time=pd.Timestamp("2025-01-01 00:00:00"),  # type: ignore[arg-type]
            )

    def test_response_is_none(self):
        """A NoneType is not a Record-format response: raised, not taken as no data."""
        parser = SqlSnapshotResponseParser()
        with pytest.raises(AspenSqlError, match="expected a list, got NoneType"):
            parser.parse(
                response=None,
                tag_names=["TAG1"],
                include_status=False,
                snapshot_time=pd.Timestamp("2025-01-01 00:00:00"),  # type: ignore[arg-type]
            )

    def test_empty_response_list(self, caplog):
        """No records are no data, which is logged."""
        df, descriptions = SqlSnapshotResponseParser().parse(
            response=[],
            tag_names=["TAG1"],
            include_status=False,
            snapshot_time=pd.Timestamp("2025-01-01 00:00:00"),  # type: ignore[arg-type]
        )
        assert df.empty
        assert descriptions == {}
        assert warnings(caplog) == ["No data in snapshot SQL response"]

    def test_only_records_of_requested_tags_are_used(self):
        """Records without a name or of another tag are left out; columns as requested."""
        df, descriptions = SqlSnapshotResponseParser().parse(
            response=[
                {"name->ip_input_value": 10.5, "name->ip_description": "No name"},
                {"name": "TAG1", "name->ip_input_value": 10.0, "name->ip_description": "One"},
                {"name": "TAG2", "name->ip_input_value": 20.0, "name->ip_description": "Two"},
                {"name": "TAG3", "name->ip_input_value": 30.0, "name->ip_description": None},
            ],
            tag_names=["TAG3", "TAG1"],
            include_status=False,
            snapshot_time=pd.Timestamp("2025-01-01 00:00:00"),  # type: ignore[arg-type]
        )
        assert list(df.columns) == ["TAG3", "TAG1"]
        assert rows_of(df) == [("2025-01-01 00:00:00", [30.0, 10.0])]
        assert descriptions == {"TAG1": "One"}


class TestSqlHistoryResponseParser:
    """Tests for SqlHistoryResponseParser error handling and edge cases."""

    def test_response_not_a_list(self):
        """A dict is not a Record-format response: raised, not taken as no data."""
        parser = SqlHistoryResponseParser()
        with pytest.raises(AspenSqlError, match="expected a list, got dict"):
            parser.parse(
                response={"error": "invalid"},
                tag_names=["TAG1"],
                include_status=False,
                max_rows=1000,
            )

    def test_response_is_none(self):
        """A NoneType is not a Record-format response: raised, not taken as no data."""
        parser = SqlHistoryResponseParser()
        with pytest.raises(AspenSqlError, match="expected a list, got NoneType"):
            parser.parse(
                response=None,
                tag_names=["TAG1"],
                include_status=False,
                max_rows=1000,
            )

    def test_empty_response_list(self, caplog):
        """No records are no data, which is logged."""
        frames, descriptions = SqlHistoryResponseParser().parse(
            response=[],
            tag_names=["TAG1"],
            include_status=False,
            max_rows=1000,
        )
        assert frames == []
        assert descriptions == {}
        assert warnings(caplog) == ["No data in SQL response"]

    def test_tag_with_no_records_in_response(self, caplog):
        """A requested tag without records gets no frame, and a warning."""
        frames, _ = SqlHistoryResponseParser().parse(
            response=[
                {"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "value": 10.0},
                {"ts": "2025-01-01T00:00:10Z", "name": "TAG2", "value": 20.0},
            ],
            tag_names=["TAG1", "TAG2", "TAG3"],
            include_status=False,
            max_rows=1000,
        )
        assert [list(frame.columns) for frame in frames] == [["TAG1"], ["TAG2"]]
        assert [rows_of(frame) for frame in frames] == [
            [("2025-01-01 00:00:00+00:00", [10.0])],
            [("2025-01-01 00:00:10+00:00", [20.0])],
        ]
        assert warnings(caplog) == ["No data in SQL response for tag TAG3"]

    def test_iso_timestamps_parsed_like_single_values(self):
        """Timestamps parsed together equal each one parsed on its own."""
        stamps = ["2025-01-01T00:00:00Z", "2025-01-01T00:00:10.5Z"]
        frames, _ = SqlHistoryResponseParser().parse(
            response=[{"ts": ts, "name": "TAG1", "value": 1.0} for ts in stamps],
            tag_names=["TAG1"],
            include_status=False,
            max_rows=1000,
        )
        assert list(frames[0].index) == [pd.to_datetime(ts) for ts in stamps]

    def test_non_iso_timestamps_parsed_one_by_one(self):
        """Timestamps that are not all ISO 8601 still parse."""
        frames, _ = SqlHistoryResponseParser().parse(
            response=[
                {"ts": "2025-01-01T00:00:00", "name": "TAG1", "value": 1.0},
                {"ts": "01-Jan-25 00:00:10", "name": "TAG1", "value": 2.0},
            ],
            tag_names=["TAG1"],
            include_status=False,
            max_rows=1000,
        )
        assert list(frames[0].index) == [
            pd.Timestamp("2025-01-01 00:00:00"),
            pd.Timestamp("2025-01-01 00:00:10"),
        ]

    def test_status_missing_on_some_records(self):
        """Records without a status get NaN in the status column."""
        frames, _ = SqlHistoryResponseParser().parse(
            response=[
                {"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "value": 1.0, "status": 0},
                {"ts": "2025-01-01T00:00:10Z", "name": "TAG1", "value": 2.0},
            ],
            tag_names=["TAG1"],
            include_status=True,
            max_rows=1000,
        )
        status = frames[0][StatusKey("TAG1")]
        assert status.iloc[0] == 0
        assert pd.isna(status.iloc[1])


class TestSqlAggregatesResponseParser:
    """Tests for SqlAggregatesResponseParser - most critical for coverage."""

    def test_items_that_are_not_records(self, caplog):
        """Anything but a record in the list is skipped with a warning."""
        frames, _ = SqlAggregatesResponseParser().parse(
            response=[1, {"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "avg": 10.5}, None],
            tag_names=["TAG1"],
            value_column="avg",
            max_rows=1000,
        )
        assert [rows_of(frame) for frame in frames] == [[("2025-01-01 00:00:00+00:00", [10.5])]]
        assert warnings(caplog) == ["Skipped 2 non-record item(s) in SQL aggregates response"]

    def test_response_missing_data_field(self):
        """Test when response dict has no 'data' field: an error, not an empty result."""
        parser = SqlAggregatesResponseParser()
        with pytest.raises(AspenSqlError, match="no 'data' field"):
            parser.parse(
                response={"result": "error", "message": "something went wrong"},
                tag_names=["TAG1"],
                value_column="AVG",
                max_rows=1000,
            )

    def test_data_field_not_a_list(self):
        """Test when 'data' field is not a list: an error, not an empty result."""
        parser = SqlAggregatesResponseParser()
        with pytest.raises(AspenSqlError, match="'data' is str"):
            parser.parse(
                response={"data": "not a list"},
                tag_names=["TAG1"],
                value_column="AVG",
                max_rows=1000,
            )

    @pytest.mark.parametrize(
        ("response", "message"),
        [
            ([], "Empty SQL aggregates response"),
            ({"data": []}, "Empty 'data' array in SQL aggregates response"),
            (
                {"data": [{"cols": [{"i": 0, "n": "ts"}], "rows": []}]},
                "No columns or rows in SQL aggregates response",
            ),
            (
                {"data": [{"rows": [{"fld": [{"i": 0, "v": "2025-01-01T00:00:00Z"}]}]}]},
                "No columns or rows in SQL aggregates response",
            ),
        ],
        ids=["no_records", "no_result_set", "no_rows", "no_columns"],
    )
    def test_response_without_data(self, caplog, response, message):
        """An empty reply is no data, and the warning says what was empty."""
        result = SqlAggregatesResponseParser().parse_counted(
            response=response, tag_names=["TAG1"], value_column="avg", max_rows=1000
        )
        assert result == ([], {}, {})
        assert warnings(caplog) == [message]

    def test_result_set_not_dict(self):
        """Test when first element of data array is not a dict: an error, not an empty result."""
        parser = SqlAggregatesResponseParser()
        with pytest.raises(AspenSqlError, match="result set is str"):
            parser.parse(
                response={"data": ["not a dict"]},
                tag_names=["TAG1"],
                value_column="AVG",
                max_rows=1000,
            )

    def test_invalid_column_definitions_are_ignored(self):
        """Columns without an index or a name are left out, the others are used."""
        response = _aggregates_response([_row("2025-01-01T00:00:00Z", value=10.5)])
        response["data"][0]["cols"] += [{"i": 3}, {"n": "avg"}, "avg"]
        response["data"][0]["rows"][0]["fld"] += [{"i": 3, "v": 99.0}, {"i": 7, "v": 99.0}, 99.0]
        frames, _ = SqlAggregatesResponseParser().parse(
            response=response, tag_names=["TAG1"], value_column="avg", max_rows=1000
        )
        assert [rows_of(frame) for frame in frames] == [[("2025-01-01 00:00:00+00:00", [10.5])]]

    @pytest.mark.parametrize(
        ("bad_row", "message", "count"),
        [
            (
                {"other": "data"},
                "Skipped 1 row(s) with invalid structure, e.g. {'other': 'data'}",
                1,
            ),
            (
                {"fld": [{"i": 0, "v": None}, {"i": 1, "v": "TAG1"}, {"i": 2, "v": 9.5}]},
                "Skipped 1 record(s) without timestamp for TAG1",
                2,
            ),
        ],
        ids=["no_fields", "null_timestamp"],
    )
    def test_bad_row_is_skipped(self, caplog, bad_row, message, count):
        """The rows around a bad one are used; a record of the tag counts for the row limit."""
        frames, _, counts = SqlAggregatesResponseParser().parse_counted(
            response=_aggregates_response([bad_row, _row("2025-01-01T00:00:00Z", value=10.5)]),
            tag_names=["TAG1"],
            value_column="avg",
            max_rows=1000,
        )
        assert [rows_of(frame) for frame in frames] == [[("2025-01-01 00:00:00+00:00", [10.5])]]
        assert counts == {"TAG1": count}
        assert warnings(caplog) == [message]

    def test_missing_value_column(self, caplog):
        """A reply with another value than the one asked for gives no values."""
        frames, _, counts = SqlAggregatesResponseParser().parse_counted(
            response=_aggregates_response([_row("2025-01-01T00:00:00Z", value=10.5)]),
            tag_names=["TAG1"],
            value_column="max",
            max_rows=1000,
        )
        assert frames == []
        assert counts == {"TAG1": 1}
        assert warnings(caplog) == [
            (
                "Skipped 1 record(s) without value column 'max' for TAG1, "
                "e.g. fields ['ts', 'name', 'avg']"
            ),
            "No valid rows extracted for tag TAG1",
        ]

    @pytest.mark.parametrize("value", [0, 0.0])
    def test_zero_aggregate_value_is_kept(self, value):
        """A zero average/range is valid data, not a missing value."""
        parser = SqlAggregatesResponseParser()
        frames, _ = parser.parse(
            response=[{"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "avg": value}],
            tag_names=["TAG1"],
            value_column="avg",
            max_rows=1000,
        )

        assert len(frames) == 1
        assert frames[0]["TAG1"].tolist() == [value]

    def test_null_aggregate_value_is_skipped(self):
        """IP.21 returns avg=null for periods and tags without an average (e.g. text values)."""
        frames, _ = SqlAggregatesResponseParser().parse(
            response=[
                {"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "avg": None},
                {"ts": "2025-01-01T01:00:00Z", "name": "TAG1", "avg": 10.5},
                {"ts": "2025-01-01T00:00:00Z", "name": "TAG2", "avg": None},
            ],
            tag_names=["TAG1", "TAG2"],
            value_column="avg",
            max_rows=1000,
        )
        assert [list(frame.columns) for frame in frames] == [["TAG1"]]
        assert rows_of(frames[0]) == [("2025-01-01 01:00:00+00:00", [10.5])]

    def test_alternative_field_names(self):
        """The fields can also have the names of the table's columns."""
        record = {
            "ip_trend_time": "2025-01-01T00:00:00Z",
            "ip_tag_name": "TAG1",
            "ip_avg": 10.5,
            "ip_description": "One",
        }
        frames, descriptions = SqlAggregatesResponseParser().parse(
            response=[record], tag_names=["TAG1"], value_column="avg", max_rows=1000
        )
        assert [rows_of(frame) for frame in frames] == [[("2025-01-01 00:00:00+00:00", [10.5])]]
        assert descriptions == {"TAG1": "One"}


def _aggregates_response(rows):
    """Aggregates response in the SQL 'Original' format, as returned by IP.21."""
    cols = [{"i": 0, "n": "ts"}, {"i": 1, "n": "name"}, {"i": 2, "n": "avg"}]
    return {"data": [{"r": "D", "cols": cols, "rows": rows}]}


def _row(ts: str, name: str = "TAG1", value: float | None = 1.0) -> dict:
    fields = [{"i": 0, "v": ts}, {"i": 1, "v": name}]
    if value is not None:
        fields.append({"i": 2, "v": value})
    return {"fld": fields}


class TestAggregatesParserLogging:
    """Log volume must not grow with the number of rows."""

    def _parse(self, rows, caplog, level=logging.DEBUG):
        with caplog.at_level(level, logger="aspy21.readers.response_parser"):
            return SqlAggregatesResponseParser().parse(
                response=_aggregates_response(rows),
                tag_names=["TAG1"],
                value_column="avg",
                max_rows=0,
            )

    def test_debug_log_size_independent_of_row_count(self, caplog):
        ts = pd.date_range("2025-01-01", periods=1000, freq="min")
        frames, _ = self._parse([_row(str(t)) for t in ts], caplog)

        assert len(frames[0]) == 1000
        assert len(caplog.records) <= 6
        assert all(len(r.getMessage()) < 200 for r in caplog.records)

    def test_no_info_messages(self, caplog):
        """Per-tag parse summaries are DEBUG; the formatter reports totals at INFO."""
        frames, _ = self._parse([_row("2025-01-01 00:00:00")], caplog, level=logging.INFO)

        assert len(frames[0]) == 1
        assert caplog.records == []

    def test_rows_without_value_summarized_once(self, caplog):
        rows = [_row(f"2025-01-01 00:{m:02d}:00", value=None) for m in range(50)]
        rows.append(_row("2025-01-01 01:00:00"))
        frames, _ = self._parse(rows, caplog, level=logging.WARNING)

        assert len(frames[0]) == 1
        messages = [r.getMessage() for r in caplog.records]
        assert messages == [
            "Skipped 50 record(s) without value column 'avg' for TAG1, e.g. fields ['ts', 'name']"
        ]

    def test_rows_without_timestamp_summarized_once(self, caplog):
        rows = [{"fld": [{"i": 1, "v": "TAG1"}, {"i": 2, "v": 1.0}]} for _ in range(20)]
        self._parse(rows, caplog, level=logging.WARNING)

        messages = [r.getMessage() for r in caplog.records]
        assert messages[0] == "Skipped 20 record(s) without timestamp for TAG1"
        assert len(messages) == 2  # plus "No valid rows extracted for tag TAG1"

    def test_invalid_rows_summarized_once(self, caplog):
        rows = [{"bad": i} for i in range(30)] + [_row("2025-01-01 00:00:00")]
        frames, _ = self._parse(rows, caplog, level=logging.WARNING)

        assert len(frames[0]) == 1
        messages = [r.getMessage() for r in caplog.records]
        assert messages == ["Skipped 30 row(s) with invalid structure, e.g. {'bad': 0}"]

    def test_records_without_tag_name_summarized_once(self, caplog):
        rows = [{"fld": [{"i": 0, "v": "2025-01-01"}, {"i": 2, "v": 1.0}]} for _ in range(10)]
        rows.append(_row("2025-01-01 00:00:00"))
        self._parse(rows, caplog, level=logging.WARNING)

        messages = [r.getMessage() for r in caplog.records]
        assert messages == [
            "Skipped 10 record(s) without a tag name field, e.g. fields ['ts', 'avg']"
        ]

    def test_response_body_not_logged_by_parser(self, caplog):
        frames, _ = self._parse([_row("2025-01-01 00:00:00", value=123.456)], caplog)

        assert frames[0]["TAG1"].tolist() == [123.456]
        assert "123.456" not in caplog.text
