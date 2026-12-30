"""Utility functions for the Aspen client."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from itertools import islice
from typing import Any, Literal, TypeVar, cast
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from pandas.api.typing import NaTType

from .auth import _object_token

T = TypeVar("T")

# A start or end, for type checkers. NaT itself raises ValueError, but to pandas the type of
# pd.Timestamp("2025-01-31") is Timestamp | NaTType
TimeValue = str | date | NaTType


def chunked(iterable: Iterable[T], size: int) -> Iterable[list[T]]:
    """Split an iterable into chunks of specified size.

    Args:
        iterable: The input iterable to be chunked
        size: Maximum size of each chunk

    Yields:
        Lists of items, each containing up to 'size' elements
    """
    it = iter(iterable)
    while True:
        batch = list(islice(it, size))
        if not batch:
            return
        yield batch


def tag_key(name: object) -> str:
    """Return the key that tells whether two tag names refer to the same tag.

    IP.21 tag names are case-insensitive: a query for 'tag1.pv' returns rows named
    'TAG1.PV'. Used to match response rows and cached reads to requested tag names.
    """
    return str(name).upper()


# IP.21 interprets query timestamps as the server's local wall-clock time, and the REST API
# returns local wall-clock times labelled "Z" (UTC). These helpers keep everything in server
# local time; server_tz attaches the real zone when the caller knows it.


def check_timezone(server_tz: str | tzinfo | None) -> None:
    """Raise ValueError if server_tz is not a time zone that pandas can use in a read."""
    if server_tz is None:
        return
    try:
        # As localize_server_index() does. Depending on its version, pandas takes zones of
        # dateutil.tz.gettz() for a single time but not for an index. The index comes first:
        # with such a zone, pandas 2 prints an ignored error in Timestamp.now()
        pd.DatetimeIndex(["2025-01-01"]).tz_localize(server_tz)
        pd.Timestamp.now(tz=server_tz)
    except Exception as e:
        raise ValueError(
            f"Invalid server_timezone: {server_tz!r}. Use a zone name such as "
            '"Europe/Berlin", a zoneinfo.ZoneInfo or a datetime.timezone'
        ) from e


def timezone_identity(server_tz: str | tzinfo | None) -> str | None:
    """Return a text that is the same only for time zones with the same rules, for cache keys.

    A name alone does not tell: two fixed offsets can have the same one.
    """
    if server_tz is None:
        return None
    if isinstance(server_tz, str):
        return f"name:{server_tz}"
    if type(server_tz) is ZoneInfo and server_tz.key:
        return f"name:{server_tz.key}"
    if server_tz is UTC:
        return "name:UTC"
    if type(server_tz) is timezone:
        return repr(server_tz)  # name and offset
    # The text of other classes may leave out a part, such as the offset in dateutil's tzrange
    return f"{server_tz!r} {_object_token(server_tz)}"


# Queries carry two digits of the year (see sql_timestamp()). A live IP.21 server took 00 to 35 as
# 2000 to 2035 and 36 to 99 as 1936 to 1999, and it rejects or misreads four digits. A year
# outside this window would be read as another century
FIRST_YEAR = 1936
LAST_YEAR = 2035


def check_year(time: pd.Timestamp, name: str, *, margin: int = 0) -> None:
    """Raise ValueError if queries cannot carry the year of a time.

    Args:
        time: The time
        name: Name of the argument, for the message
        margin: Years allowed on both sides, for a time that is not in server time yet
    """
    if FIRST_YEAR - margin <= time.year <= LAST_YEAR + margin:
        return
    hint = "; leave out end to read up to now" if name == "end" and time.year > LAST_YEAR else ""
    raise ValueError(
        f"{name} must be in the years {FIRST_YEAR} to {LAST_YEAR} in server time, "
        f"got {time.isoformat()}{hint}"
    )


# A date, alone or with a time after "T" or a space, and an offset. datetime.fromisoformat()
# checks the rest; alone it would take any character between date and time, read
# "2025-01-02-05:00" as 5 o'clock, and drop the fraction of a minute or hour in "08:30.5"
_ISO_TIME = re.compile(
    r"(?:\d{4}-\d\d-\d\d|\d{8})"
    r"(?:[Tt ]\d\d(?::?\d\d(?::?\d\d(?:[.,]\d+)?)?)?"
    r"(?: ?(?:[Zz]|[+-]\d\d(?::?\d\d(?::?\d\d)?)?))?)?"
)


def parse_time(value: object, name: str = "time") -> pd.Timestamp:
    """Return a time argument as a Timestamp, in UTC if the value has an offset, else naive.

    Fractions of a second are cut off, as IP.21 takes whole seconds. This is done here, before
    anything uses the time, so the query, the period of an aggregate and the cache key agree.

    The only place that decides which times the client accepts: ISO 8601 text with a whole
    date (a time and an offset are optional), datetime, pandas Timestamp, date (its midnight)
    and numpy datetime64. pandas would also read "03.04.2025" as 4 March, a number as
    nanoseconds since 1970, and drop a zone abbreviation, depending on its version.

    Args:
        value: The argument
        name: Its name, for the message of the error

    Raises:
        ValueError: If value is anything else, or its year is far outside the ones that
            queries can carry (see check_year())
    """
    time = None
    if isinstance(value, str):
        text = value.strip()
        if _ISO_TIME.fullmatch(text):
            with suppress(ValueError):  # such as month 13; reported below
                time = pd.Timestamp(datetime.fromisoformat(text.replace("z", "Z")))
    elif isinstance(value, (date, np.datetime64)):
        time = pd.Timestamp(value)
    if isinstance(time, pd.Timestamp):  # not NaT
        # Far years first: pandas cannot convert some of them
        check_year(time, name, margin=1)
        if time.tzinfo is not None:
            # pandas cannot calculate in every zone, such as one of dateutil.tz.gettz()
            time = time.tz_convert("UTC")
        if time.microsecond or time.nanosecond:
            time = time.replace(microsecond=0, nanosecond=0)
        return time
    raise ValueError(
        f'{name} must be ISO 8601 text such as "2025-01-31 08:00:00" or '
        f'"2025-01-31T08:00:00+01:00", or a datetime, got {value!r}'
    )


def _change_between(
    early: pd.Timestamp, late: pd.Timestamp, changed: Callable[[pd.Timestamp], bool]
) -> pd.Timestamp:
    """Return the first second after early at which changed() is true, as it is at late.

    A clock change is searched to the second: not every zone changes its clocks at a full
    hour or by one, and pandas' nonexistent="shift_forward" is wrong for the others.
    """
    seconds = int((late - early).total_seconds())
    before = 0
    while seconds - before > 1:
        middle = (before + seconds) // 2
        if changed(early + timedelta(seconds=middle)):
            seconds = middle
        else:
            before = middle
    return early + timedelta(seconds=seconds)


def _after_skipped_hour(time: pd.Timestamp, server_tz: str | tzinfo) -> pd.Timestamp:
    """Return a naive server time, moved to the end of the gap if clocks skipped it.

    IP.21 reads a time in the skipped spring hour one hour too early (seen on a live server):
    01:00 to 02:00 returned nothing, and 02:00 to 02:59 the values from 01:00 to 02:00.
    """
    if time.tz_localize(server_tz, ambiguous=True, nonexistent="NaT") is not pd.NaT:
        return time
    # The change is near: zones are at most 14 hours from UTC, and no gap is longer than a day
    near = time.tz_localize("UTC")
    end = _change_between(
        near - timedelta(hours=38),
        near + timedelta(hours=38),
        lambda instant: instant.tz_convert(server_tz).replace(tzinfo=None) >= time,
    )
    return end.tz_convert(server_tz).replace(tzinfo=None)


def repeated_hour(
    time: pd.Timestamp, server_tz: str | tzinfo | None
) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """Return start and end of the hour that clocks went through twice, if time is in it.

    Args:
        time: Naive server time, not one that clocks skipped
        server_tz: Server time zone; None if it is not known, and with it no clock change

    Returns:
        Naive server times; the end is the first time that is not repeated
    """
    if server_tz is None:
        return None
    first = time.tz_localize(server_tz, ambiguous=True)
    second = time.tz_localize(server_tz, ambiguous=False)
    if first == second:
        return None
    change = _change_between(first, second, lambda t: t.utcoffset() != first.utcoffset())
    start = change.replace(tzinfo=None)
    return start, start + (second - first)


def check_bound(value: TimeValue, server_tz: str | tzinfo | None, name: str) -> None:
    """Raise ValueError for a timezone-aware bound of a read in the repeated autumn hour.

    A query has wall-clock times only, and IP.21 takes one that occurs twice as the first of
    the two (seen on a live server), so a query cannot mean the second. A naive value is sent
    as it is and means the first.
    """
    if server_tz is None or parse_time(value, name).tzinfo is None:
        return
    time = to_server_time(value, server_tz, name)
    repeated = repeated_hour(time, server_tz)
    if repeated is not None:
        start, end = repeated
        raise ValueError(
            f"{name} is {time} in server time, which occurs twice: clocks go back, and "
            f"{start} to {end} is repeated. A query can only mean the first of the two; "
            f"start before {start} or end at {end} or later"
        )


def server_time_given(
    value: TimeValue, server_tz: str | tzinfo | None, name: str = "time"
) -> pd.Timestamp:
    """Return the server time that a time argument names, also if clocks skipped it.

    Naive values are taken as server local time already. Aware values are converted to
    server_tz, or to this machine's local zone when server_tz is None.

    Args:
        value: Time as parse_time() accepts it
        server_tz: Server time zone, or None to assume this machine's zone
        name: Name of the argument, for the messages of errors

    Returns:
        Naive pandas Timestamp in server local time, in whole seconds

    Raises:
        ValueError: If value is not a time (see parse_time()), or not in the years that
            queries can carry (see check_year())
    """
    dt = parse_time(value, name)
    if dt.tzinfo is not None:
        if server_tz is None:
            # This machine's UTC offset at that instant (DST-aware)
            server_tz = dt.to_pydatetime().astimezone().tzinfo
        dt = dt.tz_convert(server_tz).replace(tzinfo=None)
    check_year(dt, name)
    return dt


def to_server_time(
    value: TimeValue, server_tz: str | tzinfo | None, name: str = "time"
) -> pd.Timestamp:
    """Return the server time to send for a time argument (see server_time_given()).

    With server_tz, a naive value that clocks skipped becomes the first time after the gap.
    """
    dt = server_time_given(value, server_tz, name)
    return dt if server_tz is None else _after_skipped_hour(dt, server_tz)


def longest_range(
    start: pd.Timestamp, end: pd.Timestamp, server_tz: str | tzinfo | None
) -> pd.Timedelta:
    """Return the longest time that a range can be said to cover around a clock change.

    On the clock, a day has 24 hours also when an hour is skipped or repeated, but not if it
    begins with the skipped hour, as in Santiago; 24 hours of real time are 23 or 25 on the
    clock. A caller who steps through days or hours may mean either.

    Args:
        start: Naive server time that clocks did not skip
        end: Naive server time that clocks did not skip, not before start
        server_tz: Server time zone; without it only the clock counts
    """
    if server_tz is None:
        return end - start
    first = start.tz_localize(server_tz, ambiguous=True)
    last = end.tz_localize(server_tz, ambiguous=True)
    second = timedelta(seconds=1)
    # The begin of the gap if clocks skipped the time before start, else start itself
    before_gap = (first - second).replace(tzinfo=None) + second
    return max(end - start, end - before_gap, last - first)


def current_time(server_tz: str | tzinfo | None) -> pd.Timestamp:
    """Return the current time in server_tz, or the naive time of this machine without it."""
    return pd.Timestamp.now(tz=server_tz)


def server_now(server_tz: str | tzinfo | None) -> pd.Timestamp:
    """Return the current time as naive server-local wall-clock time, as queries use it."""
    return current_time(server_tz).replace(tzinfo=None)


# pandas 2 localizes to a ZoneInfo one time after another
_SLOW_ZONEINFO = int(pd.__version__.split(".")[0]) < 3

# Number of times from which it is worth looking for quarter hours with many of them
_MANY_TIMES = 1000


def _localize_by_quarter(index: pd.DatetimeIndex, zone: ZoneInfo) -> pd.DatetimeIndex | None:
    """Return naive server times in their zone, asking it only once for each quarter hour.

    None if there are few times for each quarter hour, or if clocks change in one of them.
    """
    if len(index) < _MANY_TIMES or index.hasnans:
        return None
    codes, quarters = cast(Any, index).floor("15min").factorize()
    count = len(quarters)
    if count * 8 > len(index):
        return None
    edges = pd.DatetimeIndex(quarters.append(quarters + pd.Timedelta(seconds=899)))
    try:
        aware = edges.tz_localize(zone, ambiguous="raise", nonexistent="raise")
    except Exception:  # noqa: BLE001 - a repeated or skipped time; pandas 2 raises pytz errors
        return None
    offsets = edges - aware.tz_convert(None)
    if not offsets[:count].equals(offsets[count:]):
        return None
    utc = (index - offsets[:count].take(codes)).tz_localize("UTC")
    return utc.tz_convert(zone).rename(index.name)


def _localize(
    index: pd.DatetimeIndex, server_tz: str | tzinfo, ambiguous: np.ndarray | Literal["raise"]
) -> pd.DatetimeIndex:
    """Return naive server times in their zone; skipped times become the end of the gap."""
    if _SLOW_ZONEINFO and isinstance(server_tz, ZoneInfo):
        result = _localize_by_quarter(index, server_tz)
        if result is not None:
            return result
    return index.tz_localize(server_tz, ambiguous=ambiguous, nonexistent="shift_forward")


def _first_pass(
    index: pd.DatetimeIndex,
    server_tz: str | tzinfo,
    *,
    repeats: bool,
    until: pd.Timestamp | None,
) -> tuple[np.ndarray, bool]:
    """Tell which times of a tag are in the first pass of a repeated autumn hour.

    The times are in the order IP.21 returns them, oldest first. For each clock change, the
    second pass begins where the time steps back, else at the first time that is equal to
    the one before (hourly values: 02:00, 02:00). Without a step back, all are in the first
    pass if the last one would be after the end of the range in the second. Without any sign,
    all are taken as the second pass (standard time).

    Args:
        index: Naive server times of one tag
        server_tz: Server time zone
        repeats: Whether a tag can have two values at one time, as in RAW reads
        until: End of the range, timezone-aware, or None if it is not known

    Returns:
        True for each time in a first pass, and whether any offset is a guess: no step tells
        the passes apart, there is more than one step back, or two equal times may as well
        be two values at one time
    """
    size = len(index)
    first = _localize(index, server_tz, np.ones(size, bool))
    second = _localize(index, server_tz, np.zeros(size, bool))
    after_end = np.zeros(size, bool) if until is None else np.asarray(second > until)
    length = second.asi8 - first.asi8  # of the repeated hour, 0 for a time that occurs once
    repeated = np.flatnonzero(length)
    in_first = np.zeros(size, dtype=bool)
    guessed = False
    # Times of one clock change are less than its length apart
    steps = np.diff(index.asi8[repeated])
    changes = np.flatnonzero(np.abs(steps) >= length[repeated][1:]) + 1
    for rows in np.split(repeated, changes):
        step = np.diff(index.asi8[rows])
        back, equal = np.flatnonzero(step < 0), np.flatnonzero(step == 0)
        if len(back):
            in_first[rows[: back[0] + 1]] = True
            guessed |= len(back) > 1
        elif after_end[rows[-1]] and (repeats or not len(equal)):
            in_first[rows] = True
        elif len(equal):
            in_first[rows[: equal[0] + 1]] = True
            guessed |= repeats or len(equal) > 1
        else:
            guessed = True
    return in_first, guessed


def localize_server_index(
    df: pd.DataFrame,
    server_tz: str | tzinfo | None,
    *,
    repeats: bool = True,
    guessed: list[str] | None = None,
    until: pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Set the time index of a tag's DataFrame to server local time.

    The "Z" the server attaches is dropped without shifting the wall-clock time. With
    server_tz, the index is then localized to that zone. Times that occur twice when clocks
    go back are told apart by their order (see _first_pass()).

    Args:
        df: DataFrame of one tag with a DatetimeIndex parsed from server timestamps, in the
            order of the response
        server_tz: Server time zone, or None to keep naive local times
        repeats: Whether the tag can have two values at one time, as in RAW reads
        guessed: Gets the name of the tag (the first column) if an offset is a guess
        until: End of the range, timezone-aware: it can tell the two times apart as well

    Returns:
        The DataFrame with its index adjusted
    """
    return localize_server_indexes([df], server_tz, repeats=repeats, guessed=guessed, until=until)[
        0
    ]


def localize_server_indexes(
    frames: list[pd.DataFrame],
    server_tz: str | tzinfo | None,
    *,
    repeats: bool = True,
    guessed: list[str] | None = None,
    until: pd.Timestamp | None = None,
) -> list[pd.DataFrame]:
    """Do localize_server_index() for the frame of each tag, once for tags that share an index."""
    index: pd.Index | None = None
    local, guess = cast(pd.DatetimeIndex, None), False
    result = []
    for frame in frames:
        if isinstance(frame.index, pd.DatetimeIndex):
            if frame.index is not index:
                index = frame.index
                local, guess = _server_time_index(index, server_tz, repeats, until)
            frame = frame.set_axis(local, axis=0)
            if guess and guessed is not None:
                guessed.append(str(frame.columns[0]))
        result.append(frame)
    return result


def _server_time_index(
    index: pd.DatetimeIndex,
    server_tz: str | tzinfo | None,
    repeats: bool,
    until: pd.Timestamp | None,
) -> tuple[pd.DatetimeIndex, bool]:
    """Return the times of a tag in server local time, and whether any offset is a guess."""
    guess = False
    if index.tz is not None:
        index = index.tz_localize(None)
    if server_tz is not None:
        try:
            index = _localize(index, server_tz, "raise")
        except Exception:  # noqa: BLE001 - pandas 2 raises pytz errors, not ValueError
            # Times that occur twice; the zone was validated by check_timezone, so any other
            # error is raised again by the calls below
            in_first, guess = _first_pass(index, server_tz, repeats=repeats, until=until)
            index = _localize(index, server_tz, in_first)
    return index, guess
