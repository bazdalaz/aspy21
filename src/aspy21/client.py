"""Main client for interacting with Aspen InfoPlus.21 REST API."""

from __future__ import annotations

import functools
import hashlib
import hmac
import json
import logging
import math
import numbers
import os
import secrets
import threading
import uuid
import weakref
from typing import TYPE_CHECKING, Literal, overload

import httpx
import pandas as pd

from .cache import AspenCache, CacheConfig
from .errors import (
    AspenBrowseError,
    AspenError,
    AspenSqlError,
    is_no_data_result,
    sql_response_json,
)
from .models import IncludeFields, OutputFormat, ReaderType
from .query_builder import (
    MAX_NAME_LENGTH,
    SqlDefinitionQueryBuilder,
    SqlDescriptionQueryBuilder,
    SqlSearchQueryBuilder,
    effective_pattern,
    pattern_matcher,
    wall_clock_period,
)
from .retry import RETRY_STATUS_CODES, send
from .tag_types import TAG_TYPES, TagType, parse_definitions
from .utils import (
    check_timezone,
    chunked,
    localize_server_index,
    server_now,
    tag_key,
    to_server_time,
)

if TYPE_CHECKING:
    import ssl
    from datetime import tzinfo
    from typing import Self

    from httpx import Auth

    from .readers.base_reader import BaseReader

logger = logging.getLogger(__name__)

# Cache operations used for read() results (see _determine_cache_operation)
DEFAULT_TIMEOUT = 30.0  # seconds

_READ_CACHE_OPERATIONS = ("read_historical", "read_aggregates", "read_snapshot")

_AGGREGATE_TYPES = (ReaderType.AVG, ReaderType.MIN, ReaderType.MAX, ReaderType.RNG)


def _whole_number(value: object) -> int | None:
    """Return value as an int if it is a whole number, else None.

    Integers (numpy integers included) and finite whole-number floats (numpy floats
    included, e.g. 600.0 from timedelta.total_seconds()) are accepted; bools are not.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real):
        number = float(value)
        if math.isfinite(number) and number.is_integer():
            return int(number)
    return None


def _coerce_interval(interval: object) -> int | None:
    """Return interval as an int; raise ValueError unless it is None or a positive whole number."""
    if interval is None:
        return None
    number = _whole_number(interval)
    if number is None or number <= 0:
        raise ValueError(f"interval must be a positive whole number (seconds), got {interval!r}")
    return number


# Most tags one search asks the server for: Browse's default maximum
SEARCH_TAG_CAP = 10_000
# Tag names per SQL query when fetching descriptions for tags found through Browse
DESCRIPTION_CHUNK = 500


def _exact_first(results: list, tag: str, *, case_sensitive: bool) -> list:
    """Move results whose name equals tag to the front, keeping the order otherwise."""

    def is_exact(result: object) -> bool:
        name = result["name"] if isinstance(result, dict) else result
        return name == tag if case_sensitive else tag_key(name) == tag_key(tag)

    return sorted(results, key=lambda result: not is_exact(result))


def _warn_unexpected(
    kind: str, skipped: int, blank_descriptions: int, *, example: object = None
) -> None:
    """Log one warning for search results with a name or description that is not text."""
    if skipped or blank_descriptions:
        logger.warning(
            f"Unexpected {kind}s: skipped {skipped} without a text name, "
            f"read {blank_descriptions} non-text description(s) as empty"
            + (f", e.g. {example}" if example is not None else "")
        )


def _coerce_max_tags(max_tags: object) -> int | None:
    """Return max_tags as an int or None; raise ValueError unless None or a whole number >= 1."""
    if max_tags is None:
        return None
    number = _whole_number(max_tags)
    if number is None or number < 1:
        raise ValueError(f"max_tags must be a whole number of at least 1, got {max_tags!r}")
    return number


def _coerce_limit(limit: object) -> int:
    """Return limit as an int; raise ValueError unless it is a whole number of at least 1."""
    number = _whole_number(limit)
    if number is None or number < 1:
        raise ValueError(f"limit must be a whole number of at least 1, got {limit!r}")
    return number


@functools.cache
def _default_ssl_context() -> ssl.SSLContext:
    """Return the certificate-checking SSL context shared by all clients.

    httpx builds a new context for every client and loads the certifi bundle each time,
    which takes about 0.5 s on Windows. SSL_CERT_FILE and SSL_CERT_DIR are read when the
    first client is created.
    """
    return httpx.create_ssl_context()


# Sent by a call when the client has no auth: an explicit "no credentials", so auth
# that another thread sets on a shared http_client during the call is not used
_NO_AUTH = httpx.Auth()

# Key for the credential digests in cache keys. Random per process: the cache lives in
# memory, and a keyed digest stored in entry params cannot be cracked offline
_CREDENTIALS_KEY = secrets.token_bytes(32)

# One random token per Auth object or provided http_client, used in cache keys. Keyed by
# id() and checked against a weak reference, so objects that compare equal still get
# different tokens and a later object reusing a freed id does not inherit one
_object_tokens: dict[int, tuple[weakref.ref[object], str]] = {}
_object_tokens_lock = threading.Lock()


def _forget_object_token(key: int, ref: weakref.ref[object]) -> None:
    """Drop the token of a collected object (weakref callback, so no lock: see below)."""
    # Called during garbage collection, possibly while this thread holds the lock;
    # _object_token() checks the reference, so a stale entry is harmless anyway
    entry = _object_tokens.get(key)
    if entry is not None and entry[0] is ref:
        _object_tokens.pop(key, None)


def _object_token(obj: object) -> str:
    """Return the cache identity token of an Auth object or http_client."""
    key = id(obj)
    with _object_tokens_lock:
        entry = _object_tokens.get(key)
        if entry is not None and entry[0]() is obj:
            return entry[1]
        token = f"object:{uuid.uuid4().hex}"
        try:
            ref = weakref.ref(obj, functools.partial(_forget_object_token, key))
        except TypeError:
            # Cannot be weakly referenced: entries are not shared with other clients
            return token
        _object_tokens[key] = (ref, token)
        return token


def _basic_identity(user: str, password: str) -> str:
    """Return a keyed SHA-256 digest of basic auth credentials, never the password."""
    data = json.dumps([str(user), str(password)]).encode()
    return "basic:" + hmac.new(_CREDENTIALS_KEY, data, hashlib.sha256).hexdigest()


def _auth_identity(auth: Auth | tuple[str, str] | None) -> str | None:
    """Return the cache identity of an auth argument: a digest or an object token."""
    if auth is None:
        return None
    if isinstance(auth, tuple):
        return _basic_identity(*auth)
    return _object_token(auth)


def _split_url_credentials(base_url: str) -> tuple[str, tuple[str, str] | None]:
    """Split credentials in base_url (http://user:pass@host/...) off the URL.

    Returns the URL without them and the (user, password) tuple, or None if there are
    none, so the password never reaches log messages or cache keys.
    """
    url = httpx.URL(base_url)
    if not url.userinfo:
        return base_url, None
    stripped = str(url.copy_with(username=None, password=None))
    return stripped, (url.username, url.password)


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    """Return the scheme, host and port of a URL, with the default port filled in."""
    default_ports = {"http": 80, "https": 443}
    return (url.scheme, url.host, url.port or default_ports.get(url.scheme))


def _reject_str_tags(tags: object) -> None:
    """Raise ValueError for a single string, which would be read as one tag per character."""
    if isinstance(tags, str):
        # ValueError, like the other argument checks, so callers catch one exception type
        raise ValueError(  # noqa: TRY004
            f"tags must be a list of tag names, not a string; use [{tags!r}] for one tag"
        )


def _tag_list(tags: object) -> list[str]:
    """Return the tags argument of read() as a list of plain strings.

    Any iterable of names is accepted (list, pandas Index, numpy array, generator) and is
    iterated once.

    Raises:
        ValueError: If tags is a string or not iterable, or an item is not a non-empty string
    """
    _reject_str_tags(tags)
    try:
        items = list(tags)  # type: ignore[call-overload]
    except TypeError as e:
        kind = type(tags).__name__
        raise ValueError(f"tags must be a list of tag names, got {kind}") from e
    for item in items:
        if not isinstance(item, str) or not item:
            raise ValueError(f"tags must be non-empty strings, got {item!r}")
    # str.__str__ turns subclasses such as numpy.str_ into str
    return [str.__str__(item) for item in items]


def _unique_tags(tags: list[str]) -> list[str]:
    """Return tags without repeats, in order; names differing only in case are one tag.

    The first spelling of a tag is kept.
    """
    seen: set[str] = set()
    unique = []
    for tag in tags:
        key = tag_key(tag)
        if key not in seen:
            seen.add(key)
            unique.append(tag)
    if len(unique) < len(tags):
        logger.debug(f"Repeated tags read once: {len(tags)} names, {len(unique)} tags")
    return unique


def _reject_long_names(tags: list[str]) -> None:
    """Raise ValueError for a name longer than the width that queries select names with.

    Its rows would come back under a cut name, which matches no requested tag or a wrong one.
    """
    for tag in tags:
        if len(tag) > MAX_NAME_LENGTH:
            raise ValueError(
                f"Tag names can have at most {MAX_NAME_LENGTH} characters, "
                f"got {len(tag)}: {tag[:40]!r}..."
            )


def _reject_column_clash(tags: list[str], *, status: bool, description: bool) -> None:
    """Raise ValueError if a tag's status or description column is named like another tag.

    Args:
        tags: Requested tag names, as they will name the DataFrame columns
        status: Whether the DataFrame has "<tag>_status" columns
        description: Whether the DataFrame has "<tag>_description" columns
    """
    fields = [name for name, used in (("status", status), ("description", description)) if used]
    requested = set(tags)
    for tag in tags:
        for field in fields:
            column = f"{tag}_{field}"
            if column in requested:
                raise ValueError(
                    f"The {field} column of tag {tag!r} would have the name of the requested "
                    f"tag {column!r}; use output=JSON, or read the two tags in separate calls"
                )


def configure_logging(level: str | None = None) -> None:
    """Configure logging level for aspy21 library.

    Applies to every aspy21 module (client, readers, retries, cache), not only the client.

    Adds a handler that prints aspy21 messages to stderr in a timestamped format, unless
    the aspy21 logger already has a handler or the root logger has one (the application
    has configured logging, e.g. with ``logging.basicConfig()``): then messages reach the
    root handlers as before and only the level is set. Records always propagate to the
    root logger, so log files and error trackers keep receiving them.

    If the application configures root logging after this call, messages are printed
    twice. Applications that configure logging themselves can set the level directly
    instead: ``logging.getLogger("aspy21").setLevel(logging.INFO)``.

    Args:
        level: Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL).
               If None, reads from ASPEN_LOG_LEVEL environment variable.
               Defaults to WARNING if not set.
    """
    if level is None:
        level = os.getenv("ASPEN_LOG_LEVEL", "WARNING")

    numeric_level = getattr(logging, level.upper(), logging.WARNING)
    package_logger = logging.getLogger("aspy21")
    package_logger.setLevel(numeric_level)

    # The application's root handlers already print records, which propagate to them
    if not package_logger.handlers and not logging.getLogger().handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter(
            "%(asctime)s - %(name)s - %(levelname)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
        )
        handler.setFormatter(formatter)
        package_logger.addHandler(handler)


class AspenClient:
    """Client for Aspen InfoPlus.21 REST API.

    Provides methods to read historical and real-time process data from
    Aspen IP.21 historian via REST API with retries and pandas DataFrame output.
    A read() asks for the values of all its tags in one query, and asks for tags again
    only when the shared row limit cut them short.

    Supports context manager protocol for automatic resource cleanup.

    Thread safety: one client can serve several threads, and each read() or search()
    call sends all its requests with the auth it started with, even if another thread
    replaces the auth of a shared http_client meanwhile. Changing base_url, datasource
    or server_timezone while other threads use the client is not supported. As a
    best-effort guard, a call skips caching its result when it sees such a change, but
    it misses a change that is reverted before the call ends.
    """

    def __init__(
        self,
        base_url: str,
        *,
        auth: Auth | tuple[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        verify_ssl: bool = True,
        datasource: str | None = None,
        http_client: httpx.Client | None = None,
        cache: AspenCache | CacheConfig | bool | None = None,
        server_timezone: str | tzinfo | None = None,
        retries: int = 2,
    ) -> None:
        """Initialize the Aspen client.

        Args:
            base_url: URL of the ProcessData REST API, ending in AtProcessDataREST.dll,
                e.g. "https://server/ProcessData/AtProcessDataREST.dll"
            auth: Authentication as (username, password) tuple or httpx Auth object.
                  If None, no authentication is used. Credentials in base_url
                  (http://user:password@server/...) are removed from the URL, so they
                  never appear in log messages or cache keys, and used as the tuple
                  when auth is not given (auth takes precedence, as in httpx). With a
                  provided http_client they are sent when it has no auth of its own.
            timeout: Request timeout in seconds (default: 30.0)
            verify_ssl: Whether to verify SSL certificates (default: True)
            datasource: IP.21 datasource name, e.g. "IP21". Required: read() and
                search() raise ValueError without it.
            http_client: Optional httpx.Client instance. If None, creates a new client.
                        Useful for dependency injection and testing. When given,
                        timeout, verify_ssl and auth are not applied (a warning is
                        logged if they are passed); configure them on the httpx.Client.
            cache: Cache configuration:
                  - None: No caching (default)
                  - True: Enable caching with default config
                  - CacheConfig: Enable caching with custom config
                  - AspenCache: Use existing cache instance
            server_timezone: Time zone of the IP.21 server, e.g. "Europe/Berlin".
                IP.21 reads and returns timestamps in the server's local time.
                - None: Return naive server-local timestamps (default). Timezone-aware
                  start/end values are converted to this machine's local zone.
                - Zone name or tzinfo: Return timestamps in that zone, and convert
                  timezone-aware start/end values to it.
            retries: How many times to repeat a request after a transient failure
                (default: 2, so up to 3 attempts; 0 disables retries). Connection errors,
                connect timeouts and HTTP 429/502/503/504 are retried with exponential
                backoff (0.5s, 1s, ... up to 8s) or the server's Retry-After. Read
                timeouts, other HTTP errors and SQL errors are not retried.

        base_url, datasource, server_timezone and retries can be changed later by
        assigning the attribute; the new value applies to reads, searches and cache keys
        (a new base_url must not contain credentials, and when the credentials came
        from base_url it must stay on the same scheme, host and port).
        timeout, verify_ssl and auth are applied when the HTTP client is created:
        assigning them later has no effect on requests. Create a new client instead.

        A warning is logged when verify_ssl is False, and when credentials (auth,
        credentials from base_url, or a provided http_client's own auth) are sent over a
        plain http:// base_url, in clear text; also when base_url is changed to one.

        Raises:
            ValueError: If retries is negative or server_timezone is not a known zone
            TypeError: If cache is not None, a bool, a CacheConfig or an AspenCache

        Example:
            Using context manager with authentication:
                >>> with AspenClient(
                ...     "https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
                ...     auth=("user", "pass"),
                ...     datasource="IP21",
                ... ) as client:
                ...     data = client.read(
                ...         ["TAG1"], start="2025-01-01 00:00:00", end="2025-01-02 00:00:00"
                ...     )

            Searching for tags:
                >>> with AspenClient(
                ...     "https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
                ...     datasource="IP21",
                ... ) as client:
                ...     tags = client.search("TEMP*")

            With custom HTTP client (timeout, verify_ssl and auth are set on it):
                >>> http = httpx.Client(timeout=60.0, verify=False, auth=("user", "pass"))
                >>> aspen = AspenClient(
                ...     "https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
                ...     datasource="IP21",
                ...     http_client=http,
                ... )
        """
        base_url, url_credentials = _split_url_credentials(base_url)
        # Sent by a provided http_client that has no auth of its own, as httpx would
        self._url_credentials: tuple[str, str] | None = None
        # True when the credentials sent may come from base_url: the setter must then
        # not move them to another server
        self._credentials_from_url = False
        if url_credentials is not None:
            if http_client is not None:
                self._url_credentials = url_credentials
                self._credentials_from_url = True
            elif auth is not None:
                logger.warning("base_url contains credentials; ignored because auth is given")
            else:
                auth = url_credentials
                self._credentials_from_url = True
        # Readers are created below; the setters push later changes to them
        self._readers: list[BaseReader] = []
        self.base_url = base_url
        self.timeout = timeout
        self.verify_ssl = verify_ssl
        self.datasource = datasource
        self.auth = auth
        self.server_timezone = server_timezone
        self.retries = retries

        # Cached results are only shared with clients that send the same credentials.
        # Fixed for an own client; a provided one is checked each time (see
        # _credentials_identity), as its auth can be replaced
        self._auth_identity = _auth_identity(auth)

        self._fallback_auth = (
            httpx.BasicAuth(*self._url_credentials) if self._url_credentials else None
        )

        # Support dependency injection of HTTP client
        self._owns_client = http_client is None
        if http_client is None:
            verify = _default_ssl_context() if verify_ssl else False
            self._client = httpx.Client(timeout=timeout, verify=verify, auth=auth)
            if not verify_ssl:
                logger.warning("SSL certificate verification is disabled (verify_ssl=False)")
        else:
            self._client = http_client
            ignored = [
                name
                for name, passed in (
                    ("auth", auth is not None),
                    ("timeout", timeout != DEFAULT_TIMEOUT),
                    ("verify_ssl", verify_ssl is not True),
                )
                if passed
            ]
            if ignored:
                logger.warning(
                    f"{', '.join(ignored)} not applied to the provided http_client; "
                    "set them on the httpx.Client instead"
                )
        self._warn_if_clear_text()

        # Initialize cache
        if cache is None:
            self._cache: AspenCache | None = None
        elif isinstance(cache, bool):
            self._cache = AspenCache() if cache else None
        elif isinstance(cache, CacheConfig):
            self._cache = AspenCache(cache)
        elif isinstance(cache, AspenCache):
            self._cache = cache
        else:
            raise TypeError(
                f"cache must be None, bool, CacheConfig, or AspenCache, got {type(cache)}"
            )

        # Initialize reader strategies
        from .readers import (
            AggregatesReader,
            SnapshotReader,
            SqlHistoryReader,
        )

        reader_args = (self.base_url, self.datasource, self._client, self.server_timezone)
        fallback_auth = self._fallback_auth
        self._readers = [
            SnapshotReader(*reader_args, retries=self.retries, fallback_auth=fallback_auth),
            # Check aggregates before history
            AggregatesReader(*reader_args, retries=self.retries, fallback_auth=fallback_auth),
            SqlHistoryReader(*reader_args, retries=self.retries, fallback_auth=fallback_auth),
        ]

        logger.info(f"Initialized AspenClient for {self.base_url}")
        if self._owns_client:
            http_config = f"timeout={timeout}s, verify_ssl={verify_ssl}"
        else:
            # timeout, verify_ssl and auth arguments are not applied to a provided client
            http_config = f"provided http_client (timeout={self._client.timeout.read}s)"
        logger.debug(f"Config: {http_config}, datasource={datasource}, retries={retries}")
        if self._cache:
            logger.info(f"Cache enabled: {self._cache.get_stats()}")

    # base_url, datasource, server_timezone and retries are used by the readers as well
    # as by search() and the cache keys: the setters check the value like __init__ and
    # pass it on to every reader, so all of them use the same value. Changing them while
    # other threads use the client is not supported (see the class docstring).

    @property
    def base_url(self) -> str:
        """URL of the ProcessData REST API, without a trailing slash."""
        return self._base_url

    @base_url.setter
    def base_url(self, value: str) -> None:
        # Credentials in the URL are only taken apart at init, where they become auth;
        # the message leaves out the URL, which would show the password
        url = httpx.URL(value)
        if url.userinfo:
            raise ValueError(
                "base_url must not contain credentials when changed after creation; "
                "create a new client, or pass auth when creating it"
            )
        initialized = bool(self._readers)
        if (
            initialized
            and self._credentials_from_url
            and _origin(url) != _origin(httpx.URL(self._base_url))
        ):
            # The credentials from the original URL would be sent to the other server
            raise ValueError(
                "base_url cannot move to another server (scheme, host or port) when the "
                "credentials came from base_url; create a new client for that server"
            )
        self._base_url = value.rstrip("/")
        self._update_readers(base_url=self._base_url)
        if initialized:
            self._warn_if_clear_text()

    @property
    def datasource(self) -> str:
        """IP.21 datasource name; "" when not set."""
        return self._datasource

    @datasource.setter
    def datasource(self, value: str | None) -> None:
        self._datasource = value or ""  # Empty string = use server default
        self._update_readers(datasource=self._datasource)

    @property
    def server_timezone(self) -> str | tzinfo | None:
        """Time zone of the IP.21 server, as given."""
        return self._server_timezone

    @server_timezone.setter
    def server_timezone(self, value: str | tzinfo | None) -> None:
        check_timezone(value)
        self._server_timezone = value
        self._update_readers(server_timezone=value)

    @property
    def retries(self) -> int:
        """How many times a request is repeated after a transient failure."""
        return self._retries

    @retries.setter
    def retries(self, value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"retries must be a non-negative integer, got {value!r}")
        self._retries = value
        self._update_readers(retries=value)

    def _sends_credentials(self) -> bool:
        """Return True if requests carry credentials (auth or credentials from base_url)."""
        if self._owns_client:
            # auth includes credentials taken from base_url; fixed at creation
            return self._auth_identity is not None
        # A provided client sends its own auth, or else the base_url credentials
        return self._client.auth is not None or self._url_credentials is not None

    def _warn_if_clear_text(self) -> None:
        """Warn that credentials are sent unencrypted when base_url uses http://."""
        if self._sends_credentials() and httpx.URL(self.base_url).scheme == "http":
            logger.warning(
                "Credentials are sent in clear text: base_url uses http://, not https://"
            )

    def _update_readers(self, **settings: object) -> None:
        for reader in self._readers:
            for name, value in settings.items():
                setattr(reader, name, value)

    def __enter__(self) -> Self:
        """Enter context manager.

        Returns:
            self for use in with statement
        """
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        """Exit context manager and close connection.

        Args:
            exc_type: Exception type if an exception occurred
            exc_val: Exception value if an exception occurred
            exc_tb: Exception traceback if an exception occurred
        """
        self.close()

    def close(self) -> None:
        """Close the HTTP client connection.

        Note: Only closes the client if it was created by AspenClient.
        If a custom http_client was provided during initialization, it will not be closed.
        """
        if self._owns_client:
            self._client.close()

    def _is_historical_data(self, end: str | None) -> bool:
        """Check if the requested data is historical (in the past).

        Only historical data should be cached with long TTL, as it's immutable. Data
        ending within CacheConfig.historical_after seconds may still change and is not
        cached.

        Args:
            end: End timestamp string

        Returns:
            True if data is definitely in the past, False otherwise
        """
        if end is None:
            return False

        try:
            end_dt = to_server_time(end, self.server_timezone)
            # IP.21 archives values late (store-and-forward, compression), so only
            # reads ending before the settle margin are final
            margin = self._cache.config.historical_after if self._cache else 0
            return end_dt < (server_now(self.server_timezone) - pd.Timedelta(seconds=margin))
        except (ValueError, TypeError):
            # If we can't parse, assume not historical to be safe
            return False

    def _determine_cache_operation(
        self, read_type: ReaderType, start: str | None, end: str | None
    ) -> str:
        """Determine cache operation type based on read parameters.

        Args:
            read_type: Type of read operation
            start: Start timestamp
            end: End timestamp

        Returns:
            Cache operation string for TTL lookup
        """
        if start is None and end is None:
            return "read_snapshot"

        if read_type in (ReaderType.AVG, ReaderType.MIN, ReaderType.MAX, ReaderType.RNG):
            return "read_aggregates"

        return "read_historical"

    def _client_cache_identity(
        self, call_auth: tuple[Auth, str | None] | None = None
    ) -> dict[str, str | None]:
        """Return the server, datasource and credentials that cached results come from.

        A cache can be shared across clients, so keys must tell servers, datasources
        and users apart: results may depend on the user's permissions. Credentials are
        a keyed digest of a (user, password) tuple, or a token for an Auth object or
        provided http_client (shared only by clients using the same object), never the
        password itself.
        """
        return {
            "base_url": self.base_url,
            "datasource": self.datasource,
            "credentials": (call_auth or self._call_auth())[1],
        }

    def _credentials_identity(self) -> str | None:
        """Return the identity of the credentials requests are sent with now."""
        return self._call_auth()[1]

    def _call_auth(self) -> tuple[Auth, str | None]:
        """Return the auth to send with every request of one call, and its identity.

        The client's auth is read once, so the auth and the identity always match. A
        call passes this auth to each of its requests and builds its cache key from the
        identity: another thread replacing ``http_client.auth`` during the call changes
        neither what the call sends nor where its result is cached.

        A provided http_client is identified by its object and its current auth, so
        replacing ``http_client.auth`` (a new tuple becomes a new Auth object) changes
        the identity. Without auth of its own, credentials from base_url are sent.
        """
        client_auth = self._client.auth
        if self._owns_client:
            return (client_auth if client_auth is not None else _NO_AUTH), self._auth_identity
        if client_auth is not None:
            auth, sent = client_auth, _object_token(client_auth)
        elif self._fallback_auth is not None and self._url_credentials is not None:
            auth, sent = self._fallback_auth, _basic_identity(*self._url_credentials)
        else:
            auth, sent = _NO_AUTH, None
        return auth, f"{_object_token(self._client)}|{sent}"

    def _read_cache_key_params(
        self,
        *,
        tags: list[str],
        start: str | None,
        end: str | None,
        interval: int | None,
        read_type: ReaderType,
        include_status: bool,
        with_description: bool,
        limit: int,
        as_df: bool,
        call_auth: tuple[Auth, str | None] | None = None,
    ) -> dict:
        """Build the cache key parameters for a read() call.

        Every argument that changes the returned result must be part of the key.
        """
        return {
            # Serialized so tag order (which sets column order) is part of the key
            "tags": json.dumps(tags),
            "start": start,
            "end": end,
            "interval": interval,
            "read_type": read_type.value,
            "include_status": include_status,
            "with_description": with_description,
            "limit": limit,
            "as_df": as_df,
            # Read results are localized to the server time zone
            "server_timezone": str(self.server_timezone) if self.server_timezone else None,
            **self._client_cache_identity(call_auth),
        }

    def get_cache_stats(self) -> dict | None:
        """Get cache statistics.

        Returns:
            Dictionary with cache stats, or None if cache disabled: ``enabled``, ``size`` and
            ``max_size`` (number of entries), ``bytes`` (their estimated memory) and
            ``max_bytes``, ``hits``, ``misses``, ``total_requests`` and ``hit_rate_percent``
        """
        return self._cache.get_stats() if self._cache else None

    def clear_cache(self) -> int:
        """Clear all cached entries.

        The tag types that all clients in the process remember are forgotten as well, also
        when the cache is disabled; they are not counted.

        Returns:
            Number of entries cleared, or 0 if cache disabled
        """
        TAG_TYPES.clear()
        if self._cache:
            return self._cache.invalidate()
        return 0

    def invalidate_cache(
        self, tags: list[str] | None = None, start: str | None = None, end: str | None = None
    ) -> int:
        """Invalidate specific cache entries.

        With no arguments the whole cache is cleared, and the tag types that all clients in
        the process remember are forgotten (see clear_cache()). Otherwise cached read results
        from this client's server, datasource and credentials are removed when they
        match every argument given: any of their tags is in ``tags``, and their start
        and end equal ``start`` and ``end``. Start and end are compared as server times, so
        any string accepted by read() for the same instant matches.

        Args:
            tags: Tag names to invalidate, in any letter case (a list, not a single
                string). If None, entries for any tags match.
            start: Start timestamp to match. If None, any start matches.
            end: End timestamp to match. If None, any end matches.

        Returns:
            Number of entries invalidated

        Raises:
            ValueError: If tags is a string
        """
        _reject_str_tags(tags)
        if tags is None and start is None and end is None:
            return self.clear_cache()
        if not self._cache:
            return 0

        identity = self._client_cache_identity()
        # Tag names are case-insensitive, as in read()
        tag_set = {tag_key(tag) for tag in tags} if tags is not None else None
        start = to_server_time(start, self.server_timezone).isoformat() if start else None
        end = to_server_time(end, self.server_timezone).isoformat() if end else None

        def matches(operation: str, params: dict) -> bool:
            if operation not in _READ_CACHE_OPERATIONS:
                return False
            if any(params.get(k) != v for k, v in identity.items()):
                return False
            if tag_set is not None:
                cached_tags = params.get("tags")
                if not isinstance(cached_tags, str):
                    return False
                if not tag_set.intersection(tag_key(tag) for tag in json.loads(cached_tags)):
                    return False
            if start is not None and params.get("start") != start:
                return False
            return end is None or params.get("end") == end

        return self._cache.invalidate_where(matches)

    def _resolve_read_args(
        self,
        *,
        start: str | None,
        end: str | None,
        interval: float | None,
        limit: float,
        read_type: ReaderType,
    ) -> tuple[ReaderType, str | None, str | None, int | None, int]:
        """Check read arguments and resolve the read type and server-time range.

        Runs before the cache lookup and any request, so invalid calls never reach the
        cache or IP.21.

        Returns:
            The effective read type, start/end as ISO server-local times (end is the
            current time when only start is given), and interval and limit as ints

        Raises:
            ValueError: If an argument is invalid (see read())
        """
        interval = _coerce_interval(interval)
        limit = _coerce_limit(limit)

        if read_type == ReaderType.SNAPSHOT and (start is not None or end is not None):
            raise ValueError("SNAPSHOT reads current values; omit start and end")
        if start is None and end is not None:
            raise ValueError("end requires start; omit both to read current values")

        if start is None:
            if read_type != ReaderType.SNAPSHOT:
                logger.info("No start/end provided; defaulting to SNAPSHOT read")
            return ReaderType.SNAPSHOT, None, None, interval, limit

        tz = self.server_timezone
        # IP.21 interprets query times as server local time
        start_ts = to_server_time(start, tz)
        if end is None:
            end_ts = server_now(tz)
            logger.debug(f"End time not provided, using current time: {end_ts}")
        else:
            end_ts = to_server_time(end, tz)

        if end_ts < start_ts:
            raise ValueError(f"end ({end_ts}) is before start ({start_ts})")
        if read_type in _AGGREGATE_TYPES and interval is None:
            # Raises before any request if the period sent would be under 1 second
            wall_clock_period(start_ts.isoformat(), end_ts.isoformat())

        return read_type, start_ts.isoformat(), end_ts.isoformat(), interval, limit

    @overload
    def read(
        self,
        tags: list[str],
        *,
        start: str | None = None,
        end: str | None = None,
        interval: float | None = None,
        read_type: ReaderType = ReaderType.INT,
        include: IncludeFields = IncludeFields.NONE,
        limit: float = 100_000,
        output: Literal[OutputFormat.DATAFRAME],
    ) -> pd.DataFrame: ...

    @overload
    def read(
        self,
        tags: list[str],
        *,
        start: str | None = None,
        end: str | None = None,
        interval: float | None = None,
        read_type: ReaderType = ReaderType.INT,
        include: IncludeFields = IncludeFields.NONE,
        limit: float = 100_000,
        output: Literal[OutputFormat.JSON] = OutputFormat.JSON,
    ) -> list[dict]: ...

    @overload
    def read(
        self,
        tags: list[str],
        *,
        start: str | None = None,
        end: str | None = None,
        interval: float | None = None,
        read_type: ReaderType = ReaderType.INT,
        include: IncludeFields = IncludeFields.NONE,
        limit: float = 100_000,
        output: OutputFormat = OutputFormat.JSON,
    ) -> pd.DataFrame | list[dict]: ...

    def read(
        self,
        tags: list[str],
        *,
        start: str | None = None,
        end: str | None = None,
        interval: float | None = None,
        read_type: ReaderType = ReaderType.INT,
        include: IncludeFields = IncludeFields.NONE,
        limit: float = 100_000,
        output: OutputFormat = OutputFormat.JSON,
    ) -> pd.DataFrame | list[dict]:
        """Read process data for multiple tags.

        Args:
            tags: List of tag names to retrieve, or any other iterable of them, such as a
                pandas Index (not a single string). Each is a non-empty string. Case does
                not matter, as in IP.21; results use the names as given here. A tag listed
                more than once, also in a different case, is read once under its first
                spelling.
            start: Start timestamp (ISO format or compatible string). If start and end are
                both omitted, the current values are read (SNAPSHOT). Naive values are server
                local time; timezone-aware values are converted (see server_timezone).
            end: End timestamp (ISO format or compatible string). Defaults to the current
                time when only start is given.
            interval: Interval in seconds. For INT reads, the spacing of interpolated values;
                for AVG, MIN, MAX and RNG, the length of each aggregate period (without it,
                one value covers start to end). IP.21 stamps each aggregate at the end of
                its period. Whole seconds, above 0; a float must be a whole number (600.0).
                Leave it unset for RAW and SNAPSHOT reads.
            read_type: Type of data retrieval (default: INT)
                - RAW: Values as stored in the historian
                - INT: Interpolated values
                - SNAPSHOT: Current values (also used when start and end are omitted);
                  takes no start or end
                - AVG, MIN, MAX, RNG: Aggregates (average, minimum, maximum, max - min)
            include: Field inclusion options (default: NONE)
                - NONE: Include only timestamp and value
                - STATUS: Include status field. AVG, MIN, MAX and RNG values have none: a
                  warning is logged and no status is added
                - DESCRIPTION: Include description field
                - ALL: Include both status and description (see STATUS for aggregates)
            limit: Maximum number of rows to return per tag (default: 100000). A tag that
                reaches it logs a warning: its values after the last returned row are not
                read. For several tags, the tags cut short by the shared query are read
                again together in further queries. At least 1; a float must be a whole
                number (100.0).
            output: Output format (default: JSON)
                - JSON: Return as list of dictionaries
                - DATAFRAME: Return as pandas DataFrame

        Returns:
            Timestamps are naive server-local times, or timezone-aware when server_timezone
            is set.

            The definition of a tag decides the type of its values in RAW, INT and SNAPSHOT
            reads. IP_AnalogDef: numbers. IP_TextDef and IP_DiscreteDef: strings, also when
            the server sends digits or a JSON number (2 becomes "2"). The definitions are read
            with one extra request for all tags not known yet, and remembered until the
            process ends by all its clients with the same server, datasource and credentials;
            clear_cache() forgets them. If the server rejects that request, a warning is
            logged, the types of those tags are decided from their values (see below), the
            result is not cached, and the request is not sent again for 10 minutes. Aggregates
            are numbers and need no definitions.

            Values are stripped, as IP.21 pads them ("    52.8"). Nulls are missing. So are
            "", "nan" (any case) and a run of "?" ("????????", sent for a value IP.21 cannot
            format), except in RAW and INT reads of text and discrete tags, which keep them as
            text. In RAW and INT reads of analog tags a run of ">" or "<" is missing as well;
            a SNAPSHOT read returns it as text. A missing value is NaN in a DataFrame and has
            no JSON record. With include=STATUS or ALL, a missing value that has a status
            keeps its point: a JSON record with value None and the status, and the status next
            to the NaN value in a DataFrame. Any other text of an analog tag makes its
            values in that read text, also the numbers; missing values stay missing.

            For a tag of any other or no known definition the values decide: if all that are
            not missing are plain decimals, they become floats; otherwise the tag gets its
            values as stripped text ("" kept). A plain decimal is an optional sign and digits
            with an optional fraction ("52.8", "-3", ".5") with at most 15 significant digits,
            which a float holds exactly: no exponent ("1E5"), inf, thousands separator,
            leading zero before another digit ("007"), or longer digit string such as a
            20-digit batch ID. Values the server sends as JSON numbers keep their type.

            If at least 90% of the values of an analog or unknown tag were numbers but it is
            returned as text, a warning names the tag and a value that was not. Status and
            description values are returned unchanged.

            If output=DATAFRAME: pandas DataFrame indexed by time ("time"), sorted, with one
                column per tag that returned data. Tags without a value at a timestamp are
                NaN there. With include=STATUS or ALL, a "<tag>_status" column follows each
                tag; with DESCRIPTION or ALL, a "<tag>_description" column. When a tag has
                several values at one timestamp (RAW reads), each gets its own row, so the
                index can repeat. With DESCRIPTION or ALL, df.attrs["tag_descriptions"]
                maps tag names to descriptions; it is a subclass of dict, so pass
                dict(...) of it to code that accepts only the exact type, such as
                yaml.safe_dump. If one of these added columns would have
                the name of another requested tag (tags "PUMP" and "PUMP_status" with
                STATUS), ValueError is raised: use JSON, or read the tags separately.
            If output=JSON: List of dictionaries, one per value, sorted by time:
                - timestamp: ISO format timestamp string
                - tag: Tag name
                - value: Tag value: float for analog tags (int when the server sends
                  an integer), stripped str for text and discrete tags, None for a missing value
                  kept for its status (include=STATUS or ALL)
                - description: Tag description (when include=DESCRIPTION or ALL)
                - status: Status code (when include=STATUS or ALL)
            An empty DataFrame or list when no tag returned data.

        Raises:
            ValueError: If tags is empty, a string or not iterable, or holds anything but
                non-empty strings of at most 256 characters; if datasource is not set; if read_type,
                include or output is not a value of its enum (plain strings such as "RAW"
                are accepted); if end is given without start, or start or end with
                read_type=SNAPSHOT; if end is before start, or an aggregate read without
                interval covers less than 1 second; if interval is not a positive whole
                number or limit is not a whole number of at least 1; with
                output=DATAFRAME, if a status or description column would have the name
                of another requested tag
            AspenSqlError: If IP.21 rejects the query or returns an unexpected response (an
                AspenError, which is a ValueError)
            httpx.HTTPStatusError: For an HTTP error response, after any retries
            httpx.RequestError: For a connection failure or timeout, after any retries

        Example:
            >>> # JSON output (default)
            >>> data = client.read(
            ...     ["TEMP_201"],
            ...     start="2025-01-01 00:00:00",
            ...     end="2025-01-01 01:00:00",
            ... )
            >>> # Returns: [
            >>> #   {"timestamp": "2025-01-01T00:00:00", "tag": "TEMP_201", "value": 25.5},
            >>> #   ...
            >>> # ]

            >>> # 10-minute averages as a DataFrame with descriptions
            >>> df = client.read(
            ...     ["TEMP_201", "PRESS_201.PV"],
            ...     start="2025-01-01 00:00:00",
            ...     end="2025-01-01 01:00:00",
            ...     interval=600,
            ...     read_type=ReaderType.AVG,
            ...     include=IncludeFields.DESCRIPTION,
            ...     output=OutputFormat.DATAFRAME,
            ... )
        """
        return self._read_impl(
            _tag_list(tags),
            start=start,
            end=end,
            interval=interval,
            read_type=read_type,
            include=include,
            limit=limit,
            output=output,
        )

    def _read_impl(
        self,
        tags: list[str],
        *,
        start: str | None,
        end: str | None,
        interval: float | None,
        read_type: ReaderType,
        include: IncludeFields,
        limit: float,
        output: OutputFormat,
        call_auth: tuple[Auth, str | None] | None = None,
    ) -> pd.DataFrame | list[dict]:
        """read(), with the auth snapshot of the calling search() (see _call_auth)."""
        from .readers import DataFormatter
        from .readers.formatter import numeric_tag_values

        # Plain strings such as "RAW" are accepted; unknown values raise ValueError
        read_type = ReaderType(read_type)
        include = IncludeFields(include)
        output = OutputFormat(output)

        if not tags:
            raise ValueError("At least one tag is required")
        tags = _unique_tags(tags)
        _reject_long_names(tags)

        # Convert include enum to boolean flags for internal use
        include_status = include in (IncludeFields.STATUS, IncludeFields.ALL)
        with_description = include in (IncludeFields.DESCRIPTION, IncludeFields.ALL)

        # Convert output enum to boolean for internal use
        as_df = output == OutputFormat.DATAFRAME

        effective_read_type, start, end, interval, limit = self._resolve_read_args(
            start=start, end=end, interval=interval, limit=limit, read_type=read_type
        )

        is_aggregate = effective_read_type in _AGGREGATE_TYPES
        if is_aggregate and include_status:
            logger.warning(
                f"{effective_read_type.value} values have no status: include={include.value} "
                "adds no status to an aggregate read"
            )
        if as_df:
            _reject_column_clash(
                tags,
                status=include_status and not is_aggregate,
                description=with_description,
            )

        logger.debug(f"Tags: {tags}")
        logger.debug(f"Reader type: {effective_read_type.value}, Interval: {interval}")

        # The auth is read once: every request of this read sends it and the cache key
        # carries its identity, whatever other threads do to a shared http_client
        if call_auth is None:
            call_auth = self._call_auth()

        # Check cache before making API call (only for historical data). The key params
        # are built once, here, and used for the lookup and the store. base_url,
        # datasource and server_timezone can still change from another thread while the
        # read runs; the store checks them again.
        def build_cache_key_params() -> dict:
            return self._read_cache_key_params(
                tags=tags,
                start=start,
                end=end,
                interval=interval,
                read_type=effective_read_type,
                include_status=include_status,
                with_description=with_description,
                limit=limit,
                as_df=as_df,
                call_auth=call_auth,
            )

        cache_key_params: dict | None = None
        cache_operation = ""
        if self._cache and self._is_historical_data(end):
            cache_operation = self._determine_cache_operation(effective_read_type, start, end)
            cache_key_params = build_cache_key_params()
            cached_result = self._cache.get(cache_operation, **cache_key_params)
            if cached_result is not None:
                logger.debug(f"Cache hit for {cache_operation}")
                return cached_result

        # Require datasource for historical reads (RAW, INT, MIN, MAX, AVG, RNG)
        if start is not None and end is not None and not self.datasource:
            message = "Datasource is required for historical reads. "
            message += "Please set datasource when creating AspenClient: "
            message += "AspenClient(base_url=..., datasource='your_datasource')"
            raise ValueError(message)

        # Another thread may change the settings during the read: the definitions must come
        # from the server and datasource that the values come from
        identity = (self.base_url, self.datasource, call_auth[1])

        # Select appropriate reader strategy
        for reader in self._readers:
            if reader.can_handle(effective_read_type, start, end):
                frames, tag_descriptions = reader.read(
                    tags=tags,
                    start=start,
                    end=end,
                    interval=interval,
                    read_type=effective_read_type,
                    include_status=include_status,
                    max_rows=limit,
                    with_description=with_description,
                    auth=call_auth[0],
                )
                break
        else:
            raise ValueError(f"No reader available for read_type={effective_read_type}")

        frames = [localize_server_index(frame, self.server_timezone) for frame in frames]
        # The definition of each tag tells its type. Aggregates are numbers for every tag
        types: dict[str, TagType] = {}
        types_complete = True
        if not is_aggregate:
            with_data = {column for frame in frames for column in frame.columns}
            types, types_complete = self._read_tag_types(
                [tag for tag in tags if tag in with_data], identity, call_auth[0]
            )
        # Numeric tags as numbers, text tags as stripped text (the server pads values)
        frames = numeric_tag_values(
            frames,
            tags,
            {tag: types[tag_key(tag)] for tag in tags if tag_key(tag) in types},
            history=start is not None,
        )

        # Format output using formatter
        result = DataFormatter.format_output(
            frames=frames,
            tags=tags,
            tag_descriptions=tag_descriptions,
            as_df=as_df,
            include_status=include_status,
            with_description=with_description,
        )

        # Cache the result if enabled
        # Only cache historical data with long TTL to avoid caching current values.
        # Empty results are not cached: they may be transient (e.g. data not yet archived).
        if self._cache and cache_key_params is not None and len(result) > 0:
            # Not cached if a setting changed during the read: the requests may have
            # been sent with either value
            if not types_complete:
                # A later read may get the definitions, and other types with them
                logger.debug(f"Not caching {cache_operation} result: tag types unavailable")
            elif build_cache_key_params() != cache_key_params:
                logger.debug(
                    f"Not caching {cache_operation} result: base_url, datasource or "
                    "server_timezone changed during the read"
                )
            else:
                self._cache.set(cache_operation, result, **cache_key_params)
                logger.debug(f"Cached result for {cache_operation}")

        return result

    def _read_tag_types(
        self, tags: list[str], identity: tuple[str, str, str | None], auth: Auth
    ) -> tuple[dict[str, TagType], bool]:
        """Return the types of tags by their definition, asking IP.21 for the unknown ones.

        The types are remembered for all clients in the process that use the same server,
        datasource and credentials (see tag_types), so a tag is asked for once, not on every
        read. All unknown tags go into one request.

        Args:
            tags: Tag names
            identity: Server URL, datasource and credentials identity the values came from
            auth: Auth to send (see _call_auth)

        Returns:
            Types by ``tag_key(name)``, without the tags the server does not know, and
            whether every tag has one. If the server rejects the look-up, or its reply has
            rows without any definition field, a warning is logged and it is not sent again
            for 10 minutes

        Raises:
            httpx.HTTPStatusError: For HTTP 429, 502, 503 or 504 after any retries; any other
                error status counts as a rejection, as the data request has worked
            httpx.RequestError: For a connection failure or timeout, after any retries
        """
        base_url, datasource, _ = identity
        types = TAG_TYPES.get(identity, map(tag_key, tags))
        unknown = [tag for tag in tags if tag_key(tag) not in types]
        if not unknown:
            return types, True
        if TAG_TYPES.is_rejected(identity):
            logger.debug(f"Tag definitions unavailable: {len(unknown)} tag(s) not looked up")
            return types, False

        xml = SqlDefinitionQueryBuilder().build(tags=unknown, datasource=datasource)
        logger.debug(f"POST {base_url}/SQL (definitions of {len(unknown)} tags)")
        logger.debug(f"SQL query XML: {xml}")
        generation = TAG_TYPES.generation
        try:
            response = send(
                self._client,
                "POST",
                f"{base_url}/SQL",
                retries=self.retries,
                auth=auth,
                content=xml,
                headers={"Content-Type": "text/xml"},
            )
            records = sql_response_json(response)
            # An empty body means that the server knows none of the tags
            no_rows = records is None or is_no_data_result(records)
            found = {} if no_rows else parse_definitions(records)
        except (AspenSqlError, httpx.HTTPStatusError) as e:
            if (
                isinstance(e, httpx.HTTPStatusError)
                and e.response.status_code in RETRY_STATUS_CODES
            ):
                raise
            if TAG_TYPES.reject(identity):
                logger.warning(
                    f"Tag definitions unavailable, types of tags are decided from their values: {e}"
                )
            return types, False
        asked = {tag_key(tag) for tag in unknown}
        found = {key: tag_type for key, tag_type in found.items() if key in asked}
        TAG_TYPES.add(identity, found, generation)
        # A tag without a definition has just returned data, so a later look-up may find it
        return {**types, **found}, len(found) == len(asked)

    def _search_by_sql(
        self,
        description: str,
        tag_pattern: str = "*",
        max_results: int = 10000,
        return_desc: bool = True,
        case_sensitive: bool = False,
        auth: Auth | None = None,
    ) -> list[dict[str, str]] | list[str]:
        """Search for tags by description using SQL endpoint.

        This is an internal method that uses the Aspen SQL endpoint to search
        by tag description (ip_description field) and optionally by tag name.
        The SQL WHERE clause filters with LIKE, which matches a superset when a
        pattern holds a literal % or _; the rows are then filtered client-side
        with the exact pattern rule (see ``pattern_matcher()``).

        Args:
            description: Description pattern (* and ? wildcards; substring match
                        when it has neither). Matched case-insensitively client-side.
            tag_pattern: Tag name pattern, same rule. Use "*" for all tags.
            max_results: Maximum number of results to return (default: 10000)
            return_desc: Return dicts with name and description instead of names
            case_sensitive: Match the tag name pattern case-sensitively
            auth: Auth to send (see _call_auth); the client's current auth if None

        Returns:
            List of dictionaries with 'name' and 'description' keys

        Raises:
            ValueError: If datasource is not configured
            AspenSqlError: If IP.21 reports an error, or the response is not JSON or does
                not have the expected structure
        """
        if not self.datasource:
            message: str = "Datasource is required for SQL search. "
            message += "Please set datasource when creating AspenClient: "
            message += "AspenClient(base_url=..., datasource='your_datasource')"
            raise ValueError(message)
        if auth is None:
            auth = self._call_auth()[0]

        # Build XML query for SQL endpoint
        builder = SqlSearchQueryBuilder()
        xml = builder.build(
            datasource=self.datasource,
            description=description,
            tag_pattern=tag_pattern,
            max_results=max_results,
        )

        logger.debug(f"SQL query XML: {xml}")

        sql_url = f"{self.base_url}/SQL"
        logger.info(f"SQL request: POST {sql_url}")

        try:
            response = send(
                self._client,
                "POST",
                sql_url,
                retries=self.retries,
                auth=auth,
                content=xml,
                headers={"Content-Type": "text/xml"},
            )
            logger.debug(f"Response status: {response.status_code}")

            data = sql_response_json(response)
            if data is None:
                logger.warning("SQL search returned an empty response")
                return []
            logger.debug(f"SQL response type: {type(data).__name__}")
            if is_no_data_result(data):
                logger.info("SQL search returned 0 results")
                return []

            # Parse SQL response format
            # Expected: {"data": [{"g": "...", "r": "D", "cols": [...], "rows": [{"fld": [...]}]}]}
            if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                logger.debug(f"Full response: {data}")
                raise AspenSqlError(
                    f"Unexpected SQL search response: no 'data' list in {type(data).__name__}"
                )

            data_array = data["data"]
            if not data_array:
                logger.info("SQL search returned 0 results")
                return []

            # Get first result set
            result_set = data_array[0]
            if not isinstance(result_set, dict):
                kind = type(result_set).__name__
                raise AspenSqlError(f"Unexpected SQL search response: result set is {kind}")

            # Get rows array
            rows = result_set.get("rows") or []
            if not rows:
                logger.info("SQL search returned 0 results")
                return []

            logger.debug(f"Found {len(rows)} rows in SQL response")

            name_matches = pattern_matcher(tag_pattern, case_sensitive=case_sensitive)
            description_matches = pattern_matcher(description)
            results = []
            invalid_rows = []
            blank_descriptions = 0
            full_width = 0
            for row in rows:
                # fld is an array of {"i": index, "v": value}: name, then description
                fields = row.get("fld") if isinstance(row, dict) else None
                if (
                    not isinstance(fields, list)
                    or len(fields) < 2
                    or not all(isinstance(field, dict) for field in fields[:2])
                ):
                    invalid_rows.append(row)
                    continue

                tag_name = fields[0].get("v")
                if not isinstance(tag_name, str):
                    invalid_rows.append(row)
                    continue
                tag_desc = fields[1].get("v")
                if tag_desc is None:
                    tag_desc = ""
                elif not isinstance(tag_desc, str):
                    blank_descriptions += 1
                    tag_desc = ""

                if not (name_matches(tag_name) and description_matches(tag_desc)):
                    continue
                full_width += len(tag_name) >= MAX_NAME_LENGTH

                if return_desc:
                    results.append({"name": tag_name, "description": tag_desc})
                else:
                    results.append(tag_name)

            _warn_unexpected(
                "search row",
                len(invalid_rows),
                blank_descriptions,
                example=invalid_rows[0] if invalid_rows else None,
            )

            if full_width:
                # A longer name comes back cut to this length; the reply does not tell which
                logger.warning(
                    f"{full_width} tag name(s) found have {MAX_NAME_LENGTH} characters, the most "
                    "a search by description returns; longer names are cut"
                )

            logger.info(f"Found {len(results)} matching tags via SQL")
            return results[:max_results]

        except Exception as e:
            logger.debug(f"SQL search failed: {type(e).__name__}: {e}")
            raise

    def _fetch_descriptions(self, names: list[str], auth: Auth) -> dict[str, str]:
        """Return the descriptions (ip_description) of tags, keyed by ``tag_key(name)``.

        Browse entries carry no description, so search() fetches them through the SQL
        endpoint: one query per DESCRIPTION_CHUNK names. A tag the server does not return
        is missing from the result, and so is a tag whose name holds "]]>" (it cannot be
        sent inside the query's CDATA section) or is longer than MAX_NAME_LENGTH.

        Args:
            names: Tag names
            auth: Auth to send (see _call_auth)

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
        sql_url = f"{self.base_url}/SQL"
        invalid_rows: list[object] = []
        blank_descriptions = 0
        for chunk in chunked(names, DESCRIPTION_CHUNK):
            xml = builder.build(tags=chunk, datasource=self.datasource)
            logger.info(f"SQL request: POST {sql_url} (descriptions of {len(chunk)} tags)")
            logger.debug(f"SQL query XML: {xml}")
            response = send(
                self._client,
                "POST",
                sql_url,
                retries=self.retries,
                auth=auth,
                content=xml,
                headers={"Content-Type": "text/xml"},
            )
            data = sql_response_json(response)
            if data is None or is_no_data_result(data):
                logger.info("Description query returned no rows")
                continue
            if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                raise AspenSqlError(
                    f"Unexpected description response: no 'data' list in {type(data).__name__}"
                )
            if not data["data"]:
                continue
            result_set = data["data"][0]
            if not isinstance(result_set, dict):
                kind = type(result_set).__name__
                raise AspenSqlError(f"Unexpected description response: result set is {kind}")
            for row in result_set.get("rows") or []:
                # fld is an array of {"i": index, "v": value}: name, then description
                fields = row.get("fld") if isinstance(row, dict) else None
                if (
                    not isinstance(fields, list)
                    or len(fields) < 2
                    or not all(isinstance(field, dict) for field in fields[:2])
                    or not isinstance(fields[0].get("v"), str)
                ):
                    invalid_rows.append(row)
                    continue
                desc = fields[1].get("v")
                if desc is not None and not isinstance(desc, str):
                    blank_descriptions += 1
                    desc = None
                descriptions[tag_key(fields[0]["v"])] = desc or ""
        _warn_unexpected(
            "description row",
            len(invalid_rows),
            blank_descriptions,
            example=invalid_rows[0] if invalid_rows else None,
        )
        return descriptions

    @overload
    def search(
        self,
        tag: str = "*",
        *,
        description: str | None = None,
        case_sensitive: bool = False,
        limit: float = 10_000,
        max_tags: float | None = None,
        start: str,
        end: str | None = None,
        interval: float | None = None,
        read_type: ReaderType = ReaderType.INT,
        include: IncludeFields = IncludeFields.NONE,
        output: Literal[OutputFormat.DATAFRAME],
    ) -> pd.DataFrame: ...

    @overload
    def search(
        self,
        tag: str = "*",
        *,
        description: str | None = None,
        case_sensitive: bool = False,
        limit: float = 10_000,
        max_tags: float | None = None,
        start: str,
        end: str | None = None,
        interval: float | None = None,
        read_type: ReaderType = ReaderType.INT,
        include: IncludeFields = IncludeFields.NONE,
        output: Literal[OutputFormat.JSON] = OutputFormat.JSON,
    ) -> list[dict]: ...

    @overload
    def search(
        self,
        tag: str = "*",
        *,
        description: str | None = None,
        case_sensitive: bool = False,
        limit: float = 10_000,
        max_tags: float | None = None,
        start: None = None,
        end: str | None = None,
        interval: float | None = None,
        read_type: ReaderType = ReaderType.INT,
        include: Literal[IncludeFields.NONE, IncludeFields.STATUS] = IncludeFields.NONE,
        output: OutputFormat = OutputFormat.JSON,
    ) -> list[str]: ...

    @overload
    def search(
        self,
        tag: str = "*",
        *,
        description: str | None = None,
        case_sensitive: bool = False,
        limit: float = 10_000,
        max_tags: float | None = None,
        start: None = None,
        end: str | None = None,
        interval: float | None = None,
        read_type: ReaderType = ReaderType.INT,
        include: Literal[IncludeFields.DESCRIPTION, IncludeFields.ALL],
        output: OutputFormat = OutputFormat.JSON,
    ) -> list[dict]: ...

    @overload
    def search(
        self,
        tag: str = "*",
        *,
        description: str | None = None,
        case_sensitive: bool = False,
        limit: float = 10_000,
        max_tags: float | None = None,
        start: str | None = None,
        end: str | None = None,
        interval: float | None = None,
        read_type: ReaderType = ReaderType.INT,
        include: IncludeFields = IncludeFields.NONE,
        output: OutputFormat = OutputFormat.JSON,
    ) -> pd.DataFrame | list[dict] | list[str]: ...

    def search(
        self,
        tag: str = "*",
        *,
        description: str | None = None,
        case_sensitive: bool = False,
        limit: float = 10_000,
        max_tags: float | None = None,
        # Read parameters (optional, triggers hybrid mode when start is provided)
        start: str | None = None,
        end: str | None = None,
        interval: float | None = None,
        read_type: ReaderType = ReaderType.INT,
        include: IncludeFields = IncludeFields.NONE,
        output: OutputFormat = OutputFormat.JSON,
    ) -> pd.DataFrame | list[dict] | list[str]:
        """Search for tags by name pattern and/or description, optionally reading their data.

        This method operates in two modes:

        1. **Search-only mode** (no start parameter):
           Searches for tags matching the pattern and returns tag metadata.

        2. **Hybrid mode** (start parameter provided):
           Searches for tags, then reads their data for the specified time range.

        Pattern rule (tag and description):
        - '*' matches any number of characters
        - '?' matches exactly one character
        - Every other character is literal, including '%' and '_'
        - A pattern without '*' or '?' matches as a substring ("FIC_101" finds
          "XFIC_101.PV"); a pattern with wildcards is used as written ("pump*"
          means starts with "pump", "*pump" ends with it)

        When description parameter is provided, uses the SQL endpoint, filtering
        both tag name and description server-side. Otherwise uses the Browse
        endpoint for tag name only. On both, the results are then filtered
        client-side with the rule above. Because the server's row limit also
        counts rows the client filter drops, a search can return fewer than
        `limit` tags even when more match. On description searches the server's
        LIKE filters first, so if the server compares case, a pattern in another
        case than the stored text finds nothing whatever `case_sensitive` says.
        For a pattern without wildcards, tags whose name equals the pattern come
        first, so `search("FIC101", limit=1)` returns FIC101 when it exists. To
        make that possible, such a search asks the server for at least 10000 tags,
        even when `limit` is small. The server cuts its answer at max(10000, limit)
        (or max_tags) before the exact match is moved first, so with more matches
        than that the exact tag can be missing. The same applies when the server
        matches more than the pattern and the client filters: a tag-name pattern
        with ? (sent to Browse as *), and a description search pattern with a
        literal _ or %. The client keeps the right names, but only among the
        first max(10000, limit) the server returned.
        This holds in hybrid mode too: `search("FIC101", start=...)` reads every
        tag containing FIC101. To read one known tag, use read(), or pass
        max_tags=1 (the exact match comes first).

        Args:
            tag: Tag name pattern with wildcards (e.g., "TEMP*", "?AI_10?", "*" for all tags).
                 Defaults to "*" (all tags).
            description: Description pattern to filter by (pattern rule above; a
                         substring match by default). Compared case-insensitively by the
                         client; whether the server's LIKE ignores case is not guaranteed.
                         When provided, uses SQL endpoint for server-side search.
            case_sensitive: Whether tag name matching is case-sensitive (default: False),
                           on both endpoints. IP.21 stores tag names upper case, so with
                           True a lower-case pattern finds nothing on such servers.
            limit: In search-only mode: max number of tags to return (default: 10000).
                   In hybrid mode: max number of rows read per tag (default: 10000, while
                   read() defaults to 100000). It no longer caps the tags read: use
                   max_tags. At least 1; a float must be a whole number.
            max_tags: Hybrid mode only: max number of tags read (default: None, up to
                   10000). At least 1, a float must be a whole number; raises ValueError
                   without start.
            start: Start timestamp for data retrieval. When provided, triggers hybrid mode.
            end: End timestamp for data retrieval. If omitted, defaults to current time.
                Requires start.
            interval: Interval in seconds for INT and aggregate reads (see read()). Whole
                seconds; a float must be a whole number.
            read_type: Type of data retrieval in hybrid mode (default: INT); see read().
            include: Field inclusion options (default: NONE).
                    In search-only mode, DESCRIPTION or ALL returns descriptions with
                    the tag names (a tag name search fetches them with one extra SQL
                    request per 500 tags; if that request fails, e.g. without SQL
                    rights, the tags are returned with empty descriptions, a warning is
                    logged and the result is not cached). In hybrid mode, the fields
                    added to the data (see read()).
            output: Output format in hybrid mode (default: JSON).
                   - JSON: Return as list of dictionaries
                   - DATAFRAME: Return as pandas DataFrame

        Returns:
            **Search-only mode (no start):**
            - If include=NONE or STATUS: List of tag name strings
            - If include=DESCRIPTION or ALL: List of dicts with 'name' and 'description'

            **Hybrid mode (with start):**
            - If output=JSON: List of dictionaries with timestamp, tag, value, and optional fields
            - If output=DATAFRAME: pandas DataFrame with time index and tag columns
            - An empty list or DataFrame when no tags match

        Raises:
            ValueError: If datasource is not configured; if read_type, include or output is
                not a value of its enum (plain strings such as "DESCRIPTION" are accepted);
                if limit is not a whole number of at least 1; if end is given without start; in
                hybrid mode, for the invalid read arguments listed in read(). Raised before
                any request, except when a status or description column of a DataFrame
                would have the name of another tag found, or a tag found by name (without
                description) has a name longer than 256 characters: that is only known after
                the search, and raised before the data is read
            AspenBrowseError: If the Browse endpoint (tag-only search) reports an error or
                returns an unexpected response (a ValueError subclass)
            AspenSqlError: If IP.21 reports an error for a description search or the read,
                or returns an unexpected response
            httpx.HTTPStatusError: For an HTTP error response, after any retries
            httpx.RequestError: For a connection failure or timeout, after any retries

        Example:
            >>> # Search-only: Find temperature tags (returns tag names)
            >>> tag_names = client.search(tag="TEMP*")
            >>> # Returns: ["TEMP_101", "TEMP_102", ...]
            >>>
            >>> # Search-only: Get tags with descriptions
            >>> tags = client.search(tag="TEMP*", include=IncludeFields.DESCRIPTION)
            >>> # Returns: [{"name": "TEMP_101", "description": "Reactor temp"}, ...]
            >>>
            >>> # Hybrid mode: Search and read data
            >>> data = client.search(
            ...     tag="TEMP*",
            ...     start="2025-01-01 00:00:00",
            ...     end="2025-01-01 01:00:00"
            ... )
            >>> # Returns: [{"timestamp": "...", "tag": "TEMP_101", "value": 25.5}, ...]
            >>>
            >>> # Hybrid mode with DataFrame output
            >>> df = client.search(
            ...     tag="TEMP*",
            ...     start="2025-01-01 00:00:00",
            ...     output=OutputFormat.DATAFRAME
            ... )
            >>> # Returns: DataFrame with time index and TEMP_* columns
        """
        import urllib.parse

        # Plain strings such as "DESCRIPTION" are accepted; unknown values raise ValueError
        read_type = ReaderType(read_type)
        include = IncludeFields(include)
        output = OutputFormat(output)

        if not self.datasource:
            raise ValueError(
                "Datasource is required for search. "
                "Please set datasource when creating AspenClient: "
                "AspenClient(base_url=..., datasource='your_datasource')"
            )

        limit = _coerce_limit(limit)
        max_tags = _coerce_max_tags(max_tags)
        if start is None:
            if end is not None:
                raise ValueError("end requires start; give start to read data for the tags")
            if max_tags is not None:
                raise ValueError(
                    "max_tags applies to hybrid mode (with start); use limit to cap a search"
                )
        else:
            # Hybrid mode: check the read arguments before searching. Only for checking:
            # the read resolves them again (an omitted end becomes the time of the read,
            # and an aggregate's period is worked out from that end, not this one)
            self._resolve_read_args(
                start=start, end=end, interval=interval, limit=limit, read_type=read_type
            )

        # Determine if we need descriptions for search results
        need_descriptions = include in (IncludeFields.DESCRIPTION, IncludeFields.ALL)

        logger.info(
            f"Searching tags: pattern={tag}, description={description}, "
            f"hybrid_mode={start is not None}"
        )

        # The auth is read once for the search requests and the cache key (see read())
        call_auth = self._call_auth()

        # Try cache for search-only mode (hybrid mode caching is handled by read()). The
        # key params are built once and used for the lookup and the store (see read())
        def build_cache_key_params() -> dict:
            return {
                "tag": tag,
                "description": description,
                "need_descriptions": need_descriptions,
                "case_sensitive": case_sensitive,
                "limit": limit,
                **self._client_cache_identity(call_auth),
            }

        cache_key_params: dict | None = None
        if self._cache and start is None:
            cache_key_params = build_cache_key_params()
            cached_result = self._cache.get("search", **cache_key_params)
            if cached_result is not None:
                logger.debug("Cache hit for search")
                return cached_result

        # In hybrid mode limit is rows per tag; max_tags caps the tags read
        tag_limit = limit if start is None else (max_tags or SEARCH_TAG_CAP)
        # A pattern without wildcards is a substring search: ask for the full cap so an
        # exact match is not cut off by other matches, put exact matches first, then cut
        substring = "*" not in tag and "?" not in tag
        # When the server matches a superset of the pattern, the client filter can drop
        # rows the server counted, so ask for the full cap and cut on the client. That is
        # a substring search on both endpoints, a ? sent to Browse as *, and a literal _
        # or % that SQL LIKE treats as a wildcard
        wide = max(SEARCH_TAG_CAP, tag_limit)
        sql_superset = substring or any(c in p for p in (tag, description or "") for c in "_%")
        sql_limit = wide if sql_superset else tag_limit
        browse_limit = wide if substring or "?" in tag else tag_limit

        # Step 1: Search for tags
        # If description is provided, use SQL endpoint for efficient server-side search
        if description:
            search_results = self._search_by_sql(
                description=description,
                tag_pattern=tag,
                max_results=sql_limit,
                return_desc=need_descriptions,
                case_sensitive=case_sensitive,
                auth=call_auth[0],
            )
        else:
            # Use Browse endpoint for tag name search
            from typing import Any

            results: list[Any] = []

            # Build query parameters
            params = {
                "dataSource": self.datasource,
                # Browse matches neither substrings nor ?: send the pattern wrapped in
                # *...* when it has no wildcards, with ? widened to *. The server then
                # returns a superset, and the client filter below keeps the result exact
                "tag": effective_pattern(tag).replace("?", "*"),
                "max": browse_limit,
                "getTrendable": 0,
            }

            # Construct Browse endpoint URL with manually encoded query string
            encoded_params = urllib.parse.urlencode(params, safe="*", quote_via=urllib.parse.quote)
            browse_url = f"{self.base_url}/Browse?{encoded_params}"

            logger.info(f"Browse request: GET {browse_url}")
            logger.debug(f"Query params: {params}")

            try:
                response = send(
                    self._client,
                    "GET",
                    browse_url,
                    retries=self.retries,
                    auth=call_auth[0],
                )
                logger.debug(f"Response status: {response.status_code}")

                try:
                    data = response.json()
                except ValueError as e:
                    message = f"Browse response is not JSON: {response.text[:200]!r}"
                    raise AspenBrowseError(message) from e

                # Check for API error response
                if isinstance(data, dict) and isinstance(data.get("data"), dict):
                    data_obj = data["data"]

                    # Check for error in result
                    if "result" in data_obj:
                        result = data_obj["result"]
                        if isinstance(result, dict) and result.get("er", 0) != 0:
                            error_msg = result.get("es", "Unknown error")
                            raise AspenBrowseError(f"Browse API error: {error_msg}")

                    # Check if tags key exists
                    if "tags" not in data_obj:
                        logger.warning("No 'tags' key in response - search returned no results")
                        tags_data = []
                    else:
                        tags_data = data_obj["tags"]
                        if not isinstance(tags_data, list):
                            raise AspenBrowseError(
                                f"Unexpected Browse response: 'tags' is {type(tags_data).__name__}"
                            )
                else:
                    # Not an empty result: reporting "no tags" would hide a broken response
                    raise AspenBrowseError(f"Unexpected Browse response: {str(data)[:200]}")

                name_matches = pattern_matcher(tag, case_sensitive=case_sensitive)
                invalid = 0
                blank_descriptions = 0
                for tag_entry in tags_data:
                    if not isinstance(tag_entry, dict):
                        raise AspenBrowseError(
                            f"Unexpected Browse response: tag entry is {type(tag_entry).__name__}"
                        )
                    tag_name = tag_entry.get("t")
                    if not isinstance(tag_name, str):
                        invalid += 1
                        continue
                    # "m" is the map type, not a description. Browse sends no
                    # description ("n" is read in case a server does); the rest are
                    # fetched through SQL below
                    tag_desc = tag_entry.get("n")
                    if tag_desc is None:
                        tag_desc = ""
                    elif not isinstance(tag_desc, str):
                        blank_descriptions += 1
                        tag_desc = ""

                    if not name_matches(tag_name):
                        continue

                    if need_descriptions:
                        results.append({"name": tag_name, "description": tag_desc})
                    else:
                        results.append(tag_name)

                _warn_unexpected("Browse tag", invalid, blank_descriptions)
                logger.info(f"Found {len(results)} matching tags")
                search_results = results

            except Exception as e:
                logger.debug(f"Browse search failed: {type(e).__name__}: {e}")
                raise

        if substring:
            search_results = _exact_first(search_results, tag, case_sensitive=case_sensitive)
        search_results = search_results[:tag_limit]

        # Browse returns no descriptions: fetch them for the returned tags. Not in hybrid
        # mode, where only the names are used and read() fetches the descriptions. The
        # search itself worked, so a failed description query (no SQL rights, an HTTP
        # error status, an IP.21 error) leaves the descriptions empty and is not cached;
        # connection errors still propagate
        descriptions_failed = False
        if not description and need_descriptions and start is None:
            entries: list[dict[str, str]] = search_results  # type: ignore[assignment]
            missing = [entry["name"] for entry in entries if not entry["description"]]
            if missing:
                try:
                    found = self._fetch_descriptions(missing, call_auth[0])
                except (AspenError, httpx.HTTPStatusError) as e:
                    logger.warning(f"Tag descriptions unavailable: {type(e).__name__}: {e}")
                    found = {}
                    descriptions_failed = True
                for entry in entries:
                    if not entry["description"]:
                        entry["description"] = found.get(tag_key(entry["name"]), "")

        # Step 2: If no start time, return search results (search-only mode)
        if start is None:
            # Cache search results (metadata doesn't change often). Empty results are not
            # cached: the tags may be created shortly
            if self._cache and cache_key_params is not None and search_results:
                if descriptions_failed:
                    logger.debug("Not caching search results: tag descriptions unavailable")
                elif build_cache_key_params() != cache_key_params:
                    logger.debug(
                        "Not caching search results: base_url or datasource changed "
                        "during the search"
                    )
                else:
                    self._cache.set("search", search_results, **cache_key_params)
                    logger.debug("Cached search results")

            return search_results

        # Step 3: Hybrid mode - extract tag names and read data
        if not search_results:
            logger.info("No tags found, returning empty result")
            # Return appropriate empty structure based on output format
            if output == OutputFormat.DATAFRAME:
                return pd.DataFrame()
            return []

        # Extract tag names from search results
        if isinstance(search_results[0], dict):
            tag_names = [t["name"] for t in search_results]  # type: ignore[index]
        else:
            tag_names = search_results  # type: ignore[assignment]

        logger.info(f"Reading data for {len(tag_names)} tags")

        # Read the found tags with the same auth as the search, so the rows come from
        # the user whose search found the tags
        return self._read_impl(
            tags=tag_names,
            start=start,
            end=end,
            interval=interval,
            read_type=read_type,
            include=include,
            limit=limit,
            output=output,
            call_auth=call_auth,
        )
