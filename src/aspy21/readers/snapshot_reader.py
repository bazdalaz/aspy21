"""Snapshot reader for current values."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pandas as pd

from ..errors import is_no_data_result, sql_response_json
from ..log_text import get_logger
from ..query_builder import SqlSnapshotQueryBuilder
from ..utils import current_time
from .base_reader import BaseReader
from .response_parser import SqlSnapshotResponseParser

if TYPE_CHECKING:
    from datetime import tzinfo

    import httpx

    from ..models import ReaderType

logger = get_logger(__name__)


class SnapshotReader(BaseReader):
    """Reader for snapshot (current value) reads using SQL endpoint."""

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
        """Initialize snapshot reader with response parser.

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
        self.parser = SqlSnapshotResponseParser()

    def can_handle(
        self,
        read_type: ReaderType,
        start: str | None,
        end: str | None,
    ) -> bool:
        """Check if this reader handles snapshot reads."""
        from ..models import ReaderType as RT

        # Handle SNAPSHOT reads or reads with neither start nor end
        return read_type == RT.SNAPSHOT or (start is None and end is None)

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
        """Read snapshot values for all tags."""
        if not self.datasource:
            message = "Datasource is required for SNAPSHOT reads. "
            message += "Please set datasource when creating AspenClient."
            raise ValueError(message)

        logger.info(f"Reading {len(tags)} tag(s) snapshot values")

        builder = SqlSnapshotQueryBuilder()
        xml_query = builder.build(
            tags=tags,
            datasource=self.datasource,
            with_description=with_description,
            include_status=include_status,
        )

        sql_url = f"{self.base_url}/SQL"
        logger.debug(f"POST {sql_url}")
        logger.debug(f"Snapshot SQL query XML: {xml_query}")

        response = self._post_sql(xml_query, auth)

        # In the zone of the server like the times of history reads, and aware: a wall-clock
        # time would not tell the two passes of the repeated autumn hour apart
        snapshot_time = current_time(self.server_timezone)

        sql_response = sql_response_json(response)
        # IP.21 returns an empty body when none of the requested tags exist
        if sql_response is None:
            logger.warning("Snapshot SQL endpoint returned empty response (unknown tags?)")
            return [], {}
        if is_no_data_result(sql_response):
            logger.warning("No data in snapshot SQL response (result reported no rows)")
            return [], {}

        snapshot_frame, snapshot_descriptions = self.parser.parse(
            sql_response,
            tags,
            include_status=include_status,
            snapshot_time=snapshot_time,
        )

        frames = []
        if not snapshot_frame.empty:
            frames.append(snapshot_frame)

        return frames, snapshot_descriptions
