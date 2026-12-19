"""SQL history reader for batched multi-tag queries."""

from __future__ import annotations

import logging
from collections import Counter
from typing import TYPE_CHECKING

import pandas as pd

from ..errors import AspenSqlError, is_no_data_result, sql_response_json
from ..query_builder import SqlHistoryQueryBuilder
from ..utils import tag_key
from .base_reader import BaseReader, ParsedRead
from .response_parser import SqlHistoryResponseParser

if TYPE_CHECKING:
    from datetime import tzinfo

    import httpx

    from ..models import ReaderType

logger = logging.getLogger(__name__)


class SqlHistoryReader(BaseReader):
    """Reader for historical data using SQL endpoint (batches multiple tags)."""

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
        """Initialize SQL history reader with response parser.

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
        self.parser = SqlHistoryResponseParser()

    def can_handle(
        self,
        read_type: ReaderType,
        start: str | None,
        end: str | None,
    ) -> bool:
        """Check if this reader handles SQL history reads."""
        from ..models import ReaderType as RT

        # Handle RAW/INT reads with datasource configured
        return bool(
            read_type in (RT.RAW, RT.INT)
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
    ) -> tuple[list[pd.DataFrame], dict[str, str]]:
        """Read historical data for all tags using SQL endpoint.

        All tags are read in one query. The server's row limit applies to the whole
        result, which it returns grouped by tag, so the query asks for max_rows rows per
        tag. If the server still returns exactly that many rows, tags late in the result
        may have been cut short; those with fewer than max_rows rows are read again one
        at a time.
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

        def parse(records: object, parse_tags: list[str], warn_missing: bool) -> ParsedRead:
            frames, descriptions = self.parser.parse(
                records,
                parse_tags,
                include_status=include_status,
                max_rows=max_rows,
                warn_missing=warn_missing,
            )
            # Records per requested tag, before the parser cuts each tag to max_rows
            returned = Counter(
                tag_key(record.get("name"))
                for record in (records if isinstance(records, list) else [])
                if isinstance(record, dict) and record.get("name")
            )
            return frames, descriptions, {tag: returned[tag_key(tag)] for tag in parse_tags}

        frames, tag_descriptions = self._read_capped(tags, max_rows, query, parse)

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
        auth: httpx.Auth | None = None,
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
            logger.warning(
                "SQL endpoint returned empty response "
                "(possibly unsupported tag type or no data in range)"
            )
            return []

        if is_no_data_result(sql_response):
            logger.warning("No data in SQL response (result reported no rows)")
            return []
        if not isinstance(sql_response, list):
            # response="Record" returns a list; anything else is not a history result
            kind = type(sql_response).__name__
            raise AspenSqlError(f"Unexpected history SQL response: expected a list, got {kind}")
        logger.debug(f"SQL response length: {len(sql_response)}")
        return sql_response
