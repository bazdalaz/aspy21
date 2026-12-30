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
        """No records are no data. The client logs it, with the names of the tags."""
        df, descriptions = SqlSnapshotResponseParser().parse(
            response=[],
            tag_names=["TAG1"],
            include_status=False,
            snapshot_time=pd.Timestamp("2025-01-01 00:00:00"),  # type: ignore[arg-type]
        )
        assert df.empty
        assert descriptions == {}
        assert warnings(caplog) == []

    def test_only_records_of_requested_tags_are_used(self):
        """Records of another tag are left out; columns as requested."""
        df, descriptions = SqlSnapshotResponseParser().parse(
            response=[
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

    def test_empty_response_list(self, caplog):
        """No records are no data. The client logs it, with the names of the tags."""
        frames, descriptions = SqlHistoryResponseParser().parse(
            response=[],
            tag_names=["TAG1"],
            include_status=False,
            max_rows=1000,
        )
        assert frames == []
        assert descriptions == {}
        assert warnings(caplog) == []

    def test_tag_with_no_records_in_response(self):
        """A requested tag without records gets no frame."""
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

    def test_empty_response_list(self, caplog):
        """No records are no data. The client logs it, with the names of the tags."""
        result = SqlAggregatesResponseParser().parse(
            response=[], tag_names=["TAG1"], value_column="avg", max_rows=1000
        )
        assert result == ([], {}, {})
        assert warnings(caplog) == []

    @pytest.mark.parametrize("value", [0, 0.0])
    def test_zero_aggregate_value_is_kept(self, value):
        """A zero average/range is valid data, not a missing value."""
        parser = SqlAggregatesResponseParser()
        frames, _, _ = parser.parse(
            response=[{"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "avg": value}],
            tag_names=["TAG1"],
            value_column="avg",
            max_rows=1000,
        )

        assert len(frames) == 1
        assert frames[0]["TAG1"].tolist() == [value]

    def test_null_aggregate_value_is_skipped(self):
        """IP.21 returns avg=null for periods and tags without an average (e.g. text values)."""
        frames, _, _ = SqlAggregatesResponseParser().parse(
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
        frames, descriptions, _ = SqlAggregatesResponseParser().parse(
            response=[record], tag_names=["TAG1"], value_column="avg", max_rows=1000
        )
        assert [rows_of(frame) for frame in frames] == [[("2025-01-01 00:00:00+00:00", [10.5])]]
        assert descriptions == {"TAG1": "One"}


def _row(ts: str, name: str = "TAG1", value: float | None = 1.0) -> dict:
    return {"ts": ts, "name": name, "avg": value}


class TestAggregatesParserLogging:
    """Log volume must not grow with the number of rows."""

    def _parse(self, rows, caplog, level=logging.DEBUG):
        with caplog.at_level(level, logger="aspy21.readers.response_parser"):
            return SqlAggregatesResponseParser().parse(
                response=rows,
                tag_names=["TAG1"],
                value_column="avg",
                max_rows=1000,
            )

    def test_debug_log_size_independent_of_row_count(self, caplog):
        ts = pd.date_range("2025-01-01", periods=1000, freq="min")
        frames, _, _ = self._parse([_row(str(t)) for t in ts], caplog)

        assert len(frames[0]) == 1000
        assert len(caplog.records) <= 6
        assert all(len(r.getMessage()) < 200 for r in caplog.records)

    def test_no_info_messages(self, caplog):
        """Per-tag parse summaries are DEBUG; the formatter reports totals at INFO."""
        frames, _, _ = self._parse([_row("2025-01-01 00:00:00")], caplog, level=logging.INFO)

        assert len(frames[0]) == 1
        assert caplog.records == []

    def test_rows_without_value_summarized_once(self, caplog):
        rows = [_row(f"2025-01-01 00:{m:02d}:00", value=None) for m in range(50)]
        rows.append(_row("2025-01-01 01:00:00"))
        frames, _, _ = self._parse(rows, caplog, level=logging.WARNING)

        assert len(frames[0]) == 1
        messages = [r.getMessage() for r in caplog.records]
        assert messages == ["Skipped 50 record(s) without a value for TAG1"]

    def test_response_body_not_logged_by_parser(self, caplog):
        frames, _, _ = self._parse([_row("2025-01-01 00:00:00", value=123.456)], caplog)

        assert frames[0]["TAG1"].tolist() == [123.456]
        assert "123.456" not in caplog.text
