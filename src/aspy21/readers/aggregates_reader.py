"""Aggregates reader for min, max, avg, and range queries."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pandas as pd

from ..errors import is_no_data_result, sql_response_json
from ..log_text import get_logger
from ..query_builder import SqlAggregatesQueryBuilder
from .base_reader import BaseReader, ParsedRead
from .response_parser import SqlAggregatesResponseParser

if TYPE_CHECKING:
    from datetime import tzinfo

    import httpx

    from ..models import ReaderType

logger = get_logger(__name__)


class AggregatesReader(BaseReader):
    """Reader for aggregate statistics using SQL aggregates table."""

    def __init__(
        self,
        base_url: str,
        datasource: str,
        http_client: httpx.Client,
        server_timezone: str | tzinfo | None = None,
        *,
        retries: int = 0,
        fallback_auth: httpx.Auth | None = None,
    ):
        """Initialize aggregates reader with response parser.

        Args:
            base_url: Base URL for the API
            datasource: Datasource name
            http_client: HTTP client for making requests
            server_timezone: Time zone of the IP.21 server, or None for this machine's zone
            retries: How many times to repeat a request that failed transiently
            fallback_auth: Auth sent when http_client has no auth of its own
        """
        super().__init__(
            base_url,
            datasource,
            http_client,
            server_timezone,
            retries=retries,
            fallback_auth=fallback_auth,
        )
        self.parser = SqlAggregatesResponseParser()

    def can_handle(
        self,
        read_type: ReaderType,
        start: str | None,
        end: str | None,
    ) -> bool:
        """Check if this reader handles aggregates reads."""
        from ..models import ReaderType as RT

        # Handle aggregate reads (MIN, MAX, AVG, RNG) with datasource configured
        return (
            read_type in (RT.MIN, RT.MAX, RT.AVG, RT.RNG)
            and bool(self.datasource)
            and start is not None
            and end is not None
        )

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
        """Read aggregate data for all tags using SQL aggregates table.

        All tags are read in one query; as for history reads, tags that the query's
        shared row limit cut short are read again (see BaseReader._read_capped).

        Args:
            tags: List of tag names
            start: Start timestamp
            end: End timestamp
            interval: Aggregation period in seconds; if None, one value for the whole range
            read_type: Type of aggregation (MIN, MAX, AVG, RNG)
            include_status: Not supported for aggregates (ignored)
            max_rows: Maximum rows per tag (0 = no limit); a warning names the tags that
                reach it
            with_description: Include tag descriptions
            auth: Auth to send in place of the client's (see BaseReader.read())
            notes: Gets warnings about the result (see BaseReader.read())

        Returns:
            Tuple of (list of DataFrames for each tag, dict of tag descriptions)
        """
        logger.debug(f"Using SQL aggregates endpoint for {read_type.value} read")
        if interval:
            logger.debug(
                f"Querying {len(tags)} tag(s) with interval {interval}s from {start} to {end}"
            )
        else:
            logger.debug(f"Querying {len(tags)} tag(s) with period from {start} to {end}")

        assert start is not None
        assert end is not None

        from ..models import ReaderType as RT

        value_column_map = {
            RT.MIN: "min",
            RT.MAX: "max",
            RT.AVG: "avg",
            RT.RNG: "rng",
        }
        value_column = value_column_map[read_type]

        def query(query_tags: list[str], row_limit: int) -> object:
            # Every query of this read, re-reads included, uses the same auth
            return self._query(
                query_tags, start, end, interval, read_type, row_limit, with_description, auth
            )

        def parse(response: object, parse_tags: list[str], warn_missing: bool) -> ParsedRead:
            return self.parser.parse_counted(
                response=response,
                tag_names=parse_tags,
                value_column=value_column,
                max_rows=max_rows,
                warn_missing=warn_missing,
            )

        return self._read_capped(tags, max_rows, query, parse, notes)

    def _query(
        self,
        tags: list[str],
        start: str,
        end: str,
        interval: int | None,
        read_type: ReaderType,
        row_limit: int,
        with_description: bool,
        auth: httpx.Auth | None = None,
    ) -> object:
        """Send one aggregates query and return its response ([] for an empty body)."""
        xml_query = SqlAggregatesQueryBuilder().build(
            tags=tags,
            start=start,
            end=end,
            datasource=self.datasource,
            read_type=read_type,
            interval=interval,
            with_description=with_description,
            include_status=False,  # Not supported for aggregates
            max_rows=row_limit,
            server_timezone=self.server_timezone,
        )

        logger.debug(f"POST {self.base_url}/SQL")
        logger.debug(f"SQL query XML: {xml_query}")

        response = self._post_sql(xml_query, auth)
        logger.debug(f"Response status: {response.status_code}")
        if logger.isEnabledFor(logging.DEBUG):
            # Only decode the body for the log when it is written
            logger.debug(f"Response content (first 500 chars): {response.text[:500]}")

        response_data = sql_response_json(response)
        if response_data is None:
            logger.warning(
                "SQL endpoint returned empty response for aggregates "
                "(possibly unsupported tag type or no data in range)"
            )
            return []
        if is_no_data_result(response_data):
            logger.warning("No data in SQL aggregates response (result reported no rows)")
            return []
        return response_data
