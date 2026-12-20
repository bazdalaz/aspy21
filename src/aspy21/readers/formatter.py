"""Data formatter for converting DataFrames to different output formats."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import cast

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


def _merge_frames(frames: list[pd.DataFrame]) -> pd.DataFrame:
    """Merge per-tag frames on their time index, keeping every row.

    Raw history can hold several values for one tag at the same timestamp. Each frame's
    rows are numbered within their timestamp, so the n-th value of one tag at a time is
    aligned with the n-th value of the others and no value is repeated or dropped.

    Args:
        frames: DataFrames indexed by time, one or more tags each

    Returns:
        A DataFrame sorted by time, with one row per timestamp and occurrence
    """
    numbered = []
    for frame in frames:
        occurrence = frame.groupby(level=0).cumcount().to_numpy()
        index = pd.MultiIndex.from_arrays(
            [frame.index, occurrence], names=[frame.index.name, "_occurrence"]
        )
        numbered.append(frame.set_axis(index, axis=0))

    merged = pd.concat(numbered, axis=1).sort_index()
    return merged.droplevel("_occurrence")


def _parse_numbers(values: pd.Series) -> pd.Series | None:
    """Return a text column as float64 if every non-empty value is a number, else None.

    Values are stripped first (IP.21 pads numbers, e.g. "    52.8"). Empty strings and
    nulls become NaN. Vectorized: one astype, strip and to_numeric for the whole column.
    """
    text = values.astype("string").str.strip()
    present = text.ne("").fillna(False).astype(bool)
    numbers = cast(pd.Series, pd.to_numeric(text.where(present), errors="coerce"))
    if int(numbers.notna().sum()) != int(present.sum()):
        return None
    return numbers.astype("float64")


def _strip_text(values: pd.Series) -> pd.Series:
    """Return a text column with each string stripped; non-string values are kept."""
    try:
        stripped = values.str.strip()
    except AttributeError:  # no string values at all
        return values
    return stripped.where(stripped.notna(), values)


def numeric_tag_values(frames: list[pd.DataFrame], tags: list[str]) -> list[pd.DataFrame]:
    """Return frames with numeric tags as numbers and text tags as stripped text.

    Decided per tag, over its value column in every frame that holds it: if every
    non-empty value parses as a number, the column becomes float64 (empty values NaN);
    otherwise every string is stripped and the column stays text. Columns that already
    have a numeric dtype (the server sent JSON numbers) are left as they are. Status and
    description columns are never changed.

    Args:
        frames: DataFrames from the readers, one or more tags each
        tags: Requested tag names (the value columns)

    Returns:
        New frames (the given frames are not modified)
    """
    frames = list(frames)
    for tag in tags:
        holders = [i for i, frame in enumerate(frames) if tag in frame.columns]
        columns = [cast(pd.Series, frames[i][tag]) for i in holders]
        if not columns or all(
            pd.api.types.is_numeric_dtype(column) or pd.api.types.is_bool_dtype(column)
            for column in columns
        ):
            continue

        parsed = [
            column
            if pd.api.types.is_numeric_dtype(column) or pd.api.types.is_bool_dtype(column)
            else _parse_numbers(column)
            for column in columns
        ]
        if all(column is not None for column in parsed):
            converted = [column.astype("float64") for column in parsed if column is not None]
        else:
            converted = [_strip_text(column) for column in columns]

        for i, column in zip(holders, converted, strict=True):
            frame = frames[i].copy(deep=False)
            frame[tag] = column
            frames[i] = frame
    return frames


def _python_value(value: object) -> object:
    """Return a numpy scalar as the equivalent Python value (e.g. numpy.int64 -> int)."""
    return value.item() if isinstance(value, np.generic) else value


def _is_present(value: object) -> bool:
    """Return True for a scalar value that is not missing (NaN, None, NA, NaT)."""
    return pd.api.types.is_scalar(value) and not pd.isna(value)  # type: ignore[arg-type]


class OutputFormatter(ABC):
    """Abstract base class for output formatting strategies.

    Each formatter implements a specific strategy for formatting data
    (e.g., DataFrame, JSON) with various options (status, description).
    """

    def __init__(self, include_status: bool, with_description: bool):
        """Initialize formatter with configuration options.

        Args:
            include_status: Whether to include status information
            with_description: Whether to include tag descriptions
        """
        self.include_status = include_status
        self.with_description = with_description

    @abstractmethod
    def format(
        self,
        df: pd.DataFrame,
        tags: list[str],
        tag_descriptions: dict[str, str],
    ) -> pd.DataFrame | list[dict]:
        """Format the merged DataFrame into the desired output format.

        Args:
            df: Merged DataFrame with all tag data
            tags: List of requested tag names
            tag_descriptions: Dictionary of tag descriptions

        Returns:
            Formatted output (DataFrame or list of dictionaries)
        """


class DataFrameFormatter(OutputFormatter):
    """Formatter strategy for DataFrame output.

    Handles column ordering, description columns, and metadata preservation.
    """

    def format(
        self,
        df: pd.DataFrame,
        tags: list[str],
        tag_descriptions: dict[str, str],
    ) -> pd.DataFrame:
        """Format merged DataFrame with proper column ordering and descriptions.

        Args:
            df: Merged DataFrame with all tag data
            tags: List of requested tag names
            tag_descriptions: Dictionary of tag descriptions

        Returns:
            Formatted DataFrame
        """
        if df.empty:
            return df

        out = df.copy()

        # Add description columns if requested
        if self.with_description:
            for tag in tags:
                if tag in out.columns:
                    desc_col = f"{tag}_description"
                    description_value = tag_descriptions.get(tag)
                    if description_value:
                        out[desc_col] = description_value
                    else:
                        out[desc_col] = pd.NA
            # Preserve metadata
            out.attrs["tag_descriptions"] = tag_descriptions

        # Reorder columns: tag -> description -> status (for each tag in order)
        if self.include_status or self.with_description:
            ordered_cols: list[str] = []
            for tag in tags:
                if tag in out.columns:
                    ordered_cols.append(tag)
                    if self.with_description:
                        desc_col = f"{tag}_description"
                        if desc_col in out.columns:
                            ordered_cols.append(desc_col)
                    if self.include_status:
                        status_col = f"{tag}_status"
                        if status_col in out.columns:
                            ordered_cols.append(status_col)

            # Add any remaining columns not explicitly ordered
            remaining_cols = [col for col in out.columns if col not in ordered_cols]
            if ordered_cols:
                out = out.loc[:, ordered_cols + remaining_cols]

        return out


class JsonFormatter(OutputFormatter):
    """Formatter strategy for JSON list output.

    Converts DataFrames to a list of dictionaries with one record per tag per timestamp.
    """

    def format(
        self,
        df: pd.DataFrame,
        tags: list[str],
        tag_descriptions: dict[str, str],
    ) -> list[dict]:
        """Convert DataFrame to JSON list format.

        Args:
            df: DataFrame with tag data
            tags: List of requested tag names
            tag_descriptions: Dictionary of tag descriptions

        Returns:
            List of dictionaries with timestamp, tag, value, and optional fields
        """
        return self.format_frames([df], tags, tag_descriptions)

    def format_frames(
        self,
        frames: list[pd.DataFrame],
        tags: list[str],
        tag_descriptions: dict[str, str],
    ) -> list[dict]:
        """Convert the readers' frames to JSON list format, sorted by time.

        Records are built from each frame before merging: in a merged DataFrame, a tag
        column with gaps holds floats, which would turn integer values into 1.0.

        Args:
            frames: DataFrames indexed by time, one or more tags each
            tags: List of requested tag names (sets the order within a timestamp)
            tag_descriptions: Dictionary of tag descriptions

        Returns:
            List of dictionaries with timestamp, tag, value, and optional fields, in the
            row order of the merged DataFrame
        """
        tag_position = {tag: position for position, tag in enumerate(tags)}
        keyed: list[tuple[tuple, dict]] = []
        for frame in frames:
            # Several values of a tag at one timestamp keep their order (see _merge_frames)
            occurrences = frame.groupby(level=0).cumcount().tolist()
            for tag in tags:
                if tag not in frame.columns:
                    continue
                status_col = f"{tag}_status"
                statuses = (
                    frame[status_col].tolist()
                    if self.include_status and status_col in frame.columns
                    else None
                )
                for position, (idx, value) in enumerate(
                    zip(frame.index, frame[tag].tolist(), strict=True)
                ):
                    if not _is_present(value):
                        continue

                    record: dict[str, object] = {
                        # idx is pandas Timestamp, which has isoformat method
                        "timestamp": idx.isoformat() if hasattr(idx, "isoformat") else str(idx),
                        "tag": tag,
                        "value": _python_value(value),
                    }

                    # Add optional fields based on configuration
                    if self.with_description:
                        record["description"] = tag_descriptions.get(tag, "")

                    if statuses is not None and _is_present(statuses[position]):
                        record["status"] = _python_value(statuses[position])

                    key = (idx, occurrences[position], tag_position[tag])
                    keyed.append((key, record))

        keyed.sort(key=lambda item: item[0])
        json_data = [record for _, record in keyed]
        logger.debug(f"Converted to {len(json_data)} JSON records")
        return json_data


class DataFormatter:
    """Formats reader output into final user-facing format.

    Acts as a context that selects and uses the appropriate formatting strategy
    based on the desired output format (DataFrame or JSON).
    """

    @staticmethod
    def format_output(
        frames: list[pd.DataFrame],
        tags: list[str],
        tag_descriptions: dict[str, str],
        as_df: bool,
        include_status: bool,
        with_description: bool,
    ) -> pd.DataFrame | list[dict]:
        """Format frames into final output (DataFrame or JSON list).

        Args:
            frames: List of DataFrames from readers
            tags: List of requested tag names
            tag_descriptions: Dictionary of tag descriptions
            as_df: Return as DataFrame if True, JSON list if False
            include_status: Whether status columns are included
            with_description: Whether descriptions should be included

        Returns:
            Formatted output as DataFrame or list of dictionaries
        """
        # Handle empty frames case
        if not frames:
            logger.warning("No data returned from API")
            if not as_df:
                return []
            return pd.DataFrame()

        # Select appropriate formatting strategy
        result: pd.DataFrame | list[dict]
        if as_df:
            formatter = DataFrameFormatter(
                include_status=include_status,
                with_description=with_description,
            )
            result = formatter.format(_merge_frames(frames), tags, tag_descriptions)
        else:
            # JSON records come from the unmerged frames, so each tag keeps its own type
            result = JsonFormatter(
                include_status=include_status,
                with_description=with_description,
            ).format_frames(frames, tags, tag_descriptions)

        # Log success information
        if as_df and isinstance(result, pd.DataFrame):
            logger.info(
                f"Successfully retrieved {len(result)} rows for {len(result.columns)} column(s)"
            )
        elif isinstance(result, list):
            logger.info(f"Successfully retrieved {len(result)} JSON records")

        return result
