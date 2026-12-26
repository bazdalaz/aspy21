"""Credentials of a client: what is sent, and how cache keys tell users apart."""

from __future__ import annotations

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
