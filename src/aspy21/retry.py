"""Retrying of transient HTTP failures."""

from __future__ import annotations

import math
import re
import time
from typing import Any

import httpx
from tenacity import (
    RetryCallState,
    Retrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from .log_text import get_logger

logger = get_logger(__name__)

# Server responses that usually succeed when repeated. 500 is left out: it reports a
# server-side failure, which repeating the same request rarely fixes.
RETRY_STATUS_CODES = frozenset({429, 502, 503, 504})

# Network failures that usually succeed when repeated. Read timeouts are left out: a query
# slow enough to time out is likely to time out again, and repeating it adds server load.
RETRY_EXCEPTIONS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
)

BACKOFF_INITIAL = 0.5  # seconds before the first retry; doubles on each retry
BACKOFF_MAX = 8.0  # longest wait between retries
RETRY_AFTER_MAX = 30.0  # longest wait honored from a Retry-After header

_backoff = wait_exponential(multiplier=BACKOFF_INITIAL, min=BACKOFF_INITIAL, max=BACKOFF_MAX)


def _sleep(seconds: float) -> None:
    """Wait between attempts (replaced in tests)."""
    time.sleep(seconds)


def _is_transient(exc: BaseException) -> bool:
    """Return True if a failed request is worth repeating."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRY_STATUS_CODES
    return isinstance(exc, RETRY_EXCEPTIONS)


def _retry_after(exc: BaseException | None) -> float | None:
    """Return the wait in seconds requested by a Retry-After header, if any."""
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    value = exc.response.headers.get("Retry-After", "")
    try:
        seconds = float(value)
    except ValueError:
        # HTTP-date values are rare for these responses; fall back to backoff
        return None
    if not math.isfinite(seconds):
        # "nan" and "inf" parse as floats but are not usable waits
        return None
    return min(max(seconds, 0.0), RETRY_AFTER_MAX)


def _wait(state: RetryCallState) -> float:
    """Wait as long as the server asked, otherwise back off exponentially."""
    exc = state.outcome.exception() if state.outcome else None
    retry_after = _retry_after(exc)
    return retry_after if retry_after is not None else _backoff(state)


def failure_reason(exc: BaseException | None) -> str:
    """Return what a warning says about a failed request: its HTTP status, or the error type.

    The text of the error is for the caller. It can hold a part of a web page or of a reply,
    which do not belong into a log.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


def _without_query(url: str) -> str:
    """Return a URL without its query, fragment and credentials."""
    return re.sub(r"//[^/]*@", "//", re.split(r"[?#]", url, maxsplit=1)[0])


def _remove_queries(exc: httpx.HTTPStatusError) -> None:
    """Remove the queries of the URLs from the text of an error.

    They can hold a key from the default params of the client, or a login ticket.
    """
    text = str(exc)
    urls = {exc.response.headers.get("location", ""), str(exc.request.url)} - {""}
    # The longer one first: the other can be a part of it, and would leave the rest of its query
    for url in sorted(urls, key=len, reverse=True):
        text = text.replace(url, _without_query(url))
    exc.args = (text,)


def _log_retry(state: RetryCallState) -> None:
    exc = state.outcome.exception() if state.outcome else None
    wait = state.next_action.sleep if state.next_action else 0.0
    logger.warning(
        f"Request failed ({failure_reason(exc)}), retry {state.attempt_number} in {wait:.1f}s"
    )


def send(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    retries: int,
    auth: httpx.Auth | None = None,
    fallback_auth: httpx.Auth | None = None,
    raw_query: bytes | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """Send a request, repeating it after transient failures.

    Args:
        client: HTTP client to send the request with
        method: HTTP method, e.g. "GET" or "POST"
        url: Request URL
        retries: How many times to repeat a request that failed transiently (0 = never)
        auth: Sent with every attempt in place of the client's auth, so all attempts
            use the same credentials even if the client's auth is replaced meanwhile
        fallback_auth: Sent when the client has no auth of its own: credentials taken
            from base_url for a provided http_client
        raw_query: Encoded query, sent as it is in place of the one that httpx builds from
            the URL and the default params of the client
        **kwargs: Passed to httpx.Client.request()

    Returns:
        A successful (2xx/3xx) response

    Raises:
        httpx.HTTPStatusError: For an error response, after any retries. Its text holds the URL
            without the query
        httpx.RequestError: For a failed request, after any retries
    """

    if auth is not None:
        kwargs["auth"] = auth
    elif fallback_auth is not None and client.auth is None:
        kwargs["auth"] = fallback_auth

    def attempt() -> httpx.Response:
        if raw_query is None:
            response = client.request(method, url, **kwargs)
        else:
            # What client.request() does, with the URL corrected in between
            options = dict(kwargs)
            send_auth = options.pop("auth", httpx.USE_CLIENT_DEFAULT)
            request = client.build_request(method, url, **options)
            request.url = request.url.copy_with(query=raw_query)
            response = client.send(request, auth=send_auth)
        # The body has been read, but the response and its used network stream refer to each
        # other: without this line, large replies stay in memory until the garbage collector runs
        response.stream = httpx.ByteStream(b"")
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as e:
            _remove_queries(e)
            raise
        return response

    retrying = Retrying(
        stop=stop_after_attempt(retries + 1),
        wait=_wait,
        retry=retry_if_exception(_is_transient),
        before_sleep=_log_retry,
        sleep=lambda seconds: _sleep(seconds),
        reraise=True,
    )
    return retrying(attempt)
