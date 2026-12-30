"""Finding tags for search(): the Browse and SQL requests and the parsing of their replies."""

from __future__ import annotations

import urllib.parse
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import httpx

from .errors import (
    AspenBrowseError,
    AspenError,
    AspenSqlError,
    is_no_data_result,
    sql_response_json,
)
from .log_text import get_logger, shorten
from .query_builder import (
    MAX_NAME_LENGTH,
    SqlDescriptionQueryBuilder,
    SqlSearchQueryBuilder,
    effective_pattern,
    pattern_matcher,
)
from .retry import failure_reason, send
from .utils import chunked, tag_key

# These requests are part of search(): their messages carry the name of the client
logger = get_logger("aspy21.client")

# Most tags one search asks the server for: Browse's default maximum
SEARCH_TAG_CAP = 10_000
# Tags asked for beyond max_tags: some of those found can have a name that cannot be read
SPARE_TAGS = 100
# Tag names per SQL query when fetching descriptions for tags found through Browse
DESCRIPTION_CHUNK = 500

# A tag found by a search: its name and description ("" when there is none)
FoundTag = tuple[str, str]


def _encode(params: Iterable[tuple[str, str | int]]) -> str:
    """Encode a query. The * of a pattern stays: the server does not read %2A as one."""
    return urllib.parse.urlencode(list(params), safe="*", quote_via=urllib.parse.quote)


@dataclass(frozen=True)
class SearchServer:
    """The server a search asks, and how its requests are sent."""

    http_client: httpx.Client
    base_url: str
    datasource: str
    retries: int
    auth: httpx.Auth  # sent with every request of the call, see AspenClient._call_auth

    @property
    def sql_url(self) -> str:
        """URL of the SQL endpoint."""
        return f"{self.base_url}/SQL"

    def browse(self, params: dict[str, str | int]) -> httpx.Response:
        """Send a query to the Browse endpoint, repeating it after transient failures."""
        url = f"{self.base_url}/Browse"
        logger.info(f"Browse request: GET {url}?{shorten(_encode(params.items()), 500)}")
        logger.debug(f"Query params: {params}")
        # httpx would replace the query with the default params of the client, or encode the *
        defaults = self.http_client.params.multi_items()
        others = [(name, value) for name, value in defaults if name not in params]
        query = _encode([*params.items(), *others]).encode("ascii")
        return send(
            self.http_client,
            "GET",
            url,
            retries=self.retries,
            auth=self.auth,
            raw_query=query,
        )

    def post_sql(self, xml: str) -> httpx.Response:
        """Send a query to the SQL endpoint, repeating it after transient failures."""
        return send(
            self.http_client,
            "POST",
            self.sql_url,
            retries=self.retries,
            auth=self.auth,
            content=xml,
            headers={"Content-Type": "text/xml"},
        )


def find_tags(
    server: SearchServer,
    tag: str,
    description: str | None,
    *,
    limit: int,
    case_sensitive: bool,
) -> list[FoundTag]:
    """Return the first limit tags that match the patterns, exact matches of tag first.

    Args:
        server: Server to ask
        tag: Tag name pattern
        description: Description pattern: searches through SQL instead of Browse
        limit: Most tags to return
        case_sensitive: Match the tag name pattern case-sensitively

    Raises:
        AspenBrowseError: If a search by name fails (see browse_tags())
        AspenSqlError: If a search by description fails (see search_by_description())
    """
    # A pattern without wildcards is a substring search: ask for the full cap so an
    # exact match is not cut off by other matches, put exact matches first, then cut
    substring = "*" not in tag and "?" not in tag
    # When the server matches a superset of the pattern, the client filter can drop
    # rows the server counted, so ask for the full cap and cut on the client: a ? sent
    # to Browse as *, and letters compared with case_sensitive, because Browse ignores
    # case and LIKE may, and a description pattern that does not start with *, see
    # description_condition(). Otherwise SQL LIKE gets the exact pattern
    drops_case = case_sensitive and any(c.lower() != c.upper() for c in tag)
    anchored = bool(description) and not effective_pattern(description or "").startswith("*")
    wide = substring or drops_case or anchored or ("?" in tag and not description)
    max_results = max(SEARCH_TAG_CAP, limit) if wide else limit

    if description:
        found = search_by_description(
            server, description, tag, max_results=max_results, case_sensitive=case_sensitive
        )
    else:
        found = browse_tags(server, tag, max_results=max_results, case_sensitive=case_sensitive)
    if substring:
        found = _exact_first(found, tag, case_sensitive=case_sensitive)
    return found[:limit]


def add_descriptions(server: SearchServer, found: list[FoundTag]) -> tuple[list[FoundTag], bool]:
    """Fetch the descriptions that are missing from the tags found.

    The search itself worked, so a failed description query (no SQL rights, an HTTP error
    status, an IP.21 error) leaves the descriptions empty; connection errors still propagate.

    Returns:
        The tags with their descriptions, and False if the query failed
    """
    missing = [name for name, description in found if not description]
    if not missing:
        return found, True
    complete = True
    try:
        fetched = fetch_descriptions(server, missing)
    except (AspenError, httpx.HTTPStatusError) as e:
        logger.warning(f"Tag descriptions unavailable: {failure_reason(e)}")
        logger.debug(f"Description request failed: {e}")
        fetched = {}
        complete = False
    return [(name, text or fetched.get(tag_key(name), "")) for name, text in found], complete


def _exact_first(found: list[FoundTag], tag: str, *, case_sensitive: bool) -> list[FoundTag]:
    """Move results whose name equals tag to the front, keeping the order otherwise."""

    def is_exact(name: str) -> bool:
        return name == tag if case_sensitive else tag_key(name) == tag_key(tag)

    return sorted(found, key=lambda result: not is_exact(result[0]))


def _warn_unexpected(kind: str, skipped: int, blank_descriptions: int) -> None:
    """Log one warning for search results with a name or description that is not text."""
    if skipped or blank_descriptions:
        logger.warning(
            f"Unexpected {kind}s: skipped {skipped} without a text name, "
            f"read {blank_descriptions} non-text description(s) as empty"
        )


def _has_data_list(payload: object) -> bool:
    """Whether a SQL reply has the "Original" format: {"data": [result set, ...]}."""
    return isinstance(payload, dict) and isinstance(payload.get("data"), list)


def _result_rows(payload: Any, kind: str) -> list:
    """Return the rows of the first result set of a SQL reply in the "Original" format.

    Expected: {"data": [{"g": "...", "r": "D", "cols": [...], "rows": [{"fld": [...]}]}]}

    Args:
        payload: Decoded reply that is not a "no data" result (see is_no_data_result)
        kind: What the reply answers, for the error messages

    Raises:
        AspenSqlError: If the reply does not have the expected structure
    """
    if not _has_data_list(payload):
        raise AspenSqlError(
            f"Unexpected {kind} response: no 'data' list in {type(payload).__name__}"
        )
    result_set = payload["data"][0]
    if not isinstance(result_set, dict):
        raise AspenSqlError(
            f"Unexpected {kind} response: result set is {type(result_set).__name__}"
        )
    rows = result_set.get("rows", [])
    if not isinstance(rows, list):
        raise AspenSqlError(f"Unexpected {kind} response: 'rows' is {type(rows).__name__}")
    return rows


def _parse_rows(rows: list, kind: str) -> tuple[list[FoundTag], int, int]:
    """Return the name and description of each row of a SQL reply.

    Args:
        rows: Rows with an array "fld" of {"i": index, "v": value}: name, then description
        kind: What the reply answers, for the error messages

    Returns:
        Names and descriptions, the number of rows without a text name, which are left out,
        and the number of descriptions that are not text (read as "", like a missing one)

    Raises:
        AspenSqlError: If a row does not have the expected structure, or if no row has a name.
            A row with nothing but a name is a tag without a description
    """
    found: list[FoundTag] = []
    nameless = blank_descriptions = 0
    for row in rows:
        fields = row.get("fld") if isinstance(row, dict) else None
        if (
            not isinstance(fields, list)
            or not fields
            or not all(isinstance(field, dict) for field in fields[:2])
        ):
            raise AspenSqlError(f"Unexpected {kind} response: row without 'fld' list of fields")
        # A single field with the index 1 is the description of a row without a name
        only_description = len(fields) == 1 and fields[0].get("i") == 1
        if only_description or not isinstance(fields[0].get("v"), str):
            nameless += 1
            continue
        description = fields[1].get("v") if len(fields) > 1 else None
        if description is not None and not isinstance(description, str):
            blank_descriptions += 1
            description = None
        found.append((fields[0]["v"], description or ""))
    if rows and not found:
        raise AspenSqlError(f"Unexpected {kind} response: no row has a tag name")
    return found, nameless, blank_descriptions


def search_by_description(
    server: SearchServer, description: str, tag: str, *, max_results: int, case_sensitive: bool
) -> list[FoundTag]:
    """Search for tags by description (ip_description), and name, through the SQL endpoint.

    The SQL WHERE clause filters with LIKE; the rows are then filtered client-side with
    the exact pattern rule (see ``pattern_matcher()``).

    Args:
        server: Server to ask
        description: Description pattern (* and ? wildcards; substring match when it has
            neither). Matched case-insensitively client-side, with and without the
            blanks at the start of a description.
        tag: Tag name pattern, same rule. Use "*" for all tags.
        max_results: Maximum number of results
        case_sensitive: Match the tag name pattern case-sensitively

    Raises:
        AspenSqlError: If IP.21 reports an error, or the response is not JSON or does
            not have the expected structure
    """
    xml = SqlSearchQueryBuilder().build(
        datasource=server.datasource,
        description=description,
        tag_pattern=tag,
        max_results=max_results,
    )
    logger.debug(f"SQL query XML: {xml}")
    logger.info(f"SQL request: POST {server.sql_url}")

    try:
        response = server.post_sql(xml)
        logger.debug(f"Response status: {response.status_code}")

        data = sql_response_json(response)
        if data is None:
            logger.info("SQL search returned 0 results")
            return []
        logger.debug(f"SQL response type: {type(data).__name__}")
        if is_no_data_result(data):
            logger.info("SQL search returned 0 results")
            return []
        if not _has_data_list(data):
            logger.debug(f"Response content (first 500 chars): {response.text[:500]}")
        rows = _result_rows(data, "SQL search")
        if not rows:
            logger.info("SQL search returned 0 results")
            return []
        logger.debug(f"Found {len(rows)} rows in SQL response")

        parsed, nameless, blank_descriptions = _parse_rows(rows, "SQL search")
        name_matches = pattern_matcher(tag, case_sensitive=case_sensitive)
        description_matches = pattern_matcher(description)
        # Some descriptions start with a blank, which nobody sees: "pump*" finds " Pump 1"
        found = [
            (name, text)
            for name, text in parsed
            if name_matches(name)
            and (description_matches(text) or description_matches(text.lstrip()))
        ]

        _warn_unexpected("search row", nameless, blank_descriptions)
        full_width = sum(len(name) >= MAX_NAME_LENGTH for name, _ in found)
        if full_width:
            # A longer name comes back cut to this length; the reply does not tell which
            logger.warning(
                f"{full_width} tag name(s) found have {MAX_NAME_LENGTH} characters, the most "
                "a search by description returns; longer names are cut"
            )

        logger.info(f"Found {len(found)} matching tags via SQL")
        return found[:max_results]

    except Exception as e:
        logger.debug(f"SQL search failed: {type(e).__name__}: {e}")
        raise


def _browse_entries(response: httpx.Response) -> list:
    """Return the tag entries of a Browse reply.

    Raises:
        AspenBrowseError: If the reply reports an error or does not have the expected
            structure
    """
    try:
        data = response.json()
    except ValueError as e:
        message = f"Browse response is not JSON: {response.text[:200]!r}"
        raise AspenBrowseError(message) from e
    except RecursionError as e:
        raise AspenBrowseError("Unexpected Browse response: nested too deeply") from e

    # Not an empty result: reporting "no tags" would hide a broken response
    unexpected = f"Unexpected Browse response: {response.text[:200]}"
    if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
        raise AspenBrowseError(unexpected)
    data_obj = data["data"]

    result = data_obj.get("result")
    if isinstance(result, dict) and result.get("er", 0) != 0:
        message = result.get("es")
        message = message if message and isinstance(message, str) else "Unknown error"
        raise AspenBrowseError(f"Browse API error: {message}")

    if "tags" not in data_obj:
        if not isinstance(result, dict) or "er" not in result:
            # A search without a match reports success: {"result": {"er": 0, ...}}
            raise AspenBrowseError(unexpected)
        logger.debug("No 'tags' key in response: nothing found")
        return []
    entries = data_obj["tags"]
    if not isinstance(entries, list):
        raise AspenBrowseError(f"Unexpected Browse response: 'tags' is {type(entries).__name__}")
    return entries


def browse_tags(
    server: SearchServer, tag: str, *, max_results: int, case_sensitive: bool
) -> list[FoundTag]:
    """Search for tags by name through the Browse endpoint.

    Args:
        server: Server to ask
        tag: Tag name pattern (* and ? wildcards; substring match when it has neither)
        max_results: Most tags the server is asked for
        case_sensitive: Match the pattern case-sensitively

    Raises:
        AspenBrowseError: If Browse reports an error or returns an unexpected response
    """
    params: dict[str, str | int] = {
        "dataSource": server.datasource,
        # Browse matches neither substrings nor ?: send the pattern wrapped in
        # *...* when it has no wildcards, with ? widened to *. The server then
        # returns a superset, and the client filter below keeps the result exact
        "tag": effective_pattern(effective_pattern(tag).replace("?", "*")),
        "max": max_results,
        "getTrendable": 0,
    }
    try:
        response = server.browse(params)
        logger.debug(f"Response status: {response.status_code}")

        name_matches = pattern_matcher(tag, case_sensitive=case_sensitive)
        found: list[FoundTag] = []
        invalid = 0
        blank_descriptions = 0
        entries = _browse_entries(response)
        for entry in entries:
            if not isinstance(entry, dict):
                raise AspenBrowseError(
                    f"Unexpected Browse response: tag entry is {type(entry).__name__}"
                )
            name = entry.get("t")
            if not isinstance(name, str):
                invalid += 1
                continue
            # "m" is the map type, not a description. Browse sends no description ("n" is
            # read in case a server does); fetch_descriptions() gets the rest through SQL
            description = entry.get("n")
            if description is not None and not isinstance(description, str):
                blank_descriptions += 1
                description = None
            if name_matches(name):
                found.append((name, description or ""))

        if invalid and invalid == len(entries):
            raise AspenBrowseError("Unexpected Browse response: no entry has a tag name")
        _warn_unexpected("Browse tag", invalid, blank_descriptions)
        logger.info(f"Found {len(found)} matching tags")
        return found

    except Exception as e:
        logger.debug(f"Browse search failed: {type(e).__name__}: {e}")
        raise


def fetch_descriptions(server: SearchServer, names: list[str]) -> dict[str, str]:
    """Return the descriptions (ip_description) of tags, keyed by ``tag_key(name)``.

    Browse entries carry no description, so search() fetches them through the SQL
    endpoint: one query per DESCRIPTION_CHUNK names. A tag the server does not return
    is missing from the result, and so is a tag whose name holds "]]>" (it cannot be
    sent inside the query's CDATA section) or is longer than MAX_NAME_LENGTH.

    Args:
        server: Server to ask
        names: Tag names

    Returns:
        Descriptions by tag key; a non-text description is read as ""

    Raises:
        AspenSqlError: If IP.21 reports an error, or the response is not JSON or does
            not have the expected structure
        httpx.HTTPStatusError: If the server answers with an HTTP error status
    """
    descriptions: dict[str, str] = {}
    # A name holding the CDATA terminator cannot be sent in the query; it gets ""
    unsendable = [name for name in names if "]]>" in name]
    if unsendable:
        logger.debug(f"Not querying descriptions of {len(unsendable)} tag(s) with ']]>'")
        names = [name for name in names if "]]>" not in name]
    # The row of such a name would come back under a cut name, which can be another tag's
    too_long = sum(len(name) > MAX_NAME_LENGTH for name in names)
    if too_long:
        logger.warning(
            f"No descriptions for {too_long} tag(s) with names longer than "
            f"{MAX_NAME_LENGTH} characters"
        )
        names = [name for name in names if len(name) <= MAX_NAME_LENGTH]
    builder = SqlDescriptionQueryBuilder()
    nameless = blank_descriptions = 0
    for chunk in chunked(names, DESCRIPTION_CHUNK):
        xml = builder.build(tags=chunk, datasource=server.datasource)
        logger.info(f"SQL request: POST {server.sql_url} (descriptions of {len(chunk)} tags)")
        logger.debug(f"SQL query XML: {xml}")
        data = sql_response_json(server.post_sql(xml))
        if data is None or is_no_data_result(data):
            logger.info("Description query returned no rows")
            continue
        found, skipped, blank = _parse_rows(_result_rows(data, "description"), "description")
        nameless += skipped
        blank_descriptions += blank
        descriptions.update((tag_key(name), description) for name, description in found)
    _warn_unexpected("description row", nameless, blank_descriptions)
    return descriptions
