"""Checks and conversions of the arguments of read() and search()."""

from __future__ import annotations

import math
import numbers
from collections.abc import Iterator
from typing import Literal, Protocol

from .log_text import get_logger
from .query_builder import MAX_NAME_LENGTH
from .utils import tag_key

# The checks are part of read() and search(): their messages carry the name of the client
logger = get_logger("aspy21.client")


class _Names(Protocol):
    """A collection of texts: list, tuple, set, pandas Index or Series, numpy array.

    Not a string: that can only be asked for text it contains, not for any object.
    """

    def __iter__(self) -> Iterator[str]: ...

    def __contains__(self, item: object, /) -> bool: ...


# Types of arguments, for type checkers. The names are the values of the enums
TagNames = _Names | Iterator[str]
ReadTypeName = Literal["RAW", "INT", "SNAPSHOT", "MIN", "MAX", "AVG", "RNG"]
IncludeName = Literal["NONE", "STATUS", "DESCRIPTION", "ALL"]
OutputName = Literal["JSON", "DATAFRAME"]


def _whole_number(value: object) -> int | None:
    """Return value as an int if it is a whole number, else None.

    Integers (numpy integers included) and finite whole-number floats (numpy floats
    included, e.g. 600.0 from timedelta.total_seconds()) are accepted; bools are not.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real):
        number = float(value)
        if math.isfinite(number) and number.is_integer():
            return int(number)
    return None


def _coerce_interval(interval: object) -> int | None:
    """Return interval as an int; raise ValueError unless it is None or a positive whole number."""
    if interval is None:
        return None
    number = _whole_number(interval)
    if number is None or number <= 0:
        raise ValueError(f"interval must be a positive whole number (seconds), got {interval!r}")
    return number


def _coerce_max_tags(max_tags: object) -> int | None:
    """Return max_tags as an int or None; raise ValueError unless None or a whole number >= 1."""
    if max_tags is None:
        return None
    number = _whole_number(max_tags)
    if number is None or number < 1:
        raise ValueError(f"max_tags must be a whole number of at least 1, got {max_tags!r}")
    return number


def _coerce_limit(limit: object) -> int:
    """Return limit as an int; raise ValueError unless it is a whole number of at least 1."""
    number = _whole_number(limit)
    if number is None or number < 1:
        raise ValueError(f"limit must be a whole number of at least 1, got {limit!r}")
    return number


def _check_pattern(name: str, pattern: object) -> None:
    """Raise ValueError unless a search pattern is text; name is the argument to report."""
    if not isinstance(pattern, str):
        kind = type(pattern).__name__
        # ValueError, like the other argument checks (see _reject_str_tags)
        raise ValueError(f"{name} must be a string, got {kind}")  # noqa: TRY004


def _reject_str_tags(tags: object) -> None:
    """Raise ValueError for a single string, which would be read as one tag per character."""
    if isinstance(tags, str):
        # ValueError, like the other argument checks, so callers catch one exception type
        raise ValueError(  # noqa: TRY004
            f"tags must be a list of tag names, not a string; use [{tags!r}] for one tag"
        )


def _tag_list(tags: object) -> list[str]:
    """Return the tags argument of read() or invalidate_cache() as a list of plain strings.

    Any iterable of names is accepted (list, pandas Index, numpy array, generator) and is
    iterated once.

    Raises:
        ValueError: If tags is a string or not iterable, or an item is not a non-empty string
    """
    _reject_str_tags(tags)
    try:
        items = list(tags)  # type: ignore[call-overload]
    except TypeError as e:
        kind = type(tags).__name__
        raise ValueError(f"tags must be a list of tag names, got {kind}") from e
    for item in items:
        if not isinstance(item, str) or not item:
            raise ValueError(f"tags must be non-empty strings, got {item!r}")
    # str.__str__ turns subclasses such as numpy.str_ into str
    return [str.__str__(item) for item in items]


def _unique_tags(tags: list[str]) -> list[str]:
    """Return tags without repeats, in order; names differing only in case are one tag.

    The first spelling of a tag is kept.
    """
    seen: set[str] = set()
    unique = []
    for tag in tags:
        key = tag_key(tag)
        if key not in seen:
            seen.add(key)
            unique.append(tag)
    if len(unique) < len(tags):
        logger.debug(f"Repeated tags read once: {len(tags)} names, {len(unique)} tags")
    return unique


def _reject_long_names(tags: list[str]) -> None:
    """Raise ValueError for a name longer than the width that queries select names with.

    Its rows would come back under a cut name, which matches no requested tag or a wrong one.
    """
    for tag in tags:
        if len(tag) > MAX_NAME_LENGTH:
            raise ValueError(
                f"Tag names can have at most {MAX_NAME_LENGTH} characters, "
                f"got {len(tag)}: {tag[:40]!r}..."
            )


def _reject_column_clash(tags: list[str], *, status: bool, description: bool) -> None:
    """Raise ValueError if a tag's status or description column is named like another tag.

    Args:
        tags: Requested tag names, as they will name the DataFrame columns
        status: Whether the DataFrame has "<tag>_status" columns
        description: Whether the DataFrame has "<tag>_description" columns
    """
    fields = [name for name, used in (("status", status), ("description", description)) if used]
    requested = set(tags)
    for tag in tags:
        for field in fields:
            column = f"{tag}_{field}"
            if column in requested:
                raise ValueError(
                    f"The {field} column of tag {tag!r} would have the name of the requested "
                    f"tag {column!r}; use output=JSON, or read the two tags in separate calls"
                )
