"""Response parsers for converting API responses to DataFrames.

This module implements the Strategy Pattern for parsing different API response formats.
Each parser handles a specific response format (SQL snapshot, SQL history, SQL aggregates).
"""

from __future__ import annotations

import logging
from abc import ABC
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from ..errors import AspenSqlError
from ..utils import tag_key

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class StatusKey:
    """Name of a tag's status column inside the library.

    Never equal to a string, so it cannot be mistaken for the value column of another
    requested tag, as "<tag>_status" can. DataFrame output renames it to that name.
    """

    tag: str


def _first_not_none(record: dict, *keys: str) -> Any:
    """Return the first value for keys that is not None (0 and "" are valid values)."""
    for key in keys:
        value = record.get(key)
        if value is not None:
            return value
    return None


def _to_datetimes(values: list) -> pd.DatetimeIndex | list:
    """Parse response timestamps in one call (parsing them one by one is far slower).

    IP.21 returns ISO 8601 timestamps; any other format falls back to parsing each value.
    """
    try:
        return pd.to_datetime(values, format="ISO8601")
    except (ValueError, TypeError):
        return [pd.to_datetime(value) for value in values]


def _time_index(values: list) -> pd.Index:
    """Return response timestamps as the index of a tag's frame, named "time".

    The index is built apart from the value columns: a tag can be named "time" as well.
    """
    times = _to_datetimes(values)
    if isinstance(times, pd.DatetimeIndex):
        return times.rename("time")
    # Parsed one by one: a Series picks the dtype, as it does for a DataFrame column
    return pd.Index(pd.Series(times), name="time")


def _value_column(values: list) -> Any:
    """Return the values of a tag for its frame, integers too long for a float kept as such.

    Next to a null or a fraction pandas would turn them into floats and change their digits,
    which matters for a text tag. numeric_tag_values() makes floats of them for other tags.
    """
    if pd.Series(values).dtype == "float64" and any(
        type(value) is int and abs(value) > 2**53 for value in values
    ):
        return np.array(values, dtype=object)
    return values


def _record_list(response: object, kind: str) -> list:
    """Return response as a list of records (response="Record"), else raise AspenSqlError.

    An empty list is a well-formed "no data" response; any other shape is unexpected and
    must not be mistaken for one.
    """
    if not isinstance(response, list):
        kind_name = type(response).__name__
        raise AspenSqlError(f"Unexpected {kind} SQL response: expected a list, got {kind_name}")
    return response


class ResponseParser(ABC):  # noqa: B024
    """Abstract base class for response parsing strategies.

    Each parser implements a specific strategy for parsing API responses
    into pandas DataFrames with metadata (descriptions, status).

    Note: Subclasses implement parse() with signatures specific to their
    response format. The varying signatures are intentional as each parser
    handles fundamentally different API response structures.
    """


class SqlSnapshotResponseParser(ResponseParser):
    """Parser for SQL snapshot responses.

    Parses SQL query responses containing current (snapshot) values for multiple tags.
    Returns a single-row DataFrame at the snapshot timestamp.
    """

    def parse(
        self,
        response: object,
        tag_names: list[str],
        include_status: bool,
        snapshot_time: pd.Timestamp,
    ) -> tuple[pd.DataFrame, dict[str, str]]:
        """Parse SQL snapshot response into DataFrame with descriptions/status.

        Args:
            response: SQL query response, a list of records
            tag_names: List of tag names to extract
            include_status: Whether to include status column
            snapshot_time: Timestamp to use for the snapshot

        Returns:
            Tuple of (DataFrame with single row, tag descriptions dict). A status column
            is named StatusKey(tag)
        """
        response = _record_list(response, "snapshot")
        if not response:
            logger.warning("No data in snapshot SQL response")
            return pd.DataFrame(), {}

        values: dict[str, object] = {}
        descriptions: dict[str, str] = {}
        status_map: dict[str, object] = {}

        requested = {tag_key(name): name for name in tag_names}
        not_records = 0
        for record in response:
            if not isinstance(record, dict):
                not_records += 1
                continue
            tag_name = requested.get(tag_key(record.get("name")))
            if not tag_name:
                continue

            # Extract value
            if "name->ip_input_value" in record:
                values[tag_name] = record.get("name->ip_input_value")

            # Extract description
            if "name->ip_description" in record and record["name->ip_description"] is not None:
                descriptions[tag_name] = record["name->ip_description"]

            # Extract status if requested
            if include_status and "name->ip_input_quality" in record:
                status_map[tag_name] = record.get("name->ip_input_quality")

        if not_records:
            logger.warning(f"Skipped {not_records} non-record item(s) in snapshot SQL response")

        if not values:
            logger.warning("Snapshot SQL response contained no values")
            return pd.DataFrame(), descriptions

        # Columns follow the requested order, not the order of the response rows
        values = {name: values[name] for name in tag_names if name in values}
        status_map = {name: status_map[name] for name in tag_names if name in status_map}

        # Build single-row DataFrame at snapshot time
        df = pd.DataFrame([values])
        df.index = pd.DatetimeIndex([snapshot_time], name="time")

        # Add status columns if requested
        if include_status and status_map:
            status_df = pd.DataFrame([status_map])
            status_df.index = df.index
            status_df.columns = [StatusKey(tag) for tag in status_map]
            df = pd.concat([df, status_df], axis=1)

        return df, descriptions


class SqlHistoryResponseParser(ResponseParser):
    """Parser for SQL history responses.

    Parses SQL query responses containing historical data for multiple tags.
    Returns a list of DataFrames (one per tag).
    """

    def parse(
        self,
        response: object,
        tag_names: list[str],
        include_status: bool,
        max_rows: int,
        warn_missing: bool = True,
    ) -> tuple[list[pd.DataFrame], dict[str, str]]:
        """Parse SQL history response for multiple tags into separate DataFrames.

        Args:
            response: SQL query response, a list of records
            tag_names: List of tag names to extract
            include_status: Whether to include status column
            max_rows: Maximum rows per tag (0 = unlimited)
            warn_missing: Log a warning for each tag without data

        Returns:
            Tuple of (list of DataFrames, tag descriptions dict). A status column is
            named StatusKey(tag)
        """
        response = _record_list(response, "history")
        if not response:
            logger.warning("No data in SQL response")
            return [], {}

        # Group records by tag name
        tag_records = defaultdict(list)
        tag_descriptions = {}

        unnamed = 0
        for record in response:
            tag_name = record.get("name") if isinstance(record, dict) else None
            if not tag_name:
                unnamed += 1
                continue
            key = tag_key(tag_name)

            tag_records[key].append(record)

            # Extract description from first record of each tag
            if key not in tag_descriptions and "name->ip_description" in record:
                tag_descriptions[key] = record["name->ip_description"] or ""

        if unnamed:
            logger.warning(f"Skipped {unnamed} record(s) without a tag name in SQL response")

        # Build DataFrame for each tag
        frames = []
        times: list = []  # tags read with an interval have the same times and share an index
        index: pd.Index | None = None
        descriptions = {
            name: tag_descriptions[tag_key(name)]
            for name in tag_names
            if tag_key(name) in tag_descriptions
        }
        for tag_name in tag_names:
            records = tag_records.get(tag_key(tag_name), [])
            if max_rows > 0:
                # The first max_rows records, as a query for this tag alone returns them
                records = records[:max_rows]

            if not records:
                if warn_missing:
                    logger.warning(f"No data in SQL response for tag {tag_name}")
                continue

            incomplete = next((r for r in records if "ts" not in r or "value" not in r), None)
            if incomplete is not None:
                # A record without a timestamp or value is not a history record
                raise AspenSqlError(
                    f"Unexpected history SQL response: record without 'ts' or 'value' for "
                    f"{tag_name}, fields {list(incomplete.keys())}"
                )

            # Build DataFrame from records
            columns: dict[str | StatusKey, Any] = {
                tag_name: _value_column([record["value"] for record in records]),
            }
            # Include status if present in response (NaN for records without one)
            if include_status and any("status" in record for record in records):
                columns[StatusKey(tag_name)] = [
                    record.get("status", float("nan")) for record in records
                ]

            tag_times = [record["ts"] for record in records]
            if index is None or tag_times != times:
                times, index = tag_times, _time_index(tag_times)
            df = pd.DataFrame(columns, index=index)
            frames.append(df)
            logger.debug(f"Parsed {len(df)} data points for tag {tag_name}")

        return frames, descriptions


class SqlAggregatesResponseParser(ResponseParser):
    """Parser for SQL aggregates table responses.

    Parses SQL aggregates responses containing min, max, avg, or rng values.
    """

    def parse(
        self,
        response: object,
        tag_names: list[str],
        value_column: str,  # "min", "max", "avg", or "rng"
        max_rows: int,
        warn_missing: bool = True,
    ) -> tuple[list[pd.DataFrame], dict[str, str]]:
        """Parse SQL aggregates response (see parse_counted).

        Returns:
            Tuple of (list of DataFrames, dict of tag descriptions)
        """
        frames, descriptions, _ = self.parse_counted(
            response, tag_names, value_column, max_rows, warn_missing
        )
        return frames, descriptions

    def parse_counted(
        self,
        response: object,
        tag_names: list[str],
        value_column: str,  # "min", "max", "avg", or "rng"
        max_rows: int,
        warn_missing: bool = True,
    ) -> tuple[list[pd.DataFrame], dict[str, str], dict[str, int]]:
        """Parse SQL aggregates response, counting the records returned per tag.

        Args:
            response: SQL query response (can be dict with "data" wrapper or list of records)
            tag_names: List of tag names to extract
            value_column: Name of the value column (min, max, avg, or rng)
            max_rows: Maximum rows per tag (0 = unlimited)
            warn_missing: Log a warning for each tag without data

        Returns:
            Tuple of (list of DataFrames, dict of tag descriptions, records per tag). The
            counts include records without a value, which get no row: a tag can reach
            the row limit with fewer rows

        Raises:
            AspenSqlError: If the response does not have the expected structure
        """

        logger.debug(
            f"Parsing aggregates response for {len(tag_names)} tag(s), column {value_column}"
        )

        if isinstance(response, list) and not response:
            # An empty dict is not a "no data" response: it is checked below and raised
            logger.warning("Empty SQL aggregates response")
            return [], {}, {}

        # Handle SQL response format: {"data": [{"cols": [...], "rows": [...]}]}
        records = []
        if isinstance(response, dict):
            # A malformed response is an error, not "no data"
            if "data" not in response:
                keys = list(response.keys())
                raise AspenSqlError(f"Unexpected aggregates response: no 'data' field, keys {keys}")

            data_array = response["data"]

            if not isinstance(data_array, list):
                kind = type(data_array).__name__
                raise AspenSqlError(f"Unexpected aggregates response: 'data' is {kind}")
            if not data_array:
                logger.warning("Empty 'data' array in SQL aggregates response")
                return [], {}, {}

            # Get first result set
            result_set = data_array[0]

            if not isinstance(result_set, dict):
                kind = type(result_set).__name__
                raise AspenSqlError(f"Unexpected aggregates response: result set is {kind}")

            # Extract column definitions and row data
            cols = result_set.get("cols", [])
            rows = result_set.get("rows", [])

            logger.debug(f"Found {len(cols)} columns and {len(rows)} rows")

            if not cols or not rows:
                logger.warning("No columns or rows in SQL aggregates response")
                return [], {}, {}

            # Build column name mapping from index to name
            col_map = {}
            for col in cols:
                if isinstance(col, dict) and "i" in col and "n" in col:
                    col_map[col["i"]] = col["n"]

            # Convert rows to list of dicts
            invalid_rows = []
            for row in rows:
                if not isinstance(row, dict) or "fld" not in row:
                    invalid_rows.append(row)
                    continue

                fields = row["fld"]
                record = {}

                for field in fields:
                    if isinstance(field, dict) and "i" in field and "v" in field:
                        field_idx = field["i"]
                        field_value = field["v"]
                        if field_idx in col_map:
                            record[col_map[field_idx]] = field_value

                if record:
                    records.append(record)

            if invalid_rows:
                logger.warning(
                    f"Skipped {len(invalid_rows)} row(s) with invalid structure, "
                    f"e.g. {invalid_rows[0]}"
                )
            logger.debug(f"Extracted {len(records)} records from SQL response")

        elif isinstance(response, list):
            records = [record for record in response if isinstance(record, dict)]
            if len(records) < len(response):
                logger.warning(
                    f"Skipped {len(response) - len(records)} non-record item(s) "
                    "in SQL aggregates response"
                )
        else:
            kind = type(response).__name__
            raise AspenSqlError(f"Unexpected aggregates response type: {kind}")

        if not records:
            logger.warning("No records extracted from SQL aggregates response")
            return [], {}, {}

        # Group records by tag name
        tag_records: dict[str, list[dict]] = defaultdict(list)
        tag_descriptions: dict[str, str] = {}

        unnamed = []
        for record in records:
            # Tag name might be in different fields depending on query structure
            tag_name = record.get("name") or record.get("ip_tag_name")
            if not tag_name:
                unnamed.append(record)
                continue
            key = tag_key(tag_name)

            tag_records[key].append(record)

            # Extract description if available
            desc_field = record.get("name->ip_description") or record.get("ip_description")
            if key not in tag_descriptions and desc_field:
                tag_descriptions[key] = desc_field or ""

        if unnamed:
            logger.warning(
                f"Skipped {len(unnamed)} record(s) without a tag name field, "
                f"e.g. fields {list(unnamed[0].keys())}"
            )
        logger.debug(f"Grouped records into {len(tag_records)} tags")

        # Build DataFrame for each tag
        frames = []
        descriptions = {
            name: tag_descriptions[tag_key(name)]
            for name in tag_names
            if tag_key(name) in tag_descriptions
        }
        counts: dict[str, int] = {}
        times: list = []  # tags have the same periods and share an index
        index: pd.Index | None = None
        for tag_name in tag_names:
            records_for_tag = tag_records.get(tag_key(tag_name), [])
            counts[tag_name] = len(records_for_tag)
            if max_rows > 0:
                # The first max_rows records, as a query for this tag alone returns them
                records_for_tag = records_for_tag[:max_rows]

            if not records_for_tag:
                if warn_missing:
                    logger.warning(f"No data in SQL aggregates response for tag {tag_name}")
                continue

            # Build DataFrame from records
            timestamps = []
            values = []
            no_timestamp = 0
            no_value: list[str] = []  # field names of the first record without a value
            no_value_count = 0
            for record in records_for_tag:
                # Timestamp might be in different fields
                ts_value = _first_not_none(record, "ts", "ip_trend_time")
                if ts_value is None:
                    no_timestamp += 1
                    continue

                # Value column might have prefix
                value = _first_not_none(record, value_column, f"ip_{value_column}")
                if value is None:
                    no_value_count += 1
                    no_value = no_value or list(record.keys())
                    continue

                timestamps.append(ts_value)
                values.append(value)

            if no_timestamp:
                logger.warning(f"Skipped {no_timestamp} record(s) without timestamp for {tag_name}")
            if no_value_count:
                logger.warning(
                    f"Skipped {no_value_count} record(s) without value column '{value_column}' "
                    f"for {tag_name}, e.g. fields {no_value}"
                )

            if values:
                if index is None or timestamps != times:
                    times, index = timestamps, _time_index(timestamps)
                df = pd.DataFrame({tag_name: values}, index=index)
                frames.append(df)
                logger.debug(f"Parsed {len(df)} aggregate records for tag {tag_name}")
            else:
                logger.warning(f"No valid rows extracted for tag {tag_name}")

        logger.debug(f"Parsed {len(frames)} DataFrame(s) from aggregates response")
        return frames, descriptions, counts
