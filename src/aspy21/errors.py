"""Exceptions and error detection for Aspen REST API responses."""

from __future__ import annotations

from itertools import compress, repeat
from operator import contains
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx


class AspenError(ValueError):
    """Raised when IP.21 reports an error in a response body.

    IP.21 reports most errors with HTTP 200, so they are detected from the response body.
    Catch this class to handle errors from every endpoint. It is a ValueError subclass,
    so existing ValueError handlers keep working.
    """


class AspenSqlError(AspenError):
    """Raised when the IP.21 SQL endpoint reports an error.

    Every request but a search by tag name goes to it. Also raised when a SQL response does not
    have the expected structure.
    """


class AspenBrowseError(AspenError):
    """Raised when the IP.21 Browse endpoint (tag name search) reports an error.

    Also raised when a Browse response does not have the expected structure.
    """


def raise_for_sql_error(payload: object) -> None:
    """Raise AspenSqlError if a SQL endpoint response contains an error.

    Recognized formats:
        - [{"AtPD_ErrorCode": ..., "AtPD_ErrorString": "..."}]  (response="Record")
        - {"data": [{"r": "E", "ec": <code>, "es": "..."}]}  (response="Original")
        - {"data": [{"result": {"er": <non-zero>, "es": "..."}}]}
        - {"data": {"result": {"er": <non-zero>, "es": "..."}}}
        - Either error object at the top level or inside "data" (an object or an array)

    Args:
        payload: Parsed JSON response

    Raises:
        AspenSqlError: If the response contains an error, or is a list with anything but
            records in it
    """
    candidates: list[object] = []
    if isinstance(payload, list):
        # A reply can have more than 100,000 records: no Python code runs per record
        others = set(map(type, payload)) - {dict}
        if others:
            kinds = ", ".join(sorted(kind.__name__ for kind in others))
            message = f"Unexpected SQL response: expected records, got {kinds}"
            # The cause sets a strange reply apart from an error that the server reports
            raise AspenSqlError(message) from TypeError(kinds)
        # An error is a record of its own, alone or among rows
        errors = compress(payload, map(contains, payload, repeat("AtPD_ErrorCode")))
        candidates = [next(errors, None), *payload[:1], *payload[-1:]]
    elif isinstance(payload, dict):
        candidates = [payload]
        data = payload.get("data")
        if isinstance(data, dict):
            candidates.append(data)
        elif isinstance(data, list):
            candidates.extend(data)

    for item in candidates:
        if not isinstance(item, dict):
            continue
        if "AtPD_ErrorCode" in item:
            message = item.get("AtPD_ErrorString") or f"error code {item['AtPD_ErrorCode']}"
            raise AspenSqlError(f"SQL API error: {message}")
        if item.get("r") == "E" or item.get("ec", 0) != 0:
            message = item.get("es") or item.get("aes") or f"error code {item.get('ec')}"
            raise AspenSqlError(f"SQL API error: {message}")
        result = item.get("result")
        if isinstance(result, dict) and result.get("er", 0) != 0:
            raise AspenSqlError(f"SQL API error: {result.get('es') or 'Unknown error'}")


def is_no_data_result(payload: object) -> bool:
    """Return True for a response that reports success and no rows.

    That is {"data": []}, or a result object reporting no error without rows, e.g.
    {"data": {"result": {"er": 0}}}, the shape the Browse endpoint uses for "no results":
    {"result": {"er": 0}} at the top level or in "data" (a dict, or a list of them). Call
    it after raise_for_sql_error.
    """
    if not isinstance(payload, dict):
        return False
    data = payload.get("data")
    if isinstance(data, list) and not data:
        return True
    candidates: list[object] = [payload]
    if isinstance(data, dict):
        candidates.append(data)
    elif isinstance(data, list):
        candidates.extend(data)
    items = [item for item in candidates if isinstance(item, dict)]
    success = any(
        isinstance(item.get("result"), dict) and item["result"].get("er", 0) == 0 for item in items
    )
    return success and not any(item.get("rows") for item in items)


def sql_response_json(response: httpx.Response) -> object | None:
    """Decode a SQL endpoint response and raise any error it reports.

    IP.21 returns an empty HTTP 200 body when a query has no data (e.g. a tag without
    values in the range); that is returned as None for the caller to treat as no data.

    Args:
        response: Successful HTTP response from the SQL endpoint

    Returns:
        Parsed JSON, or None for an empty body

    Raises:
        AspenSqlError: If the body is not JSON or is nested too deeply, reports an error, or
            is a list with anything but records in it
    """
    if not response.content or response.headers.get("content-length") == "0":
        return None
    try:
        payload = response.json()
        raise_for_sql_error(payload)
    except AspenSqlError:
        raise
    except ValueError as e:
        message = f"SQL endpoint returned non-JSON response: {response.text[:200]!r}"
        raise AspenSqlError(message) from e
    except RecursionError as e:
        raise AspenSqlError("Unexpected SQL response: nested too deeply") from e
    return payload
