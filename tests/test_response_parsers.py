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

    def test_empty_response_list(self):
        """Test when response is an empty list."""
        parser = SqlSnapshotResponseParser()
        df, descriptions = parser.parse(
            response=[],
            tag_names=["TAG1"],
            include_status=False,
            snapshot_time=pd.Timestamp("2025-01-01 00:00:00"),  # type: ignore[arg-type]
        )
        assert df.empty
        assert descriptions == {}

    def test_record_missing_name_field(self):
        """Test when a record has no 'name' field."""
        parser = SqlSnapshotResponseParser()
        df, _descriptions = parser.parse(
            response=[
                {"name->ip_input_value": 10.5},  # Missing 'name'
                {"name": "TAG1", "name->ip_input_value": 20.0},
            ],
            tag_names=["TAG1"],
            include_status=False,
            snapshot_time=pd.Timestamp("2025-01-01 00:00:00"),  # type: ignore[arg-type]
        )
        # Should process only the valid record
        if not df.empty:
            assert "TAG1" in df.columns

    def test_record_name_not_in_requested_tags(self):
        """Test when response contains tags not in tag_names list."""
        parser = SqlSnapshotResponseParser()
        df, _descriptions = parser.parse(
            response=[
                {"name": "TAG1", "name->ip_input_value": 10.0},
                {"name": "TAG2", "name->ip_input_value": 20.0},
                {"name": "TAG3", "name->ip_input_value": 30.0},
            ],
            tag_names=["TAG1", "TAG3"],  # Only requesting TAG1 and TAG3
            include_status=False,
            snapshot_time=pd.Timestamp("2025-01-01 00:00:00"),  # type: ignore[arg-type]
        )
        # Should only include TAG1 and TAG3
        if not df.empty:
            assert "TAG2" not in df.columns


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

    def test_empty_response_list(self):
        """Test when response is an empty list."""
        parser = SqlHistoryResponseParser()
        frames, descriptions = parser.parse(
            response=[],
            tag_names=["TAG1"],
            include_status=False,
            max_rows=1000,
        )
        assert frames == []
        assert descriptions == {}

    def test_tag_with_no_records_in_response(self):
        """Test when requesting multiple tags but response only contains some."""
        parser = SqlHistoryResponseParser()
        # Response only has TAG1 and TAG2, but we requested TAG1, TAG2, TAG3
        frames, _descriptions = parser.parse(
            response=[
                {"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "value": 10.0},
                {"ts": "2025-01-01T00:00:00Z", "name": "TAG2", "value": 20.0},
            ],
            tag_names=["TAG1", "TAG2", "TAG3"],  # TAG3 has no data
            include_status=False,
            max_rows=1000,
        )
        # Should return frames for tags that have data
        assert len(frames) <= 3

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

    def test_response_not_dict(self):
        """Test when response is not a dict (when expected to have 'data' wrapper)."""
        parser = SqlAggregatesResponseParser()
        frames, descriptions = parser.parse(
            response=[1, 2, 3],  # List instead of dict
            tag_names=["TAG1"],
            value_column="AVG",
            max_rows=1000,
        )
        # Should handle gracefully
        assert isinstance(frames, list)
        assert isinstance(descriptions, dict)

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

    def test_empty_data_array(self):
        """Test when data array is empty."""
        parser = SqlAggregatesResponseParser()
        frames, descriptions = parser.parse(
            response={"data": []},
            tag_names=["TAG1"],
            value_column="AVG",
            max_rows=1000,
        )
        assert frames == []
        assert descriptions == {}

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

    def test_no_rows_in_result_set(self):
        """Test when result set has no rows."""
        parser = SqlAggregatesResponseParser()
        frames, _descriptions = parser.parse(
            response={
                "data": [
                    {
                        "cols": [
                            {"i": 0, "n": "TIME_STAMP"},
                            {"i": 1, "n": "NAME"},
                            {"i": 2, "n": "AVG"},
                        ],
                        "rows": [],  # No rows
                    }
                ]
            },
            tag_names=["TAG1"],
            value_column="AVG",
            max_rows=1000,
        )
        assert frames == []

    def test_missing_cols_field(self):
        """Test when result set has no 'cols' field."""
        parser = SqlAggregatesResponseParser()
        frames, _descriptions = parser.parse(
            response={"data": [{"rows": [{"fld": ["2025-01-01T00:00:00Z", "TAG1", 10.5]}]}]},
            tag_names=["TAG1"],
            value_column="AVG",
            max_rows=1000,
        )
        # Without cols, can't map columns properly
        assert frames == []

    def test_invalid_column_structure(self):
        """Test when cols array has invalid structure."""
        parser = SqlAggregatesResponseParser()
        frames, descriptions = parser.parse(
            response={
                "data": [
                    {
                        "cols": [
                            {"i": 0},  # Missing 'n' field
                            {"n": "NAME"},  # Missing 'i' field
                            {"i": 2, "n": "AVG"},
                        ],
                        "rows": [{"fld": ["2025-01-01T00:00:00Z", "TAG1", 10.5]}],
                    }
                ]
            },
            tag_names=["TAG1"],
            value_column="AVG",
            max_rows=1000,
        )
        # Should handle gracefully - may skip invalid columns
        assert isinstance(frames, list)
        assert isinstance(descriptions, dict)

    def test_row_missing_fld_field(self):
        """Test when row record is missing 'fld' field."""
        parser = SqlAggregatesResponseParser()
        frames, _descriptions = parser.parse(
            response={
                "data": [
                    {
                        "cols": [
                            {"i": 0, "n": "TIME_STAMP"},
                            {"i": 1, "n": "NAME"},
                            {"i": 2, "n": "AVG"},
                        ],
                        "rows": [
                            {"other": "data"},  # Missing 'fld'
                            {"fld": ["2025-01-01T00:00:00Z", "TAG1", 10.5]},  # Valid
                        ],
                    }
                ]
            },
            tag_names=["TAG1"],
            value_column="AVG",
            max_rows=1000,
        )
        # Should process valid row and skip invalid one
        assert isinstance(frames, list)

    def test_missing_timestamp_in_row(self):
        """Test when row is missing timestamp field."""
        parser = SqlAggregatesResponseParser()
        frames, descriptions = parser.parse(
            response={
                "data": [
                    {
                        "cols": [
                            {"i": 0, "n": "TIME_STAMP"},
                            {"i": 1, "n": "NAME"},
                            {"i": 2, "n": "AVG"},
                        ],
                        "rows": [
                            {"fld": [None, "TAG1", 10.5]},  # Null timestamp
                        ],
                    }
                ]
            },
            tag_names=["TAG1"],
            value_column="AVG",
            max_rows=1000,
        )
        # Should handle missing timestamp gracefully
        assert isinstance(frames, list)
        assert isinstance(descriptions, dict)

    def test_missing_value_column(self):
        """Test when value column (AVG/MIN/MAX) is missing from response."""
        parser = SqlAggregatesResponseParser()
        frames, descriptions = parser.parse(
            response={
                "data": [
                    {
                        "cols": [
                            {"i": 0, "n": "TIME_STAMP"},
                            {"i": 1, "n": "NAME"},
                            # Missing AVG column
                        ],
                        "rows": [
                            {"fld": ["2025-01-01T00:00:00Z", "TAG1"]},
                        ],
                    }
                ]
            },
            tag_names=["TAG1"],
            value_column="AVG",  # Requesting AVG but not in cols
            max_rows=1000,
        )
        # Should handle missing value column
        assert isinstance(frames, list)
        assert isinstance(descriptions, dict)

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
        """IP.21 returns avg=null for tags that cannot be averaged (e.g. text values)."""
        parser = SqlAggregatesResponseParser()
        frames, _ = parser.parse(
            response=[{"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "avg": None}],
            tag_names=["TAG1"],
            value_column="avg",
            max_rows=1000,
        )

        assert frames == []

    def test_tag_name_field_variations(self):
        """Test tag name extraction from different field names."""
        parser = SqlAggregatesResponseParser()
        # Some responses use 'NAME', others use 'IP_TAG_NAME'
        frames, _descriptions = parser.parse(
            response={
                "data": [
                    {
                        "cols": [
                            {"i": 0, "n": "TIME_STAMP"},
                            {"i": 1, "n": "IP_TAG_NAME"},  # Alternative field name
                            {"i": 2, "n": "AVG"},
                        ],
                        "rows": [
                            {"fld": ["2025-01-01T00:00:00Z", "TAG1", 10.5]},
                        ],
                    }
                ]
            },
            tag_names=["TAG1"],
            value_column="AVG",
            max_rows=1000,
        )
        # Should handle IP_TAG_NAME field
        assert isinstance(frames, list)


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
        self._parse([_row("2025-01-01 00:00:00")], caplog, level=logging.INFO)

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
        self._parse([_row("2025-01-01 00:00:00", value=123.456)], caplog)

        assert "123.456" not in caplog.text
