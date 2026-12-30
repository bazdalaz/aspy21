"""SQL history reader for batched multi-tag queries."""

from __future__ import annotations

import logging
from collections import Counter
from operator import itemgetter
from typing import TYPE_CHECKING

import pandas as pd

from ..errors import is_no_data_result, sql_response_json
from ..log_text import get_logger
from ..models import ReaderType
from ..query_builder import SqlHistoryQueryBuilder
from ..utils import tag_key
from .base_reader import BaseReader, ParsedRead
from .response_parser import SqlHistoryResponseParser, record_list

if TYPE_CHECKING:
    import httpx

logger = get_logger(__name__)


class SqlHistoryReader(BaseReader):
    """Reader for historical data using SQL endpoint (batches multiple tags)."""

    read_types = frozenset({ReaderType.RAW, ReaderType.INT})
    parser = SqlHistoryResponseParser()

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
        """Read historical data for all tags using SQL endpoint.

        All tags are read in one query; tags that the query's shared row limit cut short
        are read again (see BaseReader._read_capped).
        """
        assert start is not None
        assert end is not None
        logger.debug(f"Using SQL endpoint for {read_type.value} read")

        def query(query_tags: list[str], row_limit: int) -> list:
            return self._query(
                query_tags,
                start,
                end,
                interval,
                read_type,
                include_status,
                row_limit,
                with_description,
                auth,
            )

        def parse(records: list, parse_tags: list[str]) -> ParsedRead:
            frames, descriptions = self.parser.parse(
                records,
                parse_tags,
                include_status=include_status,
                max_rows=max_rows,
            )
            # Records per requested tag, before the parser cuts each tag to max_rows
            returned: Counter[str] = Counter()
            for name, count in Counter(map(itemgetter("name"), records)).items():
                returned[tag_key(name)] += count
            return frames, descriptions, {tag: returned[tag_key(tag)] for tag in parse_tags}

        frames, tag_descriptions = self._read_capped(tags, max_rows, query, parse, notes)

        logger.debug(f"Parsed data for {len(frames)} tag(s)")
        return frames, tag_descriptions

    def _query(
        self,
        tags: list[str],
        start: str,
        end: str,
        interval: int | None,
        read_type: ReaderType,
        include_status: bool,
        row_limit: int,
        with_description: bool,
        auth: httpx.Auth,
    ) -> list:
        """Send one history query and return its records ([] for an empty response)."""
        xml_query = SqlHistoryQueryBuilder().build(
            tags=tags,
            start=start,
            end=end,
            datasource=self.datasource,
            read_type=read_type,
            interval=interval,
            max_rows=row_limit,
            with_description=with_description,
            include_status=include_status,
        )

        logger.debug(f"POST {self.base_url}/SQL")
        logger.debug(f"SQL query XML: {xml_query}")

        response = self._post_sql(xml_query, auth)

        # Log response details for debugging
        logger.debug(f"Response status: {response.status_code}")
        logger.debug(f"Response content-type: {response.headers.get('content-type', 'unknown')}")
        if logger.isEnabledFor(logging.DEBUG):
            # Only decode the body for the log when it is written
            logger.debug(f"Response content (first 500 chars): {response.text[:500]}")

        sql_response = sql_response_json(response)
        # Handle empty response (no data available)
        if sql_response is None:
            logger.debug(
                "SQL endpoint returned empty response "
                "(possibly unsupported tag type or no data in range)"
            )
            return []

        if is_no_data_result(sql_response):
            logger.debug("No data in SQL response (result reported no rows)")
            return []
        records = record_list(sql_response, "history")
        logger.debug(f"SQL response length: {len(records)}")
        return records
