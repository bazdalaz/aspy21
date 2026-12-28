"""Base reader interface for Aspen data reading strategies."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

import pandas as pd

from ..errors import AspenSqlError
from ..retry import send
from ..utils import tag_key

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import tzinfo

    import httpx

    from ..models import ReaderType

# How many tags the row limit warning names
_NAMED_TAGS = 3

# What a reader's parse step returns: frames, tag descriptions, and the number of records
# the server returned per requested tag (before rows without a value are skipped)
ParsedRead = tuple[list[pd.DataFrame], dict[str, str], dict[str, int]]


def _row_count(response: object) -> int:
    """Count the rows of a SQL response in the "Record" or "Original" format."""
    if isinstance(response, list):
        return len(response)
    if isinstance(response, dict):
        data = response.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            rows = data[0].get("rows")
            if isinstance(rows, list):
                return len(rows)
    return 0


def _record_names(response: object) -> list[object]:
    """Return the tag name of each record of a "Record" or "Original" format response."""
    if isinstance(response, list):
        return [record.get("name") if isinstance(record, dict) else None for record in response]
    if isinstance(response, dict):
        data = response.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            cols = data[0].get("cols") or []
            index = next(
                (
                    col.get("i")
                    for col in cols
                    if isinstance(col, dict) and col.get("n") in ("name", "ip_tag_name")
                ),
                None,
            )
            names: list[object] = []
            for row in data[0].get("rows") or []:
                fields = row.get("fld") if isinstance(row, dict) else None
                name = None
                for field in fields if isinstance(fields, list) else []:
                    if isinstance(field, dict) and field.get("i") == index:
                        name = field.get("v")
                        break
                names.append(name)
            return names
    return []


def _tags_in_result_order(names: list[object], tags: list[str]) -> list[int] | None:
    """Return the positions in tags of the tags in a result, in the order they appear.

    None unless every record names a requested tag, each tag's records are contiguous and
    the tags appear in request order (as IP.21 returns them).
    """
    position = {tag_key(tag): i for i, tag in enumerate(tags)}
    order: list[int] = []
    for name in names:
        i = position.get(tag_key(name)) if name else None
        if i is None:
            return None
        if order and order[-1] == i:
            continue
        if order and i < order[-1]:
            return None  # out of order, or a tag seen again after another one
        order.append(i)
    return order


# Re-read rounds only pay off for tags with at most this many times max_rows records: a
# round returns whole tags, so it transfers that multiple of the rows asked for. Denser
# tags are read one per query with the row limit, which their grouping makes optimal
_ROUND_DENSITY = 4
# Upper bound of the row limit of a re-read round
_MAX_ROUND_ROWS = 100_000


def _row_limit_warning(cut: list[str], max_rows: int, by_tag: dict[str, pd.DataFrame]) -> str:
    """Return one warning for all tags that reached the row limit; it names a few of them."""

    def after(tag: str) -> str:
        if tag not in by_tag or not len(by_tag[tag]):
            return ""
        last_time = pd.DatetimeIndex(by_tag[tag].index[-1:])
        # Server local time: drop the "Z" (UTC) label the server attaches
        if last_time.tz is not None:
            last_time = last_time.tz_localize(None)
        return f" after {last_time[0]}"

    if len(cut) == 1:
        found, values = f"{cut[0]}: returned", f"values{after(cut[0])}"
    else:
        named = ", ".join(f"{tag}{after(tag)}" for tag in cut[:_NAMED_TAGS])
        more = f" and {len(cut) - _NAMED_TAGS} more" if len(cut) > _NAMED_TAGS else ""
        found, values = f"{len(cut)} tags returned", f"values of {named}{more}"
    return (
        f"{found} {max_rows} rows, the row limit; {values} may be missing "
        "(raise limit to read them)"
    )


def _round_row_limit(per_tag: float, n_tags: int, max_rows: int) -> int:
    """Row limit of a re-read round of n_tags tags.

    Room for the records per complete tag seen so far (plus 20%), at least max_rows per
    tag, at most _ROUND_DENSITY times that, and at most _MAX_ROUND_ROWS unless max_rows
    per tag needs more.
    """
    floor = max_rows * n_tags
    estimate = max(int(per_tag * n_tags * 1.2), floor)
    return min(estimate, _ROUND_DENSITY * floor, max(floor, _MAX_ROUND_ROWS))


# In the server's error when the history of a tag cannot be read, in lower case. One such
# tag fails the whole request, and the error does not say which one it is
_UNREADABLE_HISTORY = "cannot read disk history"
# Most tag names listed in the hint for that error
_MAX_HINT_NAMES = 10


def _unreadable_history_hint(asked: list[str], tags: list[str]) -> str:
    """Say which tags may have caused an unreadable history error.

    Args:
        asked: Tags of the request that failed: all tags of the read, or the last ones
            when the row limit cut them short
        tags: All tags of the read, more than one
    """
    if len(asked) == 1:
        return f"the history of {asked[0]} may be unreadable; read the other tags without it"
    which = "the tags"
    if len(asked) < len(tags):
        # By name: repeated tags are read once, so a position could mean another tag to
        # the caller, and a search with start has no tag list to count in
        names = ", ".join(asked[:_MAX_HINT_NAMES])
        if len(asked) > _MAX_HINT_NAMES:
            names += f" and {len(asked) - _MAX_HINT_NAMES} more"
        which = f"these {len(asked)} tags ({names})"
    return (
        f"one or more of {which} may have unreadable history; "
        "read them in smaller groups to find out which"
    )


class BaseReader(ABC):
    """Abstract base class for Aspen data readers.

    Each reader implements a specific strategy for reading data from
    the Aspen InfoPlus.21 REST API (e.g., snapshot, SQL history, XML history).
    """

    def __init__(
        self,
        base_url: str,
        datasource: str,
        http_client: httpx.Client,
        server_timezone: str | tzinfo | None = None,
        *,
        retries: int = 0,
        fallback_auth: httpx.Auth | None = None,
    ) -> None:
        """Initialize the reader.

        Args:
            base_url: Base URL of the Aspen ProcessData REST API
            datasource: Aspen datasource name
            http_client: HTTP client instance for making requests
            server_timezone: Time zone of the IP.21 server, or None for this machine's zone
            retries: How many times to repeat a request that failed transiently
            fallback_auth: Auth sent when http_client has no auth of its own (credentials
                from base_url with a provided http_client)
        """
        self.base_url = base_url
        self.datasource = datasource
        self.http_client = http_client
        self.server_timezone = server_timezone
        self.retries = retries
        self.fallback_auth = fallback_auth

    def _post_sql(self, xml_query: str, auth: httpx.Auth | None = None) -> httpx.Response:
        """POST a query to the SQL endpoint, retrying transient failures.

        Args:
            xml_query: XML request body
            auth: Auth to send in place of the client's (see read())

        Returns:
            Successful response
        """
        return send(
            self.http_client,
            "POST",
            f"{self.base_url}/SQL",
            retries=self.retries,
            auth=auth,
            fallback_auth=self.fallback_auth,
            content=xml_query,
            headers={"Content-Type": "text/xml"},
        )

    def _read_capped(
        self,
        tags: list[str],
        max_rows: int,
        query: Callable[[list[str], int], object],
        parse: Callable[[object, list[str], bool], ParsedRead],
        notes: list[str] | None = None,
    ) -> tuple[list[pd.DataFrame], dict[str, str]]:
        """Read all tags in one query, re-reading the tags a shared row limit cut short.

        The server's row limit applies to the whole result, which it returns grouped by
        tag in query order, so the query asks for max_rows rows per tag. A result that
        reaches the limit is the start of the full result: tags before the last one in it
        are complete, and only that last tag (if it has fewer than max_rows records) and
        the tags after it are read again.

        While the tags returned whole have at most _ROUND_DENSITY times max_rows records
        on average, the rest are read together in rounds, with a row limit estimated from
        those records (each tag is cut to max_rows here). Denser tags (also a cut tag
        that returned more than that), a round that returns no tag whole, a single tag
        left, and a result not grouped in query order read the remaining (short) tags one
        per query with max_rows.

        One warning names the tags that reach max_rows. Both decisions use the records the server
        returned per tag, which can be more than the rows parsed (e.g. aggregates without
        a value are skipped).

        Args:
            tags: Tag names
            max_rows: Maximum rows per tag (0 = no limit)
            query: Sends one query for (tags, row_limit) and returns its records
            parse: Parses (records, tags, warn_missing) into (frames, descriptions,
                records per tag)
            notes: Gets that warning as well (see read())

        Returns:
            Tuple of (list of DataFrames in tag order, tag descriptions)

        Raises:
            AspenSqlError: If a query fails. When history cannot be read and there are
                several tags, the message also says which tags the query held
        """
        # Log as the concrete reader, whose module names the read type
        logger = logging.getLogger(type(self).__module__)
        by_tag: dict[str, pd.DataFrame] = {}
        tag_descriptions: dict[str, str] = {}
        counts: dict[str, int] = {}
        full_counts: list[int] = []  # record counts of tags returned whole

        def ask(asked: list[str], limit: int) -> object:
            try:
                return query(asked, limit)
            except AspenSqlError as e:
                if len(tags) == 1 or _UNREADABLE_HISTORY not in str(e).lower():
                    raise
                raise AspenSqlError(f"{e} - {_unreadable_history_hint(asked, tags)}") from e

        def take(records: object, round_tags: list[str], warn_missing: bool) -> None:
            frames, descriptions, round_counts = parse(records, round_tags, warn_missing)
            for tag in round_tags:
                by_tag.pop(tag, None)
            for frame in frames:
                by_tag[str(frame.columns[0])] = frame
            tag_descriptions.update(descriptions)
            counts.update({tag: round_counts.get(tag, 0) for tag in round_tags})

        remaining = tags
        row_limit = max_rows * len(tags)
        if len(tags) > 1:
            logger.debug(f"Row limit for {len(tags)} tags: {row_limit} ({max_rows} per tag)")
        while remaining:
            records = ask(remaining, row_limit)
            names = _record_names(records)
            capped = (
                len(remaining) > 1
                and max_rows > 0
                and max(_row_count(records), len(names)) >= row_limit
            )
            if not capped:
                take(records, remaining, True)
                break

            order = _tags_in_result_order(names, remaining)
            if not order:
                logger.debug(
                    f"Re-read: query returned its row limit ({row_limit}) but not grouped "
                    "by tag in query order; reading the tags short of the limit one per query"
                )
                take(records, remaining, False)
                for tag in [tag for tag in remaining if counts[tag] < max_rows]:
                    take(ask([tag], max_rows), [tag], True)
                break

            take(records, remaining, False)
            last = order[-1]
            # Tags before the last one in the result are complete, with their full record
            # counts; the last one's count was cut by m. Parsing those without records
            # again reports them as having no data
            full = [remaining[i] for i in order[:-1]]
            full_counts.extend(counts[tag] for tag in full)
            present = {remaining[i] for i in order}
            empty = [tag for tag in remaining[:last] if tag not in present]
            if empty:
                take(records, empty, True)
            last_tag = remaining[last]
            next_tags = remaining[last + 1 :]
            if counts[last_tag] < max_rows:
                next_tags = [last_tag, *next_tags]

            per_tag = sum(full_counts) / len(full_counts) if full_counts else 0.0
            if len(next_tags) == 1:
                reason = "one tag left"
            elif len(next_tags) >= len(remaining) or not full:
                reason = "no tag in the last query was returned whole"
            elif counts[last_tag] > _ROUND_DENSITY * max_rows:
                # Even cut, the tag returned more records than rounds are worth: the tags
                # hold dense ones, which would each fill a round
                reason = f"{last_tag} returned more than {_ROUND_DENSITY}x the limit"
            elif per_tag > _ROUND_DENSITY * max_rows:
                reason = f"{per_tag:.0f} records per tag, more than {_ROUND_DENSITY}x the limit"
            else:
                reason = ""
            if reason:
                logger.debug(f"Re-read: {len(next_tags)} tag(s) one per query ({reason})")
                for tag in next_tags:
                    take(ask([tag], max_rows), [tag], True)
                break

            row_limit = _round_row_limit(per_tag, len(next_tags), max_rows)
            logger.debug(
                f"Re-read: {len(next_tags)} tag(s) together with row limit {row_limit} "
                f"({per_tag:.0f} records per complete tag)"
            )
            remaining = next_tags

        if max_rows > 0:
            cut = [tag for tag in tags if counts.get(tag, 0) >= max_rows]
            if cut:
                warning = _row_limit_warning(cut, max_rows, by_tag)
                logger.warning(warning)
                if notes is not None:
                    notes.append(warning)

        return [by_tag[tag] for tag in tags if tag in by_tag], tag_descriptions

    @abstractmethod
    def read(
        self,
        tags: list[str],
        start: str | None,
        end: str | None,
        interval: int | None,
        read_type: ReaderType,
        include_status: bool,
        max_rows: int,
        with_description: bool,
        auth: httpx.Auth | None = None,
        notes: list[str] | None = None,
    ) -> tuple[list[pd.DataFrame], dict[str, str]]:
        """Read data for the given tags.

        Args:
            tags: List of tag names to retrieve
            start: Start timestamp
            end: End timestamp
            interval: Interval in seconds for aggregated data
            read_type: Type of data retrieval (RAW, INT, SNAPSHOT, AVG)
            include_status: Include status column in output
            max_rows: Maximum number of rows to return per tag
            with_description: Include tag descriptions in response
            auth: Auth sent with every request of this read in place of the client's,
                so they all use the same credentials; None for the client's own auth
            notes: Gets the logged warnings that hold for the result wherever it is used,
                also when it comes from the cache later

        Returns:
            Tuple of (list of DataFrames, dict of tag descriptions)
        """

    @abstractmethod
    def can_handle(
        self,
        read_type: ReaderType,
        start: str | None,
        end: str | None,
    ) -> bool:
        """Check if this reader can handle the given request.

        Args:
            read_type: Type of data retrieval
            start: Start timestamp
            end: End timestamp

        Returns:
            True if this reader can handle the request
        """
