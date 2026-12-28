"""Data formatter for converting DataFrames to different output formats."""

from __future__ import annotations

import logging
import math
from abc import ABC, abstractmethod
from datetime import tzinfo
from itertools import accumulate, pairwise
from typing import Any, cast

import numpy as np
import pandas as pd

from ..tag_descriptions import TagDescriptions
from ..tag_types import TagType
from ..utils import localize_server_index
from .response_parser import StatusKey, _time_index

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
    occurrences = [_occurrences(frame) for frame in frames]
    times = _integer_times([frame.index for frame in frames])
    if times is None:
        numbered = []
        for frame, occurrence in zip(frames, occurrences, strict=True):
            index = pd.MultiIndex.from_arrays(
                [frame.index, occurrence], names=[frame.index.name, "_occurrence"]
            )
            numbered.append(frame.set_axis(index, axis=0))
        merged = pd.concat(numbered, axis=1).sort_index()
        return merged.droplevel("_occurrence")

    # One sort over the rows of all frames gives each (time, occurrence) its row number, so
    # pandas only has to move the rows of each frame there
    occurrence = np.concatenate(occurrences)
    order = np.lexsort((occurrence, times))
    first = np.ones(len(order), dtype=bool)  # the first row of each (time, occurrence)
    first[1:] = (np.diff(times[order]) != 0) | (np.diff(occurrence[order]) != 0)
    numbers = np.empty(len(order), dtype=np.intp)
    numbers[order] = np.cumsum(first) - 1
    index = frames[0].index.append([frame.index for frame in frames[1:]]).take(order[first])
    all_rows = pd.RangeIndex(len(index))
    parts, begin = [], 0
    for frame in frames:
        end = begin + len(frame)
        parts.append(frame.set_axis(numbers[begin:end], axis=0).reindex(all_rows))
        begin = end
    merged = pd.concat(parts, axis=1)
    merged.index = index
    return merged


# A plain decimal: optional sign, digits with an optional fraction, or a bare fraction. No
# exponent, inf/nan spelling or thousands separator, and no leading zero before another
# digit ("007" is a code, not 7), so text tags made of digits are not turned into numbers.
# It must also have at most _MAX_DIGITS significant digits (see _too_many_digits).
_PLAIN_DECIMAL = r"[+-]?(?:(?:0|[1-9][0-9]*)(?:\.[0-9]*)?|\.[0-9]+)"

# float64 holds 15 significant decimal digits exactly: a value with more (a long batch ID,
# say) would be rounded, so it keeps its tag as text
_MAX_DIGITS = 15


def _too_many_digits(text: pd.Series) -> np.ndarray:
    """Return which plain decimals have more than _MAX_DIGITS significant digits.

    Significant digits run from the first non-zero digit to the last digit, without
    trailing zeros of a fraction ("0.00120" has 2, "1200" has 4).
    """
    digits = text.str.lstrip("+-")
    has_point = digits.str.contains(".", regex=False).fillna(False).astype(bool)
    digits = digits.where(~has_point, digits.str.rstrip("0"))
    digits = digits.str.replace(".", "", regex=False).str.lstrip("0")
    return digits.str.len().gt(_MAX_DIGITS).fillna(False).to_numpy(dtype=bool)


# IP.21 sends a run of "?" (as many as the value's width) for a value it cannot format,
# such as a bad or unavailable value: it is missing, not text
_MISSING_MARKER = r"\?+"

# It sends a run of ">" or "<" for a value of an analog tag outside the range it can show
_OUT_OF_RANGE_MARKER = r">+|<+"

# Any number: what counts for a tag known to be analog, where "007" or "1E5" is no code
_NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"

# Share of a tag's non-empty values that must parse before a text result is worth a warning
_MOSTLY_NUMERIC = 0.9


class _Parsed:
    """One text column parsed as numbers: counts for the per-tag decision and results."""

    def __init__(
        self,
        column: pd.Series,
        present: int,
        parsed: int,
        example: str | None,
        numbers: np.ndarray | None,
        stripped: np.ndarray | None,
        missing: np.ndarray | None = None,
    ):
        self.column = column
        self.present = present
        self.parsed = parsed
        self.example = example  # a present value that is not a plain decimal
        self._numbers = numbers  # float64, NaN where not a plain decimal (all parsed only)
        self._stripped = stripped  # strings stripped, other values kept (some not parsed)
        self._missing = missing  # which values are missing also if the tag is text

    def numbers(self) -> np.ndarray:
        """The values as float64, NaN where missing (only when every value parsed)."""
        return cast(np.ndarray, self._numbers)

    def stripped(self) -> pd.Series:
        """Each string stripped, other values kept, in the column's text dtype."""
        column = self.column
        if self._stripped is None:  # every value parsed: the tag is text in another frame
            values = column.astype("string").str.strip().to_numpy(dtype=object)
        else:
            values = self._stripped
        if self._missing is not None:
            values = np.where(self._missing, math.nan, values)
        dtype = column.dtype if pd.api.types.is_string_dtype(column) else object
        return pd.Series(values, index=column.index, name=column.name, dtype=dtype)


def _parse_columns(
    columns: list[pd.Series], *, analog: bool = False, history: bool = False
) -> list[_Parsed]:
    """Parse text columns as numbers, in one vectorized pass over all their values.

    Only plain decimals are numbers, unless the tags are known to be analog: then every
    number is, and in history a run of ">" or "<" is missing. Missing values of their history
    are missing also when other text keeps the tag as text.

    The columns are joined into one array, so a wide snapshot frame with thousands of
    one-row columns costs one strip and one match, not one per column.
    """
    lengths = [len(column) for column in columns]
    bounds = np.concatenate([[0], np.cumsum(lengths)]).astype(int)
    if len(columns) == 1:
        joined = columns[0].reset_index(drop=True)
    else:
        joined = pd.Series(np.concatenate([c.to_numpy(dtype=object) for c in columns]))
    text = joined.astype("string").str.strip()
    pattern = _NUMBER if analog else _PLAIN_DECIMAL
    plain = text.str.fullmatch(pattern).fillna(False).to_numpy(dtype=bool)
    if not analog:
        # Only a value longer than _MAX_DIGITS characters can have more significant digits
        long = plain & text.str.len().gt(_MAX_DIGITS).fillna(False).to_numpy(dtype=bool)
        if long.any():
            plain[long] = ~_too_many_digits(text[long])
    present = text.ne("").fillna(False).to_numpy(dtype=bool) & ~plain
    # "nan" (any case) and a run of "?" (IP.21's marker for a value it cannot format) are
    # missing, as "" and nulls are; only values that are not plain decimals need the check
    markers = (
        f"(?:{_MISSING_MARKER}|{_OUT_OF_RANGE_MARKER})" if analog and history else _MISSING_MARKER
    )
    if present.any():
        candidates = text[present]
        marker = candidates.str.lower().eq("nan") | candidates.str.fullmatch(markers)
        present[present] = ~marker.fillna(False).to_numpy(dtype=bool)
    bad = present.copy()
    present |= plain
    present_sum = np.concatenate([[0], np.cumsum(present)])
    plain_sum = np.concatenate([[0], np.cumsum(plain)])

    counts = [
        (int(present_sum[end] - present_sum[begin]), int(plain_sum[end] - plain_sum[begin]))
        for begin, end in pairwise(bounds)
    ]
    # Every match is a valid float, so astype parses them; only needed when some
    # column parsed completely
    numbers = None
    if any(n_present == n_parsed for n_present, n_parsed in counts):
        numbers = text.where(pd.Series(plain, index=text.index), "nan").astype("float64")
        numbers = numbers.to_numpy()

    stripped = None
    if any(n_present != n_parsed for n_present, n_parsed in counts):
        try:
            strings = joined.str.strip()  # NaN for values that are not strings
            stripped = strings.where(strings.notna(), joined).to_numpy(dtype=object)
        except AttributeError:  # no string values at all
            stripped = joined.to_numpy(dtype=object)

    results = []
    for column, begin, end, (n_present, n_parsed) in zip(
        columns, bounds[:-1], bounds[1:], counts, strict=True
    ):
        example = None
        if n_parsed < n_present:
            example = str(text.iloc[begin + int(np.argmax(bad[begin:end]))])
        complete = n_parsed == n_present
        results.append(
            _Parsed(
                column,
                n_present,
                n_parsed,
                example,
                numbers[begin:end] if numbers is not None and complete else None,
                stripped[begin:end] if stripped is not None and not complete else None,
                ~present[begin:end] if analog and history else None,
            )
        )
    return results


def _text_value(value: object, *, history: bool) -> object:
    """Return a value of a text or discrete tag as stripped text, NaN if it is missing.

    Nulls are missing. So are blank text, "nan" (any case) and a run of "?" as the current
    value; in history they are kept, as a blank can be a real state. A JSON number becomes
    its plain decimal text, without ".0" for a whole number.
    """
    if isinstance(value, str):
        text = value.strip()
        if history:
            return text
        return text if text.strip("?") and text.lower() != "nan" else math.nan
    if not _is_present(value):
        return math.nan
    value = _python_value(value)
    if isinstance(value, float):
        return np.format_float_positional(value, trim="-")
    return str(value)


def _text_columns(columns: list[pd.Series], *, history: bool) -> list[Any]:
    """Return columns of text or discrete tags as arrays of text, NaN where a value is missing.

    The values are converted together: a Series for each column of a wide snapshot is slow.
    """
    lists = [column.tolist() for column in columns]
    values = [_text_value(value, history=history) for column in lists for value in column]
    # The dtype pandas gives to text (object, or str since pandas 3), also without any value
    text = pd.Series(values, dtype=pd.Series([""]).dtype).array
    bounds = [0, *accumulate(map(len, lists))]
    return [text[begin:end] for begin, end in pairwise(bounds)]


def _numbers_as_inferred(
    frames: list[pd.DataFrame], holders: dict[str, list[int]]
) -> list[pd.DataFrame]:
    """Give object columns that hold only numbers the dtype pandas gives to their values.

    The parser keeps long integers in an object column, as text tags need every digit.
    """
    frames = list(frames)
    for tag, indexes in holders.items():
        for i in indexes:
            column = cast(pd.Series, frames[i][tag])
            if column.dtype == object and pd.api.types.infer_dtype(column, skipna=True) in (
                "integer",
                "mixed-integer-float",
            ):
                values = pd.Series(column.tolist(), index=column.index)
                frames[i] = _replace_columns(frames[i], {tag: values})
    return frames


def _is_number_dtype(dtype: Any) -> bool:
    return pd.api.types.is_numeric_dtype(dtype) or pd.api.types.is_bool_dtype(dtype)


def _replace_columns(frame: pd.DataFrame, new: dict[str, Any]) -> pd.DataFrame:
    """Return frame.assign(**new), built at once instead of one column at a time."""
    columns = {
        # An array takes less memory than a Series, which counts with thousands of columns
        name: new[name] if name in new else frame[name].array
        for name in frame.columns
    }
    replaced = pd.DataFrame(columns, index=frame.index)
    replaced.columns = frame.columns
    return replaced


def numeric_tag_values(
    frames: list[pd.DataFrame],
    tags: list[str],
    types: dict[str, TagType] | None = None,
    *,
    history: bool = False,
) -> list[pd.DataFrame]:
    """Return frames with numeric tags as numbers and text tags as stripped text.

    A tag of type TEXT gets text for every value (see _text_value), also when the server
    sent numbers. For a tag of type ANALOG, every number in text form counts
    as a number. In history a run of ">" or "<" is missing, and missing values are NaN also
    when other text keeps the column as text. Otherwise it follows the
    rule below, which decides alone for tags of any other or no known type.

    Decided per tag, over its value column in every frame that holds it. Values are
    stripped; "", "nan" (any case), a run of "?" ("????????", IP.21's marker for a value it
    cannot format) and nulls are missing. If every other value is a plain
    decimal (optional sign, digits, optional fraction: no exponent, inf, thousands
    separator, or leading zero before another digit such as "007"; at most 15 significant
    digits, which float64 holds exactly), the column becomes float64 with missing values
    NaN. Otherwise every string is stripped and the column
    stays text; when at least 90% of the values parsed, a warning names the tag and a
    value that did not. Columns that already have a numeric dtype (the server sent JSON
    numbers) are left as they are. Status columns (StatusKey) are never changed.

    Args:
        frames: DataFrames from the readers, one or more tags each
        tags: Requested tag names (the value columns)
        types: Known types by tag name
        history: The values are historical (RAW, INT), not current ones

    Returns:
        New frames (the given frames are not modified)
    """
    # Where each tag is, built once: history and aggregate reads have one frame per tag,
    # so scanning every frame for every tag would be quadratic in the tag count
    wanted = dict.fromkeys(tags)
    holders: dict[str, list[int]] = {}
    for i, frame in enumerate(frames):
        for name in frame.columns:
            if name in wanted:
                holders.setdefault(name, []).append(i)

    # Converted columns per frame, assigned once per frame at the end: assigning them one
    # by one copies a wide snapshot frame once per tag
    updates: list[dict[str, Any]] = [{} for _ in frames]

    types = types or {}
    texts = [
        (i, tag)
        for tag in [tag for tag in holders if types.get(tag) is TagType.TEXT]
        for i in holders.pop(tag)
    ]
    if texts:
        columns = [cast(pd.Series, frames[i][tag]) for i, tag in texts]
        for (i, tag), text in zip(texts, _text_columns(columns, history=history), strict=True):
            updates[i][tag] = text

    if history:
        frames = _numbers_as_inferred(frames, holders)

    dtypes = [dict(zip(frame.columns, frame.dtypes, strict=True)) for frame in frames]

    # Every other text column of every frame, parsed in one pass per rule
    parsed: dict[tuple[int, str], _Parsed] = {}
    for analog in (False, True):
        keys = [
            (i, tag)
            for tag, indexes in holders.items()
            if (types.get(tag) is TagType.ANALOG) == analog
            for i in indexes
            if not _is_number_dtype(dtypes[i][tag])
        ]
        if keys:
            results = _parse_columns(
                [cast(pd.Series, frames[i][tag]) for i, tag in keys],
                analog=analog,
                history=history,
            )
            parsed.update(zip(keys, results, strict=True))
            del results

    for tag, indexes in holders.items():
        mine = {i: parsed[(i, tag)] for i in indexes if (i, tag) in parsed}
        if not mine:
            continue  # numbers already

        if all(p.parsed == p.present for p in mine.values()):
            for i in indexes:
                updates[i][tag] = (
                    mine[i].numbers()
                    if i in mine
                    else cast(pd.Series, frames[i][tag]).astype("float64")
                )
            continue

        for i, result in mine.items():
            updates[i][tag] = result.stripped()
        numbers = [cast(pd.Series, frames[i][tag]) for i in indexes if i not in mine]
        already = sum(int(column.notna().sum()) for column in numbers)
        present = already + sum(p.present for p in mine.values())
        good = already + sum(p.parsed for p in mine.values())
        if good / present >= _MOSTLY_NUMERIC:
            example = next(p.example for p in mine.values() if p.example is not None)
            expected = (
                "number"
                if types.get(tag) is TagType.ANALOG
                else f"plain decimal of at most {_MAX_DIGITS} significant digits"
            )
            logger.warning(
                f"{tag}: returned as text: {good} of {present} values are numbers, but "
                f"{example!r} is not a {expected}"
            )

    parsed.clear()  # frees a Series for each column before the new frames take memory
    return [
        _replace_columns(frame, update) if update else frame
        for frame, update in zip(frames, updates, strict=True)
    ]


def _python_value(value: object) -> object:
    """Return a numpy scalar as the equivalent Python value (e.g. numpy.int64 -> int)."""
    return value.item() if isinstance(value, np.generic) else value


def _is_present(value: object) -> bool:
    """Return True for a scalar value that is not missing (NaN, None, NA, NaT)."""
    return pd.api.types.is_scalar(value) and not pd.isna(value)  # type: ignore[arg-type]


def _json_values(values: list) -> list:
    """Return column values as Python values, None where missing.

    The types nearly every value has are decided without the pandas checks, which cost far
    more per value. Anything else (NA, NaT, Decimal, numpy scalars) goes through them.
    """
    result: list[object] = []
    for value in values:
        kind = type(value)
        if kind is float:
            result.append(None if math.isnan(value) else value)
        elif kind is int or kind is str or kind is bool:
            result.append(value)
        else:
            result.append(_python_value(value) if _is_present(value) else None)
    return result


def _iso_timestamps(index: pd.Index) -> list[str]:
    """Return each index value as text: Timestamp.isoformat(), or str() without that method.

    datetime.isoformat() gives the same text as Timestamp.isoformat() and is faster, but has
    no nanoseconds. Both choose the precision per value, unlike vectorized formatting.
    """
    if isinstance(index, pd.DatetimeIndex) and not index.hasnans:
        times = cast(Any, index)  # the type stubs lack some DatetimeIndex attributes
        if not times.nanosecond.any():
            try:
                return [time.isoformat() for time in times.to_pydatetime()]
            except (ValueError, OverflowError):
                pass  # a year that datetime cannot hold
    return [time.isoformat() if hasattr(time, "isoformat") else str(time) for time in index]


def _occurrences(frame: pd.DataFrame) -> np.ndarray:
    """Number each row within its timestamp (see _merge_frames)."""
    index = frame.index
    if isinstance(index, pd.DatetimeIndex) and index.is_unique and not index.hasnans:
        return np.zeros(len(index), dtype=np.int64)
    return frame.groupby(level=0).cumcount().to_numpy()


def _integer_times(indexes: list[pd.Index]) -> np.ndarray | None:
    """Return the times of all indexes as comparable integers, None if they have none.

    The integers are comparable when all indexes share one time zone and unit. NaT has no
    place in time order, so an index holding it does not qualify.
    """
    parts = []
    kinds = set()
    for index in indexes:
        if not isinstance(index, pd.DatetimeIndex) or index.hasnans:
            return None
        kinds.add(index.dtype)  # holds the unit and the time zone
        parts.append(index.asi8)
    return np.concatenate(parts) if len(kinds) == 1 else None


def _time_order(
    indexes: list[pd.Index], occurrences: list[np.ndarray], rows: list[int], positions: list[int]
) -> list[int]:
    """Return the order of records by time, occurrence within the time, and tag position.

    Args:
        indexes: Index of each frame
        occurrences: Occurrence numbers of each frame's rows
        rows: Row of each record, counted over all frames
        positions: Tag position of each record

    Returns:
        Record numbers in sorted order; equal records keep their order
    """
    occurrence = np.concatenate(occurrences)
    times = _integer_times(indexes)
    if times is not None:
        row = np.array(rows, dtype=np.int64)
        return np.lexsort((np.array(positions), occurrence[row], times[row])).tolist()

    # Far slower, but compares any kind of index value
    values = [value for index in indexes for value in index]
    numbers = occurrence.tolist()
    keys = [
        (values[row], numbers[row], position) for row, position in zip(rows, positions, strict=True)
    ]
    return sorted(range(len(keys)), key=keys.__getitem__)


def empty_result(server_tz: str | tzinfo | None) -> pd.DataFrame:
    """Return a DataFrame without data, with a time index like that of any other result."""
    index = _time_index(["2025-01-01T00:00:00.000000Z"])[:0]  # pandas picks the unit
    return localize_server_index(pd.DataFrame(index=index), server_tz)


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
        out = df.copy()

        # Status columns get their public names here. read() makes sure that none equals
        # the name of another requested tag
        with_status = {col.tag for col in df.columns if isinstance(col, StatusKey)}
        if with_status:
            out.columns = [
                f"{col.tag}_status" if isinstance(col, StatusKey) else col for col in df.columns
            ]
        if out.empty:
            return out

        # Add description columns if requested, all at once: inserting them one by one costs
        # more with every column the frame already has
        if self.with_description:
            existing = set(out.columns)
            descriptions: dict[str, object] = {}
            for tag in tags:
                if tag in existing or tag in descriptions:
                    desc_col = f"{tag}_description"
                    description_value = tag_descriptions.get(tag) or pd.NA
                    if desc_col in existing:
                        out[desc_col] = description_value
                    else:
                        descriptions[desc_col] = description_value
            if descriptions:
                attrs = out.attrs
                added = pd.DataFrame(descriptions, index=out.index)
                added.columns.name = out.columns.name
                out = pd.concat([out, added], axis=1)
                out.attrs = attrs
            # Preserve metadata
            out.attrs["tag_descriptions"] = TagDescriptions(tag_descriptions)

        # Reorder columns: tag -> description -> status (for each tag in order)
        if self.include_status or self.with_description:
            ordered_cols: list[str] = []
            available = set(out.columns)
            for tag in tags:
                if tag in available:
                    ordered_cols.append(tag)
                    if self.with_description:
                        desc_col = f"{tag}_description"
                        if desc_col in available:
                            ordered_cols.append(desc_col)
                    if self.include_status and tag in with_status:
                        ordered_cols.append(f"{tag}_status")

            # Add any remaining columns not explicitly ordered
            ordered = set(ordered_cols)
            remaining_cols = [col for col in out.columns if col not in ordered]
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
        places: dict[object, list[int]] = {}  # where each name is in tags
        for place, tag in enumerate(tags):
            places.setdefault(tag, []).append(place)
        records: list[dict] = []
        # Row (counted over all frames) and tag position of each record, to sort by. Kept as
        # lists: numpy work per tag would slow down a snapshot with thousands of columns
        rows: list[int] = []
        positions: list[int] = []
        first_row = 0
        index: pd.Index | None = None
        timestamps: list[str] = []
        for frame in frames:
            if frame.index is not index:  # tags with the same times can share an index
                index = frame.index
                timestamps = _iso_timestamps(index)
            frame_rows = range(first_row, first_row + len(frame))
            first_row += len(frame)
            columns = set(frame.columns)
            present = sorted(place for name in columns for place in places.get(name, ()))
            for tag in [tags[place] for place in present]:
                values = _json_values(frame[tag].tolist())
                status_col = StatusKey(tag)
                statuses = (
                    _json_values(frame[status_col].tolist())
                    if self.include_status and status_col in columns
                    else [None] * len(values)
                )
                description = tag_descriptions.get(tag, "")
                before = len(records)
                for row, timestamp, value, status in zip(
                    frame_rows, timestamps, values, statuses, strict=True
                ):
                    # A missing value has no record, unless status is requested and the
                    # point has one (often the bad-quality code): then value is None
                    if value is None and status is None:
                        continue

                    record: dict[str, object] = {
                        "timestamp": timestamp,
                        "tag": tag,
                        "value": value,
                    }
                    if self.with_description:
                        record["description"] = description
                    if status is not None:
                        record["status"] = status
                    records.append(record)
                    rows.append(row)
                positions += [tag_position[tag]] * (len(records) - before)

        json_data: list[dict] = []
        if records:
            # Several values of a tag at one timestamp keep their order (see _merge_frames)
            order = _time_order(
                [frame.index for frame in frames],
                [_occurrences(frame) for frame in frames],
                rows,
                positions,
            )
            json_data = [records[number] for number in order]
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
        server_timezone: str | tzinfo | None = None,
    ) -> pd.DataFrame | list[dict]:
        """Format frames into final output (DataFrame or JSON list).

        Args:
            frames: List of DataFrames from readers
            tags: List of requested tag names
            tag_descriptions: Dictionary of tag descriptions
            as_df: Return as DataFrame if True, JSON list if False
            include_status: Whether status columns are included
            with_description: Whether descriptions should be included
            server_timezone: Time zone of an empty DataFrame; the frames have theirs already

        Returns:
            Formatted output as DataFrame or list of dictionaries
        """
        # Handle empty frames case
        if not frames:
            logger.warning("No data returned from API")
            if not as_df:
                return []
            return empty_result(server_timezone)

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
