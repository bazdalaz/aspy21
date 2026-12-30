"""Aggregates reader for min, max, avg, and range queries."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pandas as pd

from ..errors import is_no_data_result, sql_response_json
from ..log_text import get_logger
from ..models import ReaderType
from ..query_builder import AGGREGATE_COLUMNS, SqlAggregatesQueryBuilder
from .base_reader import BaseReader, ParsedRead
from .response_parser import SqlAggregatesResponseParser, record_list

if TYPE_CHECKING:
    import httpx

logger = get_logger(__name__)


class AggregatesReader(BaseReader):
    """Reader for aggregate statistics using SQL aggregates table."""

    read_types = frozenset({ReaderType.MIN, ReaderType.MAX, ReaderType.AVG, ReaderType.RNG})
    parser = SqlAggregatesResponseParser()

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
        auth: httpx.Auth,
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
            max_rows: Maximum rows per tag; a warning names the tags that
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

        value_column = AGGREGATE_COLUMNS[read_type]

        def query(query_tags: list[str], row_limit: int) -> list:
            # Every query of this read, re-reads included, uses the same auth
            return self._query(
                query_tags, start, end, interval, read_type, row_limit, with_description, auth
            )

        def parse(response: list, parse_tags: list[str]) -> ParsedRead:
            return self.parser.parse(
                response=response,
                tag_names=parse_tags,
                value_column=value_column,
                max_rows=max_rows,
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
        auth: httpx.Auth,
    ) -> list:
        """Send one aggregates query and return its records ([] for an empty response)."""
        xml_query = SqlAggregatesQueryBuilder().build(
            tags=tags,
            start=start,
            end=end,
            datasource=self.datasource,
            read_type=read_type,
            interval=interval,
            with_description=with_description,
            max_rows=row_limit,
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
            logger.debug(
                "SQL endpoint returned empty response for aggregates "
                "(possibly unsupported tag type or no data in range)"
            )
            return []
        if is_no_data_result(response_data):
            logger.debug("No data in SQL aggregates response (result reported no rows)")
            return []
        return record_list(response_data, "aggregates")
