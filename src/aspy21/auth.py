"""Credentials of a client: what is sent, and how cache keys tell users apart."""

from __future__ import annotations

import contextlib
import functools
import hashlib
import hmac
import json
import secrets
import threading
import uuid
import weakref
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from http.cookiejar import Cookie

    from httpx import Auth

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


def _digest(data: bytes) -> str:
    """Return a keyed SHA-256 digest: tells values apart, but does not show them."""
    return hmac.new(_CREDENTIALS_KEY, data, hashlib.sha256).hexdigest()


def _basic_identity(user: str | bytes, password: str | bytes) -> str:
    """Return a keyed digest of basic auth credentials, never the password."""
    # The bytes that httpx.BasicAuth signs with. Not str(): a subclass may hide its text there
    login = (part.encode() if isinstance(part, str) else part for part in (user, password))
    return "basic:" + _digest(b":".join(login))


# Each request sets these itself: the defaults of the client do not matter
_REQUEST_HEADERS = frozenset({b"content-type", b"content-length"})


def _cookies(http_client: httpx.Client) -> list[tuple[str, str, str, str | None]]:
    """Return the cookies of a client that are still valid, in a fixed order.

    Raises:
        RuntimeError: If other threads keep adding and removing cookies meanwhile
    """
    cookies: list[Cookie] | None = None
    attempts = 10
    while cookies is None:
        try:
            cookies = list(http_client.cookies.jar)
        except RuntimeError:  # a reply to another thread changed the cookies
            attempts -= 1
            if not attempts:
                raise
    return sorted(
        ((c.domain, c.path, c.name, c.value) for c in cookies if not c.is_expired()),
        key=lambda cookie: cookie[:3],
    )


def _settings_identity(http_client: httpx.Client, *, with_cookies: bool) -> str:
    """Return a keyed digest of what a client adds to every request, which can name a user.

    These are its default headers, its default query parameters and, if asked for, its cookies.
    """
    headers = [
        (name.lower().decode("latin-1"), value.decode("latin-1"))
        for name, value in http_client.headers.raw
        if name.lower() not in _REQUEST_HEADERS
    ]
    try:
        cookies = _cookies(http_client) if with_cookies else []
    except RuntimeError:
        # Unknown cookies: an identity of its own, so that nothing is shared
        return f"unknown:{uuid.uuid4().hex}"
    # Stable sort: headers with the same name keep their order
    headers.sort(key=lambda header: header[0])
    data = json.dumps([headers, http_client.params.multi_items(), cookies])
    return "settings:" + _digest(data.encode())


def _check_auth(auth: object) -> None:
    """Raise TypeError unless auth is None, a (username, password) tuple or an httpx.Auth.

    The message names types only: the value holds a password. Empty strings are valid, and so
    are bytes, which httpx sends as they are.
    """
    if auth is None or isinstance(auth, httpx.Auth):
        return
    got = type(auth).__name__
    if isinstance(auth, tuple):
        if len(auth) == 2 and all(isinstance(item, (str, bytes)) for item in auth):
            return
        got = f"a tuple of ({', '.join(type(item).__name__ for item in auth)})"
    raise TypeError(
        "auth must be None, a tuple of two strings (username, password) or an httpx.Auth "
        f"object, got {got}"
    )


def _auth_identity(auth: Auth | tuple[str, str] | None) -> str | None:
    """Return the cache identity of an auth argument: a digest or an object token."""
    if auth is None:
        return None
    if isinstance(auth, tuple):
        return _basic_identity(*auth)
    return _object_token(auth)


def _parse_base_url(value: object) -> httpx.URL:
    """Return base_url as a URL; raise ValueError if requests cannot be sent to it.

    The messages never repeat the value, which may hold a password. They are raised outside
    the except block, so the exception of httpx, which may quote a part of it, is not chained.
    """
    if not isinstance(value, str):
        kind = type(value).__name__
        raise ValueError(f"base_url must be a string, got {kind}")  # noqa: TRY004
    url = None
    # httpx.InvalidURL is not a ValueError; text that cannot be encoded raises one
    with contextlib.suppress(httpx.InvalidURL, ValueError):
        url = httpx.URL(value)
    if _has_unencoded_credentials(value):
        raise ValueError(
            "base_url has an @ after the host, as when a password in it contains / ? or #. "
            "Percent-encode these characters (%2F, %3F, %23) or pass the credentials as auth; "
            "write an @ that belongs to the path as %40"
        )
    if url is None:
        raise ValueError(
            "base_url is not a valid URL. Expected e.g. "
            "https://server/ProcessData/AtProcessDataREST.dll; special characters in "
            "credentials must be percent-encoded, or pass the credentials as auth"
        )
    if url.scheme not in ("http", "https") or not url.host:
        raise ValueError(
            "base_url must start with http:// or https:// and a host, e.g. "
            "https://server/ProcessData/AtProcessDataREST.dll"
        )
    return url


def _has_unencoded_credentials(base_url: str) -> bool:
    """Return True if base_url may hold user:password@ that a URL parser does not see.

    An unencoded / ? or # in the user name or password ends the host part of a URL, so the
    credentials would be taken for the host and the path. Without a colon before the last @
    there is no password, and a host in brackets is an IPv6 address: then the @ is a part of
    the path.
    """
    rest = base_url.partition("://")[2]
    before, at, _ = rest.rpartition("@")
    return (
        bool(at) and ":" in before and not rest.startswith("[") and bool(set(before) & set("/?#"))
    )


def _split_url_credentials(base_url: str) -> tuple[str, tuple[str, str] | None]:
    """Split credentials in base_url (http://user:pass@host/...) off the URL.

    Returns the URL without them and the (user, password) tuple, or None if there are
    none, so the password never reaches log messages or cache keys.

    Raises:
        ValueError: If base_url is not valid (see _parse_base_url)
    """
    url = _parse_base_url(base_url)
    if not url.userinfo:
        return base_url, None
    stripped = str(url.copy_with(username=None, password=None))
    return stripped, (url.username, url.password)


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    """Return the scheme, host and port of a URL, with the default port filled in."""
    default_ports = {"http": 80, "https": 443}
    return (url.scheme, url.host, url.port or default_ports.get(url.scheme))
