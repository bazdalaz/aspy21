"""Main client for interacting with Aspen InfoPlus.21 REST API."""

from __future__ import annotations

import functools
import json
import logging
import numbers
import os
import ssl
from typing import TYPE_CHECKING, Any, Literal, overload

import httpx
import numpy as np
import pandas as pd

from .arguments import (
    _check_pattern,
    _coerce_interval,
    _coerce_limit,
    _coerce_max_tags,
    _reject_column_clash,
    _reject_long_names,
    _tag_list,
    _unique_tags,
)
from .auth import (
    _NO_AUTH,
    _auth_identity,
    _basic_identity,
    _check_auth,
    _object_token,
    _origin,
    _parse_base_url,
    _settings_identity,
    _split_url_credentials,
)
from .cache import AspenCache, CacheConfig, lookup, store
from .errors import AspenSqlError, is_no_data_result, sql_response_json
from .log_text import get_logger, name_some, shorten
from .models import IncludeFields, OutputFormat, ReaderType
from .query_builder import SqlDefinitionQueryBuilder, wall_clock_period
from .retry import RETRY_STATUS_CODES, failure_reason, send
from .search import SEARCH_TAG_CAP, SPARE_TAGS, SearchServer, add_descriptions, find_tags
from .tag_types import TAG_TYPES, TagType, parse_definitions
from .utils import (
    check_bound,
    check_timezone,
    current_time,
    localize_server_indexes,
    longest_range,
    repeated_hour,
    server_time_given,
    tag_key,
    timezone_identity,
    to_server_time,
)

if TYPE_CHECKING:
    from datetime import date, tzinfo
    from typing import Self

    from httpx import Auth

    from .readers.base_reader import BaseReader

logger = get_logger(__name__)

# Cache operations used for read() results (see _determine_cache_operation)
DEFAULT_TIMEOUT = 30.0  # seconds

_READ_CACHE_OPERATIONS = ("read_historical", "read_aggregates", "read_snapshot")

# Longest time, in seconds, to cache a read without a value for one of its tags: the values
# may arrive late, but a misspelt name must not repeat the request on every read
_INCOMPLETE_TTL = 3600

_AGGREGATE_TYPES = (ReaderType.AVG, ReaderType.MIN, ReaderType.MAX, ReaderType.RNG)

# Longest wait for a connection, in seconds. Connecting takes milliseconds, so a server that
# does not answer is noticed early, also with a long timeout for slow queries
_CONNECT_TIMEOUT = 10.0


def _guessed_offset_warning(tags: list[str]) -> str:
    """Return one warning for all tags with a time whose offset is a guess."""
    return (
        f"{name_some(tags)}: times in the hour that is repeated when clocks go back "
        "may be one hour off, as the server does not say which of the two they are in"
    )


@functools.cache
def _default_ssl_context() -> ssl.SSLContext:
    """Return the certificate-checking SSL context shared by all clients.

    httpx builds a new context for every client and loads the certifi bundle each time,
    which takes about 0.5 s on Windows. SSL_CERT_FILE and SSL_CERT_DIR are read when the
    first client with an https:// base_url is created, or at the first https:// connection
    of another client.
    """
    return httpx.create_ssl_context()


class _LazyContext(ssl.SSLContext):
    """Stands for the shared context and builds it at the first https:// connection.

    For clients with an http:// base_url, which need no certificates unless base_url changes
    or their Auth object asks an https:// server for a token. Every connection is made by the
    shared context, with its checks. This context has no certificates of its own and requires
    them (PROTOCOL_TLS_CLIENT), so it would refuse a connection made with it directly.
    """

    def set_alpn_protocols(self, *args: Any, **kwargs: Any) -> None:
        _default_ssl_context().set_alpn_protocols(*args, **kwargs)

    def wrap_socket(self, *args: Any, **kwargs: Any) -> ssl.SSLSocket:
        return _default_ssl_context().wrap_socket(*args, **kwargs)

    def wrap_bio(self, *args: Any, **kwargs: Any) -> ssl.SSLObject:
        return _default_ssl_context().wrap_bio(*args, **kwargs)


def _checking_context(base_url: str) -> ssl.SSLContext:
    """Return the context of a client that checks certificates."""
    # A library such as truststore may have replaced ssl.SSLContext since this module was
    # imported; httpx 0.27 accepts only contexts of the current class
    replaced = not issubclass(_LazyContext, ssl.SSLContext)
    if replaced or httpx.URL(base_url).scheme == "https":
        return _default_ssl_context()
    return _LazyContext(ssl.PROTOCOL_TLS_CLIENT)


def _limit_connecting(timeout: Any) -> Any:
    """Return a timeout in seconds with a limit for connecting; other kinds as they are."""
    if isinstance(timeout, numbers.Real):
        seconds = float(timeout)
        return httpx.Timeout(seconds, connect=min(seconds, _CONNECT_TIMEOUT))
    return timeout


def _check_verify_ssl(verify_ssl: object) -> bool:
    """Return verify_ssl as a bool; raise TypeError unless it is one (or a numpy bool).

    Other values would turn certificate checks off (None, "", 0) or be dropped (a file).
    """
    if isinstance(verify_ssl, (bool, np.bool_)):
        return bool(verify_ssl)
    message = f"verify_ssl must be True or False, got {type(verify_ssl).__name__}"
    if isinstance(verify_ssl, (str, os.PathLike, ssl.SSLContext)):
        message += (
            "; for your own certificates pass http_client=httpx.Client(verify=context) with "
            "context = ssl.create_default_context(cafile=...)"
        )
    raise TypeError(message)


def _level_number(level: str | int) -> int | None:
    """Return the number of a logging level, or None if there is no such level."""
    if isinstance(level, bool):
        return None
    if isinstance(level, int):
        return level
    # Names added with logging.addLevelName() are known as well
    return logging.getLevelNamesMapping().get(level.upper()) if isinstance(level, str) else None


def configure_logging(level: str | int | None = None) -> None:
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
        level: Logging level: a name (DEBUG, INFO, WARNING, ERROR, CRITICAL) in any letter
               case, or a number such as logging.INFO. If None, reads the name from the
               ASPEN_LOG_LEVEL environment variable. Defaults to WARNING if that is not set
               or empty, and with a logged warning if it is not a known level.

    Raises:
        ValueError: If level is not a known level
    """
    unknown = ""
    if level is None:
        name = os.getenv("ASPEN_LOG_LEVEL", "").strip()
        numeric_level = _level_number(name or "WARNING")
        if numeric_level is None:
            # The environment is not under the control of the caller: no error
            numeric_level, unknown = logging.WARNING, name
    else:
        numeric_level = _level_number(level)
        if numeric_level is None:
            raise ValueError(
                f"level must be DEBUG, INFO, WARNING, ERROR, CRITICAL or a number, got {level!r}"
            )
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
    if unknown:
        logger.warning(f"ASPEN_LOG_LEVEL={unknown!r} is not a known level; using WARNING")


class AspenClient:
    """Client for Aspen InfoPlus.21 REST API.

    Provides methods to read historical and real-time process data from
    Aspen IP.21 historian via REST API with retries and pandas DataFrame output.
    A read() asks for the values of all its tags in one query, and asks for tags again
    only when the shared row limit cut them short.

    Supports context manager protocol for automatic resource cleanup.

    Thread safety: one client can serve several threads, and each read() or search()
    call sends all its requests with the auth it started with, even if another thread
    replaces the auth of a shared http_client meanwhile. A result is not cached when the
    default headers, default params or cookies of a shared http_client change during the
    call. Changing base_url, datasource or server_timezone while other threads use the
    client is not supported. As a best-effort guard, a call skips caching its result when
    it sees such a change. A change that is reverted before the call ends is missed.

    A client cannot be copied or pickled: copy.copy(), copy.deepcopy() and pickle raise
    TypeError, unless a subclass handles its state itself.
    """

    def __init__(
        self,
        base_url: str,
        *,
        auth: Auth | tuple[str, str] | None = None,
        timeout: float | httpx.Timeout | None = DEFAULT_TIMEOUT,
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
                e.g. "https://server/ProcessData/AtProcessDataREST.dll". Must start with
                http:// or https://
            auth: Authentication as (username, password) tuple of two strings, which may
                  be empty, or httpx Auth object.
                  If None, no authentication is used. Credentials in base_url
                  (http://user:password@server/..., with special characters such as
                  / ? # percent-encoded) are removed from the URL, so they
                  never appear in log messages or cache keys, and used as the tuple
                  when auth is not given (auth takes precedence, as in httpx). With a
                  provided http_client they are sent when it has no auth of its own.
            timeout: Request timeout in seconds (default: 30.0). Each attempt to connect
                takes at most 10 of them, so a server that cannot be reached is noticed
                early. An httpx.Timeout or None (no limit) is used as given
            verify_ssl: Whether to verify SSL certificates (default: True). Only True or
                False: for a server with a company certificate see the last example
            datasource: IP.21 datasource name, e.g. "IP21". Required: read() and
                search() raise ValueError without it.
            http_client: Optional httpx.Client instance. If None, creates a new client.
                        Useful for dependency injection and testing. When given,
                        timeout, verify_ssl and auth are not applied (a warning is
                        logged if they are passed); configure them on the httpx.Client.
                        With a cache, use one client per user when event hooks or an
                        Auth object sign requests for changing users: the cache cannot
                        see that, nor how the httpx.Client checks certificates. It does
                        see its auth, default headers, default params and the cookies
                        it sends to base_url.
            cache: Cache configuration:

                  - None: No caching (default)
                  - True: Enable caching with default config
                  - CacheConfig: Enable caching with custom config
                  - AspenCache: Use existing cache instance
            server_timezone: Time zone of the IP.21 server, e.g. "Europe/Berlin".
                IP.21 reads and returns timestamps in the server's local time.

                - None: Return naive server-local timestamps (default). Timezone-aware
                  start/end values are converted to this machine's local zone, and its
                  clock is the current time for a read without end and for a snapshot.
                - Zone name or tzinfo: Return timestamps in that zone, and convert
                  timezone-aware start/end values to it. pandas must be able to use the
                  tzinfo: zoneinfo.ZoneInfo and datetime.timezone work, zones of
                  dateutil.tz.gettz() only with some versions. When clocks go back, the two
                  passes of the repeated hour are told apart by the order of a tag's values;
                  a warning names the tags for which that is a guess.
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
            ValueError: If base_url is not an http or https URL with a host, or has
                credentials with special characters that are not percent-encoded; if
                retries is negative or server_timezone is not a zone that pandas can use
            TypeError: If auth is not None, a tuple of two strings or an httpx.Auth
                object; if verify_ssl is not True or False; if cache is not
                None, a bool, a CacheConfig or an AspenCache

        Examples:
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

            With custom HTTP client, here to trust the certificate file of a company
            (timeout, certificate checks and auth are set on it):

            >>> import ssl
            >>> context = ssl.create_default_context(cafile="company-ca.pem")
            >>> http = httpx.Client(timeout=60.0, verify=context, auth=("user", "pass"))
            >>> aspen = AspenClient(
            ...     "https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
            ...     datasource="IP21",
            ...     http_client=http,
            ... )
        """
        _check_auth(auth)
        verify_ssl = _check_verify_ssl(verify_ssl)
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
        # _call_auth), as its auth can be replaced
        self._auth_identity = _auth_identity(auth)

        self._fallback_auth = (
            httpx.BasicAuth(*self._url_credentials) if self._url_credentials else None
        )

        # Support dependency injection of HTTP client
        self._owns_client = http_client is None
        if http_client is None:
            verify = _checking_context(self.base_url) if verify_ssl else False
            self._client = httpx.Client(
                timeout=_limit_connecting(timeout), verify=verify, auth=auth
            )
            # Fixed here: assigning verify_ssl later has no effect on requests
            self._verifies_ssl: bool | None = verify_ssl
            if not verify_ssl:
                logger.warning("SSL certificate verification is disabled (verify_ssl=False)")
        else:
            self._client = http_client
            self._verifies_ssl = None  # httpx does not tell; every http_client counts as its own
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
        url = _parse_base_url(value)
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

    def __getstate__(self) -> object:
        """Refuse to copy or pickle: a copy would share its readers with the original.

        copy.copy(), copy.deepcopy() and pickle all ask for the state here, unless a subclass
        has methods of its own for them. One that handles the state itself gets it.
        """
        hooks = ("__getstate__", "__setstate__", "__reduce__", "__reduce_ex__")
        cls = type(self)
        if all(getattr(cls, name, None) is getattr(AspenClient, name, None) for name in hooks):
            raise TypeError(f"{cls.__name__} cannot be copied or pickled; create a new client")
        return super().__getstate__()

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
            if self.server_timezone is not None:
                # Moments, not wall-clock times: an hour is missing or repeated between
                # them after a clock change. IP.21 takes an end that occurs twice as the first
                end_dt = end_dt.tz_localize(self.server_timezone, ambiguous=True)
            return end_dt < current_time(self.server_timezone) - pd.Timedelta(seconds=margin)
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
        self, call_auth: tuple[Auth, str | None] | None = None, *, with_cookies: bool = True
    ) -> dict[str, str | bool | None]:
        """Return the server, datasource, credentials and settings that results come from.

        The only place that says what sets clients apart: the keys of cached results,
        invalidate_cache() and the remembered tag types all use it. A cache can be
        shared across clients, so keys must tell servers, datasources and users apart:
        results may depend on the user's permissions. Credentials are
        a keyed digest of a (user, password) tuple, or a token for an Auth object or
        provided http_client (shared only by clients using the same object), never the
        password itself.

        The default headers and query parameters of the HTTP client can name a user as
        well: a keyed digest of them is included, with the cookies that a provided
        http_client sends to base_url, unless with_cookies is False. The cookies of an
        own client are left out, as only the server sets them, for the credentials it
        got. ``call_auth`` is the auth a call started with; everything else is read now,
        so comparing two identities shows a change.
        """
        cookies_for = self.base_url if with_cookies and not self._owns_client else None
        return {
            "base_url": self.base_url,
            "datasource": self.datasource,
            "credentials": (call_auth or self._call_auth())[1],
            "settings": _settings_identity(self._client, cookies_for=cookies_for),
            "verify_ssl": self._verifies_ssl,
        }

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
            "server_timezone": timezone_identity(self.server_timezone),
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

        The result of a read or search that is under way in another thread is not cached.

        The tag types that all clients in the process remember are forgotten as well, also
        when the cache is disabled; they are not counted.

        Returns:
            Number of entries cleared, or 0 if cache disabled
        """
        # The types first: a read that starts in between may still use the old ones, and is
        # then not cached
        TAG_TYPES.clear()
        if self._cache:
            # Here as well, for a subclass of AspenCache with an invalidate() of its own
            self._cache._generation = object()
            return self._cache.invalidate()
        return 0

    def invalidate_cache(
        self,
        tags: list[str] | None = None,
        start: str | date | None = None,
        end: str | date | None = None,
    ) -> int:
        """Invalidate specific cache entries.

        With no arguments the whole cache is cleared, and the tag types that all clients in
        the process remember are forgotten (see clear_cache()). Otherwise cached read results
        from this client's server, datasource and credentials, whatever headers, params
        and cookies its http_client had, are removed when they
        match every argument given: any of their tags is in ``tags``, and their start
        and end equal ``start`` and ``end``. Start and end are compared as server times, so
        any value accepted by read() for the same instant matches. The results of reads and
        searches that are under way in other threads are not cached.

        Args:
            tags: Tag names to invalidate, in any letter case (a list, not a single
                string). If None, entries for any tags match.
            start: Start to match, given as in read(). If None, any start matches.
            end: End to match, given as in read(). If None, any end matches.

        Returns:
            Number of entries invalidated

        Raises:
            ValueError: If tags is a string or not iterable, or an item is not a non-empty
                string, as in read(); if start or end is not a time that read() accepts
        """
        if tags is not None:
            tags = _tag_list(tags)
        if tags is None and start is None and end is None:
            return self.clear_cache()
        if start is not None:
            start = to_server_time(start, self.server_timezone, "start").isoformat()
        if end is not None:
            end = to_server_time(end, self.server_timezone, "end").isoformat()
        if not self._cache:
            return 0

        identity = self._client_cache_identity()
        # Entries stored with other headers, params or cookies as well: they would be found
        # again when the old values come back
        del identity["settings"]
        # Tag names are case-insensitive, as in read()
        tag_set = {tag_key(tag) for tag in tags} if tags is not None else None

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

        self._cache._generation = object()  # see clear_cache()
        return self._cache.invalidate_where(matches)

    def _resolve_read_args(
        self,
        *,
        start: str | date | None,
        end: str | date | None,
        interval: float | None,
        limit: float,
        read_type: ReaderType,
    ) -> tuple[ReaderType, str | None, str | None, int | None, int, pd.Timestamp | None]:
        """Check read arguments and resolve the read type and server-time range.

        Runs before the cache lookup and any request, so invalid calls never reach the
        cache or IP.21.

        Returns:
            The effective read type, start/end as ISO server-local times in whole
            seconds (end is the current time when only start is given), interval and
            limit as ints, and the current time, timezone-aware, if there is no end and the
            second pass of the repeated autumn hour is running, else None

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
            return ReaderType.SNAPSHOT, None, None, interval, limit, None

        tz = self.server_timezone
        check_bound(start, tz, "start")
        if end is not None:
            check_bound(end, tz, "end")
        # IP.21 interprets query times as server local time
        start_ts = to_server_time(start, tz, "start")
        # The range as given, before a time that clocks skipped is moved, decides what is valid
        given_start = server_time_given(start, tz, "start")
        second_pass = None
        if end is None:
            now = current_time(tz).replace(microsecond=0, nanosecond=0)
            end_ts = given_end = now.replace(tzinfo=None)
            logger.debug(f"End time not provided, using current time: {end_ts}")
            hour = repeated_hour(end_ts, tz)
            if hour and now.tzinfo and now == end_ts.tz_localize(tz, ambiguous=False):
                second_pass = now
                if interval is not None or read_type not in _AGGREGATE_TYPES:
                    # IP.21 would take the time as the one an hour ago. The end of the hour is
                    # after both, and _read_impl() drops what is later than now
                    end_ts = given_end = hour[1]
        else:
            end_ts = to_server_time(end, tz, "end")
            given_end = server_time_given(end, tz, "end")

        if given_end < given_start:
            repeated = repeated_hour(end_ts, tz) if end is None else None
            hint = f"; clocks went back, start before {repeated[0]}" if repeated else ""
            raise ValueError(f"end ({given_end}) is before start ({given_start}){hint}")
        if read_type in _AGGREGATE_TYPES:
            if interval is None:
                # Raises before any request if the period sent would be under 1 second. A
                # range that clocks skipped is not sent (see _read_impl())
                if start_ts < end_ts or given_start == given_end:
                    wall_clock_period(start_ts.isoformat(), end_ts.isoformat())
            elif end is not None:  # up to now, a range grows into its first interval
                longest = max(given_end - given_start, longest_range(start_ts, end_ts, tz))
                if interval > longest.total_seconds():
                    raise ValueError(
                        f"interval ({interval} s) is longer than the range from {given_start} "
                        f"to {given_end} ({(given_end - given_start).total_seconds():.0f} s), so "
                        "IP.21 returns no value; leave out interval for one value over the "
                        "whole range"
                    )
                if end_ts > start_ts:
                    # Longer on the clock only because of a clock change: one value
                    interval = min(interval, int((end_ts - start_ts).total_seconds()))

        return read_type, start_ts.isoformat(), end_ts.isoformat(), interval, limit, second_pass

    @overload
    def read(
        self,
        tags: list[str],
        *,
        start: str | date | None = None,
        end: str | date | None = None,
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
        start: str | date | None = None,
        end: str | date | None = None,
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
        start: str | date | None = None,
        end: str | date | None = None,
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
        start: str | date | None = None,
        end: str | date | None = None,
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
            start: Start of the range: ISO 8601 text ("2025-01-31", "2025-01-31 08:00:00",
                "2025-01-31T08:00:00+01:00"), a datetime or pandas Timestamp, or a date (its
                midnight). Any other text or type raises ValueError. If start and end are
                both omitted, the current values are read (SNAPSHOT). Naive values are server
                local time; timezone-aware values are converted (see server_timezone).
                Fractions of a second are cut off. The year must be 1936 to 2035: queries
                carry two digits of it. With server_timezone, a naive time that clocks
                skipped in spring becomes the first time after the gap, and a timezone-aware
                time in the hour that is repeated in autumn raises ValueError: a query can
                only mean the first of the two. Start before that hour or end after it.
            end: End of the range, given like start. Defaults to the current time when only
                start is given.
            interval: Interval in seconds. For INT reads, the spacing of interpolated values;
                for AVG, MIN, MAX and RNG, the length of each aggregate period (without it,
                one value covers start to end). IP.21 stamps each aggregate at the end of
                its period. An aggregate period cannot be longer than a range with end, and values
                after the last whole period in the range are left out (1500 over an hour gives
                2 values, for the first 50 minutes). An INT read without interval returns one
                value per minute. Whole seconds, above 0; a float must be a whole number (600.0).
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
            limit: Maximum number of rows to return per tag (default: 100000). A warning
                names the tags that reach it, also when the result comes from the cache:
                their values after the last returned row are not read. For several tags,
                the tags cut short by the shared query are read again in further queries.
                At least 1; a float must be a whole number (100.0).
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
            process ends by all its clients with the same server, datasource, credentials
            and HTTP settings; clear_cache() forgets them. If the server rejects that
            request, a warning is logged, the types of those tags are decided from their
            values (see below), the result is not cached, and the request is not sent again
            for 10 minutes. Aggregates are numbers and need no definitions.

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
            returned as text, a warning names the tag, but no value. Status and
            description values are returned unchanged.

            If output=DATAFRAME: pandas DataFrame indexed by time ("time"), sorted, with one
                column per tag that returned data. Tags without a value at a timestamp are
                NaN there. With include=STATUS or ALL, a ``<tag>_status`` column follows each
                tag; with DESCRIPTION or ALL, a ``<tag>_description`` column. When a tag has
                several values at one timestamp (RAW reads), each gets its own row, so the
                index can repeat. With DESCRIPTION or ALL, df.attrs["tag_descriptions"]
                maps the name of each tag that has a column to its description, "" without one
                (the description column holds NA then); it is a subclass of dict, so pass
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
            - description: Tag description, "" if it has none (when include=DESCRIPTION or ALL)
            - status: Status code (when include=STATUS or ALL). A value without a status has
              no such key

            One warning names tags that are not in the result, as they returned no data: up to
            three of them, and how many more there are. It is logged again when the result comes
            from the cache. An empty DataFrame or list when no tag returned data. The DataFrame
            has no columns and an empty time index, with the zone of server_timezone if it is set.

        Raises:
            ValueError: If tags is empty, a string or not iterable, or holds anything but
                non-empty strings of at most 256 characters; if datasource is not set; if read_type,
                include or output is not a value of its enum (plain strings such as "RAW"
                are accepted); if start or end is not a time, not in the years 1936 to 2035,
                or timezone-aware and in the repeated autumn hour (see start); if end is given
                without start, or start or end with read_type=SNAPSHOT; if end is before
                start, or an aggregate read covers less than 1 second or less than its
                interval; if interval is not a positive whole number or limit is not a whole
                number of at least 1; with output=DATAFRAME, if a status or description
                column would have the name of another requested tag
            AspenSqlError: If IP.21 rejects the query or returns an unexpected response (an
                AspenError, which is a ValueError)
            httpx.HTTPStatusError: For an HTTP error response, after any retries
            httpx.RequestError: For a connection failure or timeout, after any retries

        Examples:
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
        start: str | date | None,
        end: str | date | None,
        interval: float | None,
        read_type: ReaderType,
        include: IncludeFields,
        limit: float,
        output: OutputFormat,
        call_auth: tuple[Auth, str | None] | None = None,
    ) -> pd.DataFrame | list[dict]:
        """read(), with the auth snapshot of the calling search() (see _call_auth)."""
        from .readers import DataFormatter
        from .readers.formatter import empty_result, numeric_tag_values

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

        end_given = end is not None
        effective_read_type, range_start, range_end, interval, limit, second_pass = (
            self._resolve_read_args(
                start=start, end=end, interval=interval, limit=limit, read_type=read_type
            )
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
                start=range_start,
                end=range_end,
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
        # Taken before any request: a result is not stored if the cache is cleared meanwhile
        generation = self._cache._generation if self._cache else None
        notes: list[str] = []  # warnings about the result, repeated when it is a cache hit
        # Without an end, the read ends now: the next one has another range and never hits
        if self._cache and end_given and self._is_historical_data(range_end):
            cache_operation = self._determine_cache_operation(
                effective_read_type, range_start, range_end
            )
            cache_key_params = build_cache_key_params()
            cached_result, cached_notes = lookup(self._cache, cache_operation, cache_key_params)
            if cached_result is not None:
                logger.debug(f"Cache hit for {cache_operation}")
                for note in cached_notes:
                    logger.warning(note)
                return cached_result

        # Require datasource for historical reads (RAW, INT, MIN, MAX, AVG, RNG)
        if range_start is not None and range_end is not None and not self.datasource:
            message = "Datasource is required for historical reads. "
            message += "Please set datasource when creating AspenClient: "
            message += "AspenClient(base_url=..., datasource='your_datasource')"
            raise ValueError(message)

        if range_start is not None and range_end is not None and start is not None:
            begin, finish = pd.Timestamp(range_start), pd.Timestamp(range_end)
            tz = self.server_timezone
            # The end is part of a read, so a value at the end of the gap counts if it was
            # asked for. An aggregate has no period in either case
            skipped = begin == finish and server_time_given(start, tz) < begin
            if skipped and (
                is_aggregate or (end is not None and server_time_given(end, tz) < finish)
            ):
                logger.warning(
                    f"No data: clocks skipped the time from start to end and went on at {begin}"
                )
                return empty_result(tz, with_description=with_description) if as_df else []
            if second_pass is not None and is_aggregate and interval is None:
                logger.warning(
                    f"The values of the last hour are left out: clocks went back, and IP.21 takes "
                    f"{finish} as the first of the two times. Give an interval, or read again "
                    "after the repeated hour"
                )

        # Another thread may change the settings during the read: the definitions must come
        # from the server and datasource that the values come from
        base_url, datasource = self.base_url, self.datasource

        # Select appropriate reader strategy
        for reader in self._readers:
            if reader.can_handle(effective_read_type, range_start, range_end):
                frames, tag_descriptions = reader.read(
                    tags=tags,
                    start=range_start,
                    end=range_end,
                    interval=interval,
                    read_type=effective_read_type,
                    include_status=include_status,
                    max_rows=limit,
                    with_description=with_description,
                    auth=call_auth[0],
                    notes=notes,
                )
                break
        else:
            raise ValueError(f"No reader available for read_type={effective_read_type}")

        guessed: list[str] = []
        if range_start is not None:  # a snapshot has its time zone already
            until = None
            if range_end is not None and self.server_timezone is not None:
                # A time that occurs twice is the first of the two in a query
                until = to_server_time(range_end, None).tz_localize(
                    self.server_timezone, ambiguous=True
                )
            moved = second_pass is not None and not (is_aggregate and interval is None)
            if moved:
                until = second_pass
            frames = localize_server_indexes(
                frames,
                self.server_timezone,
                repeats=effective_read_type == ReaderType.RAW,
                guessed=guessed,
                until=until,
            )
            if moved:
                # The query went on to the end of the repeated hour
                frames = [frame.loc[frame.index <= second_pass] for frame in frames]
                frames = [frame for frame in frames if len(frame)]
        if guessed:
            note = _guessed_offset_warning(guessed)
            logger.warning(note)
            notes.append(note)
        # The definition of each tag tells its type. Aggregates are numbers for every tag
        types: dict[str, TagType] = {}
        types_complete = True
        if not is_aggregate:
            with_data = {column for frame in frames for column in frame.columns}
            types, types_complete = self._read_tag_types(
                [tag for tag in tags if tag in with_data], base_url, datasource, call_auth
            )
        # Numeric tags as numbers, text tags as stripped text (the server pads values)
        frames = numeric_tag_values(
            frames,
            tags,
            {tag: types[tag_key(tag)] for tag in tags if tag_key(tag) in types},
            history=range_start is not None,
        )

        # Format output using formatter
        result = DataFormatter.format_output(
            frames=frames,
            tags=tags,
            tag_descriptions=tag_descriptions,
            as_df=as_df,
            include_status=include_status,
            with_description=with_description,
            server_timezone=self.server_timezone,
        )

        # One warning for all tags without data, whatever the reader. JSON has no record for a tag
        # that has only missing values
        returned = (
            {record["tag"] for record in result}
            if isinstance(result, list)
            else set(result.columns)
        )
        without_data = [tag for tag in tags if tag not in returned]
        if without_data:
            note = f"No data for {name_some(without_data)}"
            logger.warning(note)
            notes.append(note)

        # Cache the result if enabled
        # Only cache historical data with long TTL to avoid caching current values.
        # Reads without rows are not cached: they may be transient (e.g. data not yet
        # archived). The frames decide, as JSON output leaves out rows without a value.
        if self._cache and cache_key_params is not None and any(map(len, frames)):
            # Not cached if a setting changed during the read: the requests may have
            # been sent with either value
            if not types_complete:
                # A later read may get the definitions, and other types with them
                logger.debug(f"Not caching {cache_operation} result: tag types unavailable")
            elif build_cache_key_params() != cache_key_params:
                logger.debug(
                    f"Not caching {cache_operation} result: base_url, datasource, "
                    "server_timezone, or the headers, parameters or cookies of the "
                    "http_client changed during the read"
                )
            else:
                with_values = {
                    column
                    for frame in frames
                    for column in frame.columns.intersection(tags)
                    if not np.all(frame[column].isna())
                }
                ttl = None  # the configured one
                if len(with_values) < len(tags):
                    ttl = min(self._cache._ttl(cache_operation), _INCOMPLETE_TTL)
                store(
                    self._cache,
                    cache_operation,
                    result,
                    cache_key_params,
                    generation=generation,
                    ttl_seconds=ttl,
                    notes=notes,
                )
                logger.debug(f"Cached result for {cache_operation}")

        return result

    def _read_tag_types(
        self,
        tags: list[str],
        base_url: str,
        datasource: str,
        call_auth: tuple[Auth, str | None],
    ) -> tuple[dict[str, TagType], bool]:
        """Return the types of tags by their definition, asking IP.21 for the unknown ones.

        The types are remembered for all clients in the process that use the same server,
        datasource and credentials (see tag_types), so a tag is asked for once, not on every
        read. All unknown tags go into one request.

        Args:
            tags: Tag names
            base_url: Server the values came from
            datasource: Datasource the values came from
            call_auth: Auth to send, and its identity (see _call_auth)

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
        origin = {"base_url": base_url, "datasource": datasource}

        # A login tells users apart: a cookie that the server renews in every reply must not
        # repeat the look-up on every read. Without one, the cookie may be the login
        with_cookies = call_auth[0] is _NO_AUTH

        def current_identity() -> tuple[str | bool | None, ...]:
            return tuple(
                {
                    **self._client_cache_identity(call_auth, with_cookies=with_cookies),
                    **origin,
                }.values()
            )

        # Not the identity of the data request: its reply may have set a cookie
        identity = current_identity()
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
                auth=call_auth[0],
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
            # After a change it is not known what was sent (see below): only warn
            if current_identity() != identity or TAG_TYPES.reject(identity, generation):
                logger.warning(
                    "Tag definitions unavailable, types of tags are decided from their values: "
                    f"{failure_reason(e)}"
                )
                logger.debug(f"Definition request failed: {e}")
            return types, False
        asked = {tag_key(tag) for tag in unknown}
        found = {key: tag_type for key, tag_type in found.items() if key in asked}
        if current_identity() == identity:
            # Otherwise it is not known which headers and cookies the request was sent with
            TAG_TYPES.add(identity, found, generation)
        # A tag without a definition has just returned data, so a later look-up may find it
        return {**types, **found}, len(found) == len(asked)

    def _search_server(self, auth: Auth) -> SearchServer:
        """Return where search() sends a request now, with the auth of the call."""
        return SearchServer(self._client, self.base_url, self.datasource, self.retries, auth)

    def _check_search_args(
        self,
        *,
        tag: str,
        description: str | None,
        start: str | date | None,
        end: str | date | None,
        interval: float | None,
        read_type: ReaderType,
        output: OutputFormat,
        limit: float,
        max_tags: float | None,
    ) -> tuple[int, int | None]:
        """Check search arguments before the cache lookup and any request.

        Returns:
            limit and max_tags as ints

        Raises:
            ValueError: If datasource is not set or an argument is invalid (see search())
        """
        if not self.datasource:
            raise ValueError(
                "Datasource is required for search. "
                "Please set datasource when creating AspenClient: "
                "AspenClient(base_url=..., datasource='your_datasource')"
            )

        _check_pattern("tag", tag)
        if description is not None:
            _check_pattern("description", description)
        limit = _coerce_limit(limit)
        max_tags = _coerce_max_tags(max_tags)
        if read_type == ReaderType.SNAPSHOT:
            raise ValueError(
                "search() does not read SNAPSHOT values; for current values pass the tags "
                "of a search without start and read_type to read()"
            )
        if start is None:
            if end is not None:
                raise ValueError("end requires start; give start to read data for the tags")
            if max_tags is not None:
                raise ValueError(
                    "max_tags applies to hybrid mode (with start); use limit to cap a search"
                )
            for name, given in (
                ("interval", interval is not None),
                ("read_type", read_type != ReaderType.INT),
                ("output", output != OutputFormat.JSON),
            ):
                if given:
                    raise ValueError(
                        f"{name} applies to hybrid mode; give start to read data for the tags"
                    )
        else:
            # Hybrid mode: check the read arguments before searching. Only for checking:
            # the read resolves them again (an omitted end becomes the time of the read,
            # and an aggregate's period is worked out from that end, not this one)
            self._resolve_read_args(
                start=start, end=end, interval=interval, limit=limit, read_type=read_type
            )
        return limit, max_tags

    @overload
    def _list_tags(
        self,
        tag: str,
        description: str | None,
        *,
        case_sensitive: bool,
        limit: int,
        with_descriptions: Literal[False],
        call_auth: tuple[Auth, str | None],
    ) -> list[str]: ...

    @overload
    def _list_tags(
        self,
        tag: str,
        description: str | None,
        *,
        case_sensitive: bool,
        limit: int,
        with_descriptions: bool,
        call_auth: tuple[Auth, str | None],
    ) -> list[dict] | list[str]: ...

    def _list_tags(
        self,
        tag: str,
        description: str | None,
        *,
        case_sensitive: bool,
        limit: int,
        with_descriptions: bool,
        call_auth: tuple[Auth, str | None],
    ) -> list[dict] | list[str]:
        """Return the tags that a search finds, from the cache if they are in it."""

        # The key params are built once and used for the lookup and the store (see read())
        def build_cache_key_params() -> dict:
            return {
                "tag": tag,
                "description": description,
                "need_descriptions": with_descriptions,
                "case_sensitive": case_sensitive,
                "limit": limit,
                **self._client_cache_identity(call_auth),
            }

        cache_key_params: dict | None = None
        generation = self._cache._generation if self._cache else None  # see read()
        if self._cache:
            cache_key_params = build_cache_key_params()
            cached_result, _ = lookup(self._cache, "search", cache_key_params)
            if cached_result is not None:
                logger.debug("Cache hit for search")
                return cached_result

        found = find_tags(
            self._search_server(call_auth[0]),
            tag,
            description,
            limit=limit,
            case_sensitive=case_sensitive,
        )
        complete = True
        if with_descriptions and not description:
            # Browse returns no descriptions
            found, complete = add_descriptions(self._search_server(call_auth[0]), found)

        result: list[dict] | list[str]
        if with_descriptions:
            result = [{"name": name, "description": text} for name, text in found]
        else:
            result = [name for name, _ in found]

        # Cache search results (metadata doesn't change often). Empty results are not
        # cached: the tags may be created shortly
        if self._cache and cache_key_params is not None and result:
            if not complete:
                logger.debug("Not caching search results: tag descriptions unavailable")
            elif build_cache_key_params() != cache_key_params:
                logger.debug(
                    "Not caching search results: base_url, datasource, or the headers, "
                    "parameters or cookies of the http_client changed during the search"
                )
            else:
                store(self._cache, "search", result, cache_key_params, generation=generation)
                logger.debug("Cached search results")
        return result

    @overload
    def search(
        self,
        tag: str = "*",
        *,
        description: str | None = None,
        case_sensitive: bool = False,
        limit: float = 10_000,
        max_tags: float | None = None,
        start: str | date,
        end: str | date | None = None,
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
        start: str | date,
        end: str | date | None = None,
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
        max_tags: None = None,
        start: None = None,
        end: None = None,
        interval: None = None,
        read_type: Literal[ReaderType.INT] = ReaderType.INT,
        include: Literal[IncludeFields.NONE, IncludeFields.STATUS] = IncludeFields.NONE,
        output: Literal[OutputFormat.JSON] = OutputFormat.JSON,
    ) -> list[str]: ...

    @overload
    def search(
        self,
        tag: str = "*",
        *,
        description: str | None = None,
        case_sensitive: bool = False,
        limit: float = 10_000,
        max_tags: None = None,
        start: None = None,
        end: None = None,
        interval: None = None,
        read_type: Literal[ReaderType.INT] = ReaderType.INT,
        include: Literal[IncludeFields.DESCRIPTION, IncludeFields.ALL],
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
        max_tags: None = None,
        start: None = None,
        end: None = None,
        interval: None = None,
        read_type: Literal[ReaderType.INT] = ReaderType.INT,
        include: IncludeFields = IncludeFields.NONE,
        output: Literal[OutputFormat.JSON] = OutputFormat.JSON,
    ) -> list[dict] | list[str]: ...

    @overload
    def search(
        self,
        tag: str = "*",
        *,
        description: str | None = None,
        case_sensitive: bool = False,
        limit: float = 10_000,
        max_tags: float | None = None,
        start: str | date | None,
        end: str | date | None = None,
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
        start: str | date | None = None,
        end: str | date | None = None,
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

        With a cache, the tags found are remembered for ``CacheConfig.ttl_search`` seconds (an
        hour by default) in both modes: a tag created meanwhile is found after that, or after
        clear_cache().

        Pattern rule (tag and description):

        - ``*`` matches any number of characters
        - ``?`` matches exactly one character
        - Every other character is literal, including ``%`` and ``_``
        - A pattern without ``*`` or ``?`` matches as a substring ("FIC_101" finds
          "XFIC_101.PV"); a pattern with wildcards is used as written (``"pump*"``
          means starts with "pump", ``"*pump"`` ends with it)
        - Blanks at the start of a description do not matter; the result has it as sent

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
        matches more than the pattern: a tag-name search with ?, which is sent to
        Browse as *, a description pattern that does not start with *, and
        case_sensitive=True with letters in the tag pattern, because the server may
        ignore case. The client keeps the right names, but only among
        the first max(10000, limit) the server returned.
        This holds in hybrid mode too: `search("FIC101", start=...)` reads every
        tag containing FIC101. To read one known tag, use read(), or pass
        max_tags=1 (the exact match comes first).

        Args:
            tag: Tag name pattern with wildcards (e.g., ``"TEMP*"``, ``"?AI_10?"``).
                 Defaults to ``"*"`` (all tags).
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
            start: Start of the range to read, as in read(). When provided, triggers hybrid mode.
            end: End of the range to read, as in read(). If omitted, defaults to current time.
                Requires start.
            interval: Hybrid mode only: interval in seconds for INT and aggregate reads (see
                read()). Whole seconds; a float must be a whole number.
            read_type: Hybrid mode only: type of data retrieval (default: INT); see read().
                Not SNAPSHOT: pass the tags of a search without start to read() instead.
            include: Field inclusion options (default: NONE).
                    In search-only mode, DESCRIPTION or ALL returns descriptions with
                    the tag names (a tag name search fetches them with one extra SQL
                    request per 500 tags; if that request fails, e.g. without SQL
                    rights, the tags are returned with empty descriptions, a warning is
                    logged and the result is not cached). In hybrid mode, the fields
                    added to the data (see read()).
            output: Hybrid mode only: output format (default: JSON).

                   - JSON: Return as list of dictionaries
                   - DATAFRAME: Return as pandas DataFrame

        Returns:
            The result depends on the mode.

            **Search-only mode (no start):**

            - If include=NONE or STATUS: List of tag name strings
            - If include=DESCRIPTION or ALL: List of dicts with 'name' and 'description'

            **Hybrid mode (with start):**

            - If output=JSON: List of dictionaries with timestamp, tag, value, and optional fields
            - If output=DATAFRAME: pandas DataFrame with time index and tag columns
            - An empty list or DataFrame when no tags match
            - A tag whose name holds ``]]>`` is left out with a warning: no query can carry it

        Raises:
            ValueError: If datasource is not configured; if tag or description is not a
                string; if read_type, include or output is not a value of its enum (plain
                strings such as "DESCRIPTION" are accepted); if limit is not a whole number
                of at least 1; if end, max_tags, interval, or another read_type or output than
                the default is given without start; if read_type is SNAPSHOT; in hybrid mode, for
                the invalid read arguments listed in read(). Raised before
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

        Examples:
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
        # Plain strings such as "DESCRIPTION" are accepted; unknown values raise ValueError
        read_type = ReaderType(read_type)
        include = IncludeFields(include)
        output = OutputFormat(output)

        limit, max_tags = self._check_search_args(
            tag=tag,
            description=description,
            start=start,
            end=end,
            interval=interval,
            read_type=read_type,
            output=output,
            limit=limit,
            max_tags=max_tags,
        )

        logger.info(
            f"Searching tags: pattern={shorten(tag)}, "
            f"description={None if description is None else shorten(description)}, "
            f"hybrid_mode={start is not None}"
        )

        # The auth is read once for the search requests and the cache key (see read())
        call_auth = self._call_auth()

        if start is None:
            return self._list_tags(
                tag,
                description,
                case_sensitive=case_sensitive,
                limit=limit,
                with_descriptions=include in (IncludeFields.DESCRIPTION, IncludeFields.ALL),
                call_auth=call_auth,
            )

        # Hybrid mode: limit is rows per tag; max_tags caps the tags read. The names come from
        # the cache like those of a search without start. read() caches the data and gets the
        # descriptions
        max_tags = max_tags or SEARCH_TAG_CAP
        names = self._list_tags(
            tag,
            description,
            case_sensitive=case_sensitive,
            # A few more than needed, as names that cannot be read do not count
            limit=max(max_tags, min(max_tags + SPARE_TAGS, SEARCH_TAG_CAP)),
            with_descriptions=False,
            call_auth=call_auth,
        )
        found: list[str] = []
        unreadable: list[str] = []
        for name in names:
            if len(found) == max_tags:
                break
            (unreadable if "]]>" in name else found).append(name)
        if unreadable:
            logger.warning(
                f"Not read, as a query cannot hold ']]>' in a tag name: {name_some(unreadable)}"
            )
        if not found:
            from .readers.formatter import empty_result

            logger.info("No tags found, returning empty result")
            if output != OutputFormat.DATAFRAME:
                return []
            with_description = include in (IncludeFields.DESCRIPTION, IncludeFields.ALL)
            return empty_result(self.server_timezone, with_description=with_description)

        logger.info(f"Reading data for {len(found)} tags")

        # Read the found tags with the same auth as the search, so the rows come from
        # the user whose search found the tags
        return self._read_impl(
            tags=found,
            start=start,
            end=end,
            interval=interval,
            read_type=read_type,
            include=include,
            limit=limit,
            output=output,
            call_auth=call_auth,
        )
