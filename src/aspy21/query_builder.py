"""SQL query generation for Aspen InfoPlus.21 REST API.

This module implements the Strategy Pattern for generating different query types.
Each builder handles a specific query format (SQL history, snapshot, search, aggregates).
"""

from __future__ import annotations

import re
from abc import ABC
from collections.abc import Callable
from typing import TYPE_CHECKING
from xml.sax.saxutils import quoteattr

import pandas as pd

from .log_text import get_logger
from .models import ReaderType
from .utils import check_year, parse_time, to_server_time

if TYPE_CHECKING:
    from datetime import tzinfo

logger = get_logger(__name__)


def sql_literal(value: str) -> str:
    """Quote a value as a SQL string literal, doubling embedded single quotes.

    Args:
        value: Raw value (tag name, pattern, timestamp)

    Returns:
        Quoted literal safe to embed in a SQLplus query, e.g. 'O''BRIEN'
    """
    return "'" + str(value).replace("'", "''") + "'"


# IP.21 cuts the name column of a SQL reply to this many characters, while the WHERE clause
# takes the whole name: rows of a longer name would match no requested tag, or another one
DEFAULT_NAME_WIDTH = 24
# Width that returns whole names, and the longest tag name that can be read
MAX_NAME_LENGTH = 256
_WIDE_NAME_COLUMN = f"name width {MAX_NAME_LENGTH}"


def name_column(tags: list[str]) -> str:
    """Return the SELECT expression for the names of the given tags.

    The field is called "name" in the reply either way. The width is only used when a tag
    needs it.

    Args:
        tags: Tag names the query asks for

    Returns:
        "name", with a width if any of the names would be cut
    """
    if any(len(tag) > DEFAULT_NAME_WIDTH for tag in tags):
        return _WIDE_NAME_COLUMN
    return "name"


def effective_pattern(pattern: str) -> str:
    """Apply the search rule for patterns without wildcards.

    Only ``*`` (any run of characters) and ``?`` (exactly one character) are wildcards. A
    pattern without either matches as a substring, so it is wrapped in ``*...*``; a pattern
    with wildcards is used as written, except that a run of ``*`` becomes one: it means the
    same, and each ``*`` costs time for every name compared.

    Args:
        pattern: Search pattern as given by the caller

    Returns:
        The pattern that is matched against the whole value
    """
    if "*" not in pattern and "?" not in pattern:
        pattern = f"*{pattern}*"
    return re.sub(r"\*{2,}", "*", pattern)


# Marks a literal % or _ in a LIKE pattern. IP.21 accepts it in LIKE ... ESCAPE
_LIKE_ESCAPE = "!"


def _needs_escape(pattern: str) -> bool:
    """Whether a search pattern holds a character that LIKE would take as a wildcard."""
    return "%" in pattern or "_" in pattern


def like_pattern(pattern: str) -> str:
    """Translate a search pattern into a SQL LIKE pattern.

    ``*`` becomes ``%`` and ``?`` becomes ``_``. In a pattern with a literal ``%`` or
    ``_``, these and ``!`` itself are escaped with ``!``, and the condition needs
    ``ESCAPE '!'``, which IP.21 supports: ``like_condition()`` adds it. Any other pattern
    has nothing to escape, so a ``!`` in it is left as it is. The result still has to be
    quoted with ``sql_literal()``.

    Args:
        pattern: Search pattern as given by the caller

    Returns:
        LIKE pattern (unquoted)
    """
    text = effective_pattern(pattern)
    if _needs_escape(text):
        # The escape character first, so the ones added for % and _ are not doubled
        for char in (_LIKE_ESCAPE, "%", "_"):
            text = text.replace(char, _LIKE_ESCAPE + char)
    return text.replace("*", "%").replace("?", "_")


def like_condition(column: str, pattern: str) -> str:
    """Build the SQL condition that a column matches a search pattern.

    ``ESCAPE`` is added only when the pattern holds a literal ``%`` or ``_``.

    Args:
        column: Column name or alias, used as given (never user input)
        pattern: Search pattern as given by the caller

    Returns:
        SQL condition, with the pattern as a quoted literal
    """
    condition = f"{column} like {sql_literal(like_pattern(pattern))}"
    if _needs_escape(pattern):
        condition += f" escape {sql_literal(_LIKE_ESCAPE)}"
    return condition


def description_condition(column: str, pattern: str) -> str:
    """Build the SQL condition that a description matches a pattern, whatever blanks it starts with.

    The rows are a superset: ``"pump*"`` also finds a description that starts with a blank and
    has "pump" anywhere, so the caller still filters them.
    """
    condition = like_condition(column, pattern)
    if effective_pattern(pattern).startswith("*"):
        return condition
    return f"({condition} or {like_condition(column, f' *{pattern}')})"


def pattern_matcher(pattern: str, *, case_sensitive: bool = False) -> Callable[[str | None], bool]:
    """Return a predicate telling whether a value matches a search pattern.

    Follows the rule of ``effective_pattern()``: ``*`` and ``?`` are the only wildcards,
    every other character is literal, and a pattern without wildcards matches as a substring.

    Args:
        pattern: Search pattern as given by the caller
        case_sensitive: Compare case as well (default: case-insensitive)

    Returns:
        Function taking a value and returning True when it matches; None (a JSON null
        from the server) is treated as an empty string
    """
    glob = effective_pattern(pattern)
    if not case_sensitive:
        glob = glob.lower()

    def matches(value: str | None) -> bool:
        # Greedy glob match with one backtrack point: linear in practice, unlike a regex
        # built from nested .* groups, which backtracks exponentially on a non-match
        text = value or ""
        if not case_sensitive:
            text = text.lower()
        p = t = 0
        star = -1
        star_t = 0
        while t < len(text):
            if p < len(glob) and glob[p] == "*":
                star, star_t = p, t
                p += 1
            elif p < len(glob) and (glob[p] == "?" or glob[p] == text[t]):
                p += 1
                t += 1
            elif star >= 0:
                star_t += 1
                p, t = star + 1, star_t
            else:
                return False
        return all(c == "*" for c in glob[p:])

    return matches


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def sql_timestamp(value: str) -> str:
    """Convert a timestamp to the IP.21 SQL format DD-Mon-YY HH:MM:SS.

    Month names are always English (strftime's %b follows the system locale), and
    fractional seconds are dropped because IP.21 rejects them.

    Args:
        value: Time in ISO 8601 format (see parse_time())

    Returns:
        Timestamp formatted for SQLplus, e.g. 21-Oct-26 13:35:59

    Raises:
        ValueError: If two digits do not tell the year (see check_year())
    """
    dt = parse_time(value)
    check_year(dt, "time")
    return f"{dt.day:02d}-{_MONTHS[dt.month - 1]}-{dt:%y %H:%M:%S}"


def xml_attr(value: str) -> str:
    """Quote a value as an XML attribute (including surrounding quotes).

    Args:
        value: Raw attribute value

    Returns:
        Escaped, double-quoted attribute value
    """
    return quoteattr(str(value), {'"': "&quot;"})


def cdata(sql: str) -> str:
    """Wrap SQL text in a CDATA section.

    Args:
        sql: SQL query text

    Returns:
        CDATA section containing the query

    Raises:
        ValueError: If the text contains the CDATA terminator "]]>"
    """
    if "]]>" in sql:
        raise ValueError("Query parameters must not contain ']]>'")
    return f"<![CDATA[{sql}]]>"


class QueryBuilder(ABC):  # noqa: B024
    """Abstract base class for query building strategies.

    Each builder implements a specific strategy for generating queries
    for different Aspen API endpoints and query types.

    Note: Subclasses implement build() with signatures specific to their
    query type. The varying signatures are intentional as each builder
    handles fundamentally different query requirements.
    """


class SqlHistoryQueryBuilder(QueryBuilder):
    """Query builder for SQL history endpoint (batched multi-tag queries)."""

    def build(
        self,
        tags: list[str] | str,
        start: str,
        end: str,
        datasource: str,
        read_type: ReaderType,
        interval: int | None = None,
        max_rows: int = 100000,
        with_description: bool = False,
        include_status: bool = False,
    ) -> str:
        """Generate SQL query for historical data read.

        Args:
            tags: Tag name(s) - single tag string or list of tags for batched query
            start: Start timestamp (ISO format)
            end: End timestamp (ISO format)
            datasource: Aspen datasource name
            read_type: Type of read (RAW, INT, or AVG)
            interval: Sampling interval in seconds (converted to period in tenths of seconds)
            max_rows: Maximum number of rows to return
            with_description: Include ip_description field in response
            include_status: Include status field in response

        Returns:
            XML query string for SQL endpoint
        """
        # Convert timestamps to Aspen SQL format (DD-MMM-YY HH:MM:SS)
        start_sql = sql_timestamp(start)
        end_sql = sql_timestamp(end)

        # Map ReaderType to Aspen request parameter
        request_map = {
            ReaderType.RAW: 4,  # Raw historical data
            ReaderType.INT: 1,  # Interpolated data
        }
        if read_type not in request_map:
            raise ValueError(f"History queries support RAW and INT, got {read_type}")
        request_value = request_map[read_type]

        # Convert tags to list if single string provided
        tags_list = [tags] if isinstance(tags, str) else tags

        # Build SELECT clause with optional fields
        select_fields = ["ts", name_column(tags_list)]

        if with_description:
            select_fields.append("name->ip_description")

        select_fields.append("value")

        if include_status:
            select_fields.append("status")

        select_clause = ", ".join(select_fields)

        # Build WHERE clause with request parameter
        # Use IN clause for multiple tags, single equality for one tag
        if len(tags_list) == 1:
            name_clause = f"name={sql_literal(tags_list[0])}"
        else:
            # Build IN clause with quoted tag names
            tag_list_str = ", ".join(sql_literal(tag) for tag in tags_list)
            name_clause = f"name in ({tag_list_str})"

        where_clauses = [
            name_clause,
            f"ts between '{start_sql}' and '{end_sql}'",
            f"request={request_value}",
        ]

        # Add period if interval is specified (convert seconds to tenths of seconds)
        if interval is not None:
            period = int(interval) * 10  # Convert seconds to tenths of seconds
            where_clauses.append(f"period={period}")

        where_clause = " and ".join(where_clauses)

        # Build SQL query - use history(80) for field length
        sql_query = f"Select {select_clause} from history(80) where {where_clause}"

        # Build XML request for SQL endpoint with response="Record" for clean JSON arrays
        xml = (
            f'<SQL g="aspy21_history" t="SQLplus" ds={xml_attr(datasource)} '
            f'dso="CHARINT=N;CHARFLOAT=N;CHARTIME=N;CONVERTERRORS=N" '
            f'm="{int(max_rows)}" to="30" response="Record" s="1">'  # s=1 for Select
            f"{cdata(sql_query)}"
            f"</SQL>"
        )

        return xml


class SqlSnapshotQueryBuilder(QueryBuilder):
    """Query builder for SQL snapshot endpoint (current values)."""

    def build(
        self,
        tags: list[str] | str,
        datasource: str,
        with_description: bool = False,
        include_status: bool = False,
    ) -> str:
        """Generate SQL query for current snapshot values.

        Args:
            tags: One or more tag names to fetch.
            datasource: Aspen datasource name.
            with_description: Include ip_description field in response.
            include_status: Include ip_input_quality field in response.

        Returns:
            XML query string for SQL snapshot endpoint.
        """
        tag_list = [tags] if isinstance(tags, str) else tags
        if not tag_list:
            raise ValueError("At least one tag is required for snapshot query")

        select_fields = [name_column(tag_list)]
        if with_description:
            select_fields.append("name->ip_description")
        select_fields.append("name->ip_input_value")
        if include_status:
            select_fields.append("name->ip_input_quality")

        select_clause = ", ".join(select_fields)
        tag_list_str = ", ".join(sql_literal(tag) for tag in tag_list)

        sql_query = f"Select {select_clause} from all_records where name in ({tag_list_str})"

        xml = (
            f'<SQL g="aspy21_snapshot" t="SQLplus" ds={xml_attr(datasource)} '
            f'dso="CHARINT=N;CHARFLOAT=N;CHARTIME=N;CONVERTERRORS=N" '
            f'm="{len(tag_list)}" to="30" response="Record" s="1">'
            f"{cdata(sql_query)}"
            f"</SQL>"
        )

        return xml


class SqlSearchQueryBuilder(QueryBuilder):
    """Query builder for SQL search endpoint (tag search by description/name)."""

    def build(
        self,
        datasource: str,
        description: str,
        tag_pattern: str = "*",
        max_results: int = 10000,
    ) -> str:
        """Generate XML query for SQL-based tag search.

        Args:
            datasource: Aspen datasource name
            description: Description pattern (``*`` and ``?`` wildcards; substring match
                when it has neither)
            tag_pattern: Tag name pattern, same rule; one that matches every name, such as "*",
                adds no name filter
            max_results: Maximum number of results

        Returns:
            XML query string for SQL endpoint; rows are name, description
        """
        # The caller still filters the rows with pattern_matcher(), which is the exact rule
        where_clauses = [description_condition("d", description)]
        if effective_pattern(tag_pattern) != "*":
            where_clauses.append(like_condition("name", tag_pattern))

        where_clause = " and ".join(where_clauses)

        # The names are not known before, so they always get the width
        sql_query = (
            f"Select {_WIDE_NAME_COLUMN}, name->ip_description d "
            f"from all_records where {where_clause}"
        )

        # Build XML request for SQL endpoint
        xml = (
            f'<SQL g="aspy21_search" t="SQLplus" ds={xml_attr(datasource)} '
            f'dso="CHARINT=N;CHARFLOAT=N;CHARTIME=N;CONVERTERRORS=N" '
            f'm="{int(max_results)}" to="30" response="Original" s="1">'
            f"{cdata(sql_query)}"
            f"</SQL>"
        )

        return xml


class SqlDescriptionQueryBuilder(QueryBuilder):
    """Query builder for the descriptions of named tags (ip_description)."""

    def build(self, tags: list[str], datasource: str) -> str:
        """Generate XML query for the descriptions of the given tags.

        Args:
            tags: Tag names (at least one)
            datasource: Aspen datasource name

        Returns:
            XML query string for SQL endpoint; rows are name, description
        """
        if not tags:
            raise ValueError("At least one tag is required for a description query")
        tag_list_str = ", ".join(sql_literal(tag) for tag in tags)
        sql_query = (
            f"Select {name_column(tags)}, name->ip_description d "
            f"from all_records where name in ({tag_list_str})"
        )
        return (
            f'<SQL g="aspy21_descriptions" t="SQLplus" ds={xml_attr(datasource)} '
            f'dso="CHARINT=N;CHARFLOAT=N;CHARTIME=N;CONVERTERRORS=N" '
            f'm="{len(tags)}" to="30" response="Original" s="1">'
            f"{cdata(sql_query)}"
            f"</SQL>"
        )


class SqlDefinitionQueryBuilder(QueryBuilder):
    """Query builder for the definitions of named tags, which tell their types."""

    def build(self, tags: list[str], datasource: str) -> str:
        """Generate XML query for the definitions of the given tags.

        Args:
            tags: Tag names (at least one)
            datasource: Aspen datasource name

        Returns:
            XML query string for SQL endpoint; records have name and definition
        """
        if not tags:
            raise ValueError("At least one tag is required for a definition query")
        tag_list_str = ", ".join(sql_literal(tag) for tag in tags)
        sql_query = (
            f"Select {name_column(tags)}, definition "
            f"from all_records where name in ({tag_list_str})"
        )
        return (
            f'<SQL g="aspy21_definitions" t="SQLplus" ds={xml_attr(datasource)} '
            f'dso="CHARINT=N;CHARFLOAT=N;CHARTIME=N;CONVERTERRORS=N" '
            f'm="{len(tags)}" to="30" response="Record" s="1">'
            f"{cdata(sql_query)}"
            f"</SQL>"
        )


class SqlAggregatesQueryBuilder(QueryBuilder):
    """Query builder for SQL aggregates table queries."""

    # Response format of aggregate queries. The parser reads both "Record" (a list of
    # records) and "Original" (column definitions and rows)
    RESPONSE_FORMAT = "Record"

    def build(
        self,
        tags: list[str] | str,
        start: str,
        end: str,
        datasource: str,
        read_type: ReaderType,
        interval: int | None = None,
        with_description: bool = False,
        include_status: bool = False,
        max_rows: int = 100000,
        server_timezone: str | tzinfo | None = None,
    ) -> str:
        """Generate SQL query for aggregates table.

        Args:
            tags: Tag name(s) - single tag string or list of tags
            start: Start timestamp, server local time (ISO format)
            end: End timestamp, server local time (ISO format)
            datasource: Aspen datasource name
            read_type: Type of aggregation (MIN, MAX, AVG, RNG)
            interval: Aggregation period in seconds; if None, one period from start to end
            with_description: Include ip_description field in response
            include_status: Include status field in response (not supported for aggregates)
            max_rows: Maximum number of rows in the whole result (0 = no limit, m left out)
            server_timezone: Server time zone, to convert aware start and end to naive
                server time (this machine's zone when None) before both the time range
                and the period are built; a period without interval is the wall-clock
                difference from start to end, as IP.21 computes it (see wall_clock_period())

        Returns:
            XML query string for SQL endpoint
        """
        tags_list = [tags] if isinstance(tags, str) else tags
        # Naive server time once, so the BETWEEN range and the period agree
        start = to_server_time(start, server_timezone).isoformat()
        end = to_server_time(end, server_timezone).isoformat()

        # Period in tenths of seconds: the interval (several values), or start to end
        # (one value)
        if interval:
            period_tenths = int(interval) * 10
            logger.debug(f"Using interval={interval}s, period={period_tenths} tenths of seconds")
        else:
            # read() checks this first; a period of 0 must never reach IP.21
            period_seconds = int(wall_clock_period(start, end).total_seconds())
            period_tenths = period_seconds * 10
            logger.debug(f"Period from time range: {period_seconds}s = {period_tenths} tenths")

        agg_column_map = {
            ReaderType.MIN: "min",
            ReaderType.MAX: "max",
            ReaderType.AVG: "avg",
            ReaderType.RNG: "rng",
        }

        column_name = agg_column_map.get(read_type)
        if column_name is None:
            raise ValueError(f"Unsupported read_type for aggregates: {read_type}")

        select_fields = ["ts", name_column(tags_list), column_name]
        if with_description:
            select_fields.append("name->ip_description")

        select_clause = ", ".join(select_fields)
        start_sql = sql_literal(sql_timestamp(start))
        end_sql = sql_literal(sql_timestamp(end))

        # One SELECT per tag, combined with UNION ALL
        sql_queries = [
            f"SELECT {select_clause} FROM aggregates "
            f"WHERE name = {sql_literal(tag)} "
            f"AND ts BETWEEN {start_sql} AND {end_sql} "
            f"AND period = {period_tenths}"
            for tag in tags_list
        ]
        full_sql = " UNION ALL ".join(sql_queries)
        logger.debug(f"Generated SQL query: {full_sql}")

        # The row limit (m) applies to the whole result, not per tag. Without a limit, m
        # is left out, as aggregate queries were sent before (m="0" is not verified)
        row_limit = f'm="{int(max_rows)}" ' if max_rows > 0 else ""
        return (
            f'<SQL g="aspy21_aggregates" t="SQLplus" ds={xml_attr(datasource)} '
            f'dso="CHARINT=N;CHARFLOAT=N;CHARTIME=N;CONVERTERRORS=N" '
            f'{row_limit}to="30" response="{self.RESPONSE_FORMAT}" s="1">'
            f"{cdata(full_sql)}"
            f"</SQL>"
        )


def wall_clock_period(
    start: str, end: str, server_timezone: str | tzinfo | None = None
) -> pd.Timedelta:
    """Return the period of an aggregate read without interval: the wall-clock end - start.

    IP.21 computes aggregate periods on server local wall-clock time, also on a day on
    which clocks change (verified on a live server): a 25-hour day has a period of 24 h,
    and 00:00-01:30 across the repeated hour 1.5 h. Aware values are converted to naive
    server time first (to this machine's zone when server_timezone is None).

    Raises:
        ValueError: If the period is under 1 second, so a period of 0 never reaches IP.21
    """
    first, last = to_server_time(start, server_timezone), to_server_time(end, server_timezone)
    period = last - first
    if period < pd.Timedelta(seconds=1):
        raise ValueError(
            "Aggregate reads without interval need end at least 1 second after start, "
            f"got {first} to {last} in server time"
        )
    return period
