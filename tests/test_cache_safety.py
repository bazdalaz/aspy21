"""Cache safety: credentials in keys and URLs, settle margin, key digests, clocks."""

from __future__ import annotations

import base64
import gc
import hashlib
import inspect
import logging
from datetime import datetime, timedelta
from typing import Any, ClassVar

import httpx
import pytest
import respx

from aspy21 import AspenCache, AspenClient, CacheConfig, ReaderType
from aspy21.auth import _basic_identity, _object_token, _object_tokens
from aspy21.cache import CacheEntry
from aspy21.tag_types import TAG_TYPES

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
START = "2025-01-01 00:00:00"
END = "2025-01-01 02:00:00"
PASSWORD = "s3cr3t-P4ss"

SQL_ROWS = [
    {"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "value": 10.5, "quality": 0},
    {"ts": "2025-01-01T01:00:00Z", "name": "TAG1", "value": 11.5, "quality": 0},
]
BROWSE_RESPONSE = {"data": {"tags": [{"t": "TEMP_101", "n": "Temperature 101"}]}}
SQL_SEARCH_RESPONSE = {
    "data": [
        {
            "g": "aspy21_search",
            "r": "D",
            "cols": [{"i": 0, "n": "name"}, {"i": 1, "n": "d"}],
            "rows": [{"fld": [{"i": 0, "v": "TEMP_101"}, {"i": 1, "v": "Temperature 101"}]}],
        }
    ]
}


# A description search uses response="Original": columns and rows of fields
SEARCH_RESPONSE = {
    "data": [{"rows": [{"fld": [{"i": 0, "v": "TEMP_101"}, {"i": 1, "v": "Temperature 101"}]}]}]
}


def _sql_response(request: httpx.Request) -> httpx.Response:
    if b'g="aspy21_search"' in request.content:
        return httpx.Response(200, json=SEARCH_RESPONSE)
    return httpx.Response(200, json=SQL_ROWS)


def _mock_sql(mock_api):
    return mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=_sql_response)


def _mock_browse(mock_api, response: dict | None = None):
    return mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=httpx.Response(200, json=response or BROWSE_RESPONSE)
    )


def _client(cache: Any = True, **kwargs: Any) -> AspenClient:
    kwargs.setdefault("base_url", BASE_URL)
    kwargs.setdefault("datasource", "IP21")
    return AspenClient(cache=cache, **kwargs)


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def _entries(cache: AspenCache) -> list[CacheEntry]:
    return list(cache._cache.values())


class TestCredentialsInCacheKey:
    """A shared cache must not give one user's results to a client with other credentials."""

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_different_credentials_not_shared(self, mock_api):
        _mock_sql(mock_api)
        shared = AspenCache()
        with (
            _client(cache=shared, auth=("alice", "a")) as c1,
            _client(cache=shared, auth=("bob", "b")) as c2,
        ):
            c1.read(["TAG1"], start=START, end=END)
            c2.read(["TAG1"], start=START, end=END)

        assert len(mock_api.calls) == 2

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_same_user_other_password_not_shared(self, mock_api):
        _mock_sql(mock_api)
        shared = AspenCache()
        with (
            _client(cache=shared, auth=("alice", "a")) as c1,
            _client(cache=shared, auth=("alice", "wrong")) as c2,
        ):
            c1.read(["TAG1"], start=START, end=END)
            c2.read(["TAG1"], start=START, end=END)

        assert len(mock_api.calls) == 2

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_authenticated_and_anonymous_not_shared(self, mock_api):
        _mock_sql(mock_api)
        shared = AspenCache()
        with _client(cache=shared, auth=("alice", "a")) as c1, _client(cache=shared) as c2:
            c1.read(["TAG1"], start=START, end=END)
            c2.read(["TAG1"], start=START, end=END)

        assert len(mock_api.calls) == 2

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_same_credentials_shared(self, mock_api):
        _mock_sql(mock_api)
        shared = AspenCache()
        with (
            _client(cache=shared, auth=("alice", "a")) as c1,
            _client(cache=shared, auth=("alice", "a")) as c2,
        ):
            c1.read(["TAG1"], start=START, end=END)
            c2.read(["TAG1"], start=START, end=END)

        assert len(mock_api.calls) == 1

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_same_auth_object_shared(self, mock_api):
        _mock_sql(mock_api)
        shared = AspenCache()
        auth = httpx.BasicAuth("alice", "a")
        with _client(cache=shared, auth=auth) as c1, _client(cache=shared, auth=auth) as c2:
            c1.read(["TAG1"], start=START, end=END)
            c2.read(["TAG1"], start=START, end=END)

        assert len(mock_api.calls) == 1

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_different_auth_objects_not_shared(self, mock_api):
        """Auth objects are opaque: equal settings in two objects do not share entries."""
        _mock_sql(mock_api)
        shared = AspenCache()
        with (
            _client(cache=shared, auth=httpx.BasicAuth("alice", "a")) as c1,
            _client(cache=shared, auth=httpx.BasicAuth("alice", "a")) as c2,
        ):
            c1.read(["TAG1"], start=START, end=END)
            c2.read(["TAG1"], start=START, end=END)

        assert len(mock_api.calls) == 2

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_same_http_client_shared_other_not(self, mock_api):
        _mock_sql(mock_api)
        shared = AspenCache()
        http_a = httpx.Client(auth=("alice", "a"))
        http_b = httpx.Client(auth=("bob", "b"))
        with (
            _client(cache=shared, http_client=http_a) as c1,
            _client(cache=shared, http_client=http_a) as c2,
            _client(cache=shared, http_client=http_b) as c3,
        ):
            c1.read(["TAG1"], start=START, end=END)
            c2.read(["TAG1"], start=START, end=END)
            assert len(mock_api.calls) == 1
            c3.read(["TAG1"], start=START, end=END)
            assert len(mock_api.calls) == 2
        http_a.close()
        http_b.close()

    def test_equal_auth_objects_get_own_identity(self):
        """Objects are told apart by identity: equal Auth objects may send other credentials."""

        class EqualAuth(httpx.Auth):
            def __init__(self, password: str) -> None:
                self.password = password

            def __eq__(self, other: object) -> bool:
                return isinstance(other, EqualAuth)

            def __hash__(self) -> int:
                return 0

        a, b = EqualAuth("a"), EqualAuth("b")
        with _client(auth=a) as c1, _client(auth=b) as c2, _client(auth=a) as c3:
            assert c1._client_cache_identity() != c2._client_cache_identity()
            assert c1._client_cache_identity() == c3._client_cache_identity()

    def test_unhashable_auth_shared_by_identity(self):
        class UnhashableAuth(httpx.Auth):
            __hash__ = None  # type: ignore[assignment]

        auth = UnhashableAuth()
        with _client(auth=auth) as c1, _client(auth=auth) as c2:
            assert c1._client_cache_identity() == c2._client_cache_identity()

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_replaced_http_client_auth_not_shared(self, mock_api):
        """Replacing http_client.auth later changes the identity, for reads and invalidation."""
        _mock_sql(mock_api)
        shared = AspenCache()
        with (
            httpx.Client(auth=("alice", "a")) as http,
            _client(cache=shared, http_client=http) as client,
        ):
            client.read(["TAG1"], start=START, end=END)
            http.auth = ("bob", "b")
            client.read(["TAG1"], start=START, end=END)
            assert len(mock_api.calls) == 2
            # Only bob's entry belongs to the client now
            assert client.invalidate_cache(tags=["TAG1"]) == 1
            assert shared.get_stats()["size"] == 1

    def test_http_client_identity_stable(self):
        with httpx.Client(auth=("alice", "a")) as http, _client(http_client=http) as client:
            assert client._client_cache_identity() == client._client_cache_identity()

    def test_unweakrefable_object_gets_new_token(self):
        """An object that cannot be weakly referenced is never shared."""

        class Slotted:
            __slots__ = ()

        obj = Slotted()
        assert _object_token(obj) != _object_token(obj)

    def test_token_dropped_when_object_collected(self):
        auth = httpx.BasicAuth("alice", "a")
        key = id(auth)
        _object_token(auth)
        assert key in _object_tokens
        del auth
        gc.collect()
        assert key not in _object_tokens

    @respx.mock
    def test_search_different_credentials_not_shared(self, mock_api):
        _mock_browse(mock_api)
        shared = AspenCache()
        with (
            _client(cache=shared, auth=("alice", "a")) as c1,
            _client(cache=shared, auth=("bob", "b")) as c2,
        ):
            c1.search(tag="TEMP*")
            c2.search(tag="TEMP*")

        assert len(mock_api.calls) == 2

    @respx.mock
    @pytest.mark.usefixtures("definitions_known")
    def test_invalidate_only_own_credentials(self, mock_api):
        _mock_sql(mock_api)
        shared = AspenCache()
        with (
            _client(cache=shared, auth=("alice", "a")) as c1,
            _client(cache=shared, auth=("bob", "b")) as c2,
        ):
            c1.read(["TAG1"], start=START, end=END)
            c2.read(["TAG1"], start=START, end=END)
            assert c1.invalidate_cache(tags=["TAG1"]) == 1
            assert c2.invalidate_cache(tags=["TAG1"]) == 1
        assert shared.get_stats()["size"] == 0

    @respx.mock
    @pytest.mark.usefixtures("definitions_known")
    def test_password_not_in_cache_params_or_repr(self, mock_api):
        _mock_sql(mock_api)
        _mock_browse(mock_api)
        shared = AspenCache()
        with _client(cache=shared, auth=("alice", PASSWORD)) as client:
            client.read(["TAG1"], start=START, end=END)
            client.search(tag="TEMP*")

        entries = _entries(shared)
        assert len(entries) == 2
        for entry in entries:
            assert PASSWORD not in repr(entry.params)
            assert PASSWORD not in repr(entry)


class TestOneIdentity:
    """Cache keys, invalidate_cache() and the remembered tag types tell clients apart alike."""

    @respx.mock
    def test_new_part_counts_everywhere(self, mock_api, monkeypatch):
        rows = [{**row, "definition": "IP_AnalogDef"} for row in SQL_ROWS]
        route = mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=rows))
        _mock_browse(mock_api)
        original = AspenClient._client_cache_identity
        with _client(auth=("alice", "a")) as client:
            client.read(["TAG1"], start=START, end=END)
            client.search(tag="TEMP*")
            assert route.call_count == 2  # values and definitions
            monkeypatch.setattr(
                AspenClient,
                "_client_cache_identity",
                lambda self, *args, **kwargs: {**original(self, *args, **kwargs), "new": "part"},
            )
            assert client.invalidate_cache(tags=["TAG1"]) == 0
            client.read(["TAG1"], start=START, end=END)
            assert route.call_count == 4
            client.search(tag="TEMP*")
            assert len(mock_api.calls) == 6
            assert client.invalidate_cache(tags=["TAG1"]) == 1


class MaskedStr(str):
    """Text that does not show itself, as some libraries use for passwords."""

    __slots__ = ()

    def __str__(self) -> str:
        return "***"

    __repr__ = __str__


SETTINGS: dict[str, tuple[Any, Any]] = {
    "headers": ({"Authorization": "Bearer one"}, {"Authorization": "Bearer two"}),
    "params": ({"key": "one"}, {"key": "two"}),
    "cookies": ({"SID": "one"}, {"SID": "two"}),
}
each_setting = pytest.mark.parametrize("setting", SETTINGS)


class TestHttpClientSettings:
    """Default headers, default params and cookies of the HTTP client belong to the identity."""

    @staticmethod
    def _identity(cache_of: AspenClient) -> dict[str, Any]:
        return cache_of._client_cache_identity()

    @pytest.mark.usefixtures("definitions_known")
    @each_setting
    @respx.mock
    def test_changed_setting_reads_and_searches_again(self, setting):
        sql = respx.post(url__startswith=f"{BASE_URL}/SQL").mock(side_effect=_sql_response)
        browse = respx.get(url__startswith=f"{BASE_URL}/Browse").mock(
            return_value=httpx.Response(200, json=BROWSE_RESPONSE)
        )
        one, two = SETTINGS[setting]
        with httpx.Client(**{setting: one}) as http, _client(http_client=http) as client:
            for value, requests in [(one, 1), (one, 1), (two, 2), (two, 2), (one, 2)]:
                setattr(http, setting, value)
                client.read(["TAG1"], start=START, end=END)
                client.search(tag="TEMP*")
                assert (sql.call_count, browse.call_count) == (requests, requests)
            # Also what was stored with other settings, which may come back
            assert client.invalidate_cache(tags=["TAG1"]) == 2
            for value, requests in [(one, 3), (two, 4)]:
                setattr(http, setting, value)
                client.read(["TAG1"], start=START, end=END)
                assert sql.call_count == requests

    @each_setting
    @respx.mock
    def test_tag_types_are_kept_apart(self, setting):
        rows = [{**row, "definition": "IP_AnalogDef"} for row in SQL_ROWS]
        route = respx.post(url__startswith=f"{BASE_URL}/SQL").mock(
            return_value=httpx.Response(200, json=rows)
        )
        one, two = SETTINGS[setting]
        with httpx.Client(**{setting: one}) as http, _client(False, http_client=http) as client:
            # A read asks for the definition only when it is not known for these settings
            for value, requests in [(one, 2), (one, 3), (two, 5), (two, 6), (one, 7)]:
                setattr(http, setting, value)
                client.read(["TAG1"], start=START, end=END)
                assert route.call_count == requests

    @pytest.mark.usefixtures("definitions_known")
    @each_setting
    @respx.mock
    def test_change_during_read_is_not_cached(self, setting):
        """Another thread changes the setting: it is not known which one a request was sent with."""
        one, two = SETTINGS[setting]
        shared = AspenCache()
        with httpx.Client(**{setting: one}) as http, _client(shared, http_client=http) as client:

            def reply(request: httpx.Request) -> httpx.Response:
                setattr(http, setting, two)
                return httpx.Response(200, json=SQL_ROWS)

            respx.post(url__startswith=f"{BASE_URL}/SQL").mock(side_effect=reply)
            assert client.read(["TAG1"], start=START, end=END)
            assert _entries(shared) == []

    @each_setting
    @respx.mock
    def test_change_during_definition_request_is_not_remembered(self, setting):
        one, two = SETTINGS[setting]
        rows = [{**row, "definition": "IP_AnalogDef"} for row in SQL_ROWS]
        with httpx.Client(**{setting: one}) as http, _client(http_client=http) as client:

            def reply(request: httpx.Request) -> httpx.Response:
                if b"definition" in request.content.lower():
                    setattr(http, setting, two)
                return httpx.Response(200, json=rows)

            respx.post(url__startswith=f"{BASE_URL}/SQL").mock(side_effect=reply)
            assert client.read(["TAG1"], start=START, end=END)
            assert len(TAG_TYPES) == 0

    @each_setting
    @respx.mock
    def test_change_during_rejected_definition_request(self, setting, caplog):
        one, two = SETTINGS[setting]
        with httpx.Client(**{setting: one}) as http, _client(http_client=http) as client:

            def reply(request: httpx.Request) -> httpx.Response:
                if b"definition" in request.content.lower():
                    setattr(http, setting, two)
                    return httpx.Response(403)
                return httpx.Response(200, json=SQL_ROWS)

            route = respx.post(url__startswith=f"{BASE_URL}/SQL").mock(side_effect=reply)
            for _ in range(2):  # the second read asks again, with the new setting
                client.read(["TAG1"], start=START, end=END)
            assert route.call_count == 4
            assert caplog.text.count("Tag definitions unavailable, types") == 2

    @respx.mock
    def test_session_cookie_set_by_the_server(self):
        """The cookie of the first reply starts a new identity, which then stays."""
        # It comes with the definition, which is asked for again with the cookie

        def reply(request: httpx.Request) -> httpx.Response:
            headers = {} if "Cookie" in request.headers else {"Set-Cookie": "SID=abc; Path=/"}
            rows = [{**row, "definition": "IP_AnalogDef"} for row in SQL_ROWS]
            return httpx.Response(200, json=rows, headers=headers)

        route = respx.post(f"{BASE_URL}/SQL").mock(side_effect=reply)
        with httpx.Client() as http, _client(http_client=http) as client:
            for requests in (2, 4, 4, 4):  # definition and values twice, then hits
                client.read(["TAG1"], start=START, end=END)
                assert route.call_count == requests

    @respx.mock
    @pytest.mark.usefixtures("definitions_known")
    def test_cookies_of_an_own_client_do_not_count(self):
        route = respx.post(f"{BASE_URL}/SQL").mock(
            side_effect=lambda request: httpx.Response(
                200, json=SQL_ROWS, headers={"Set-Cookie": f"SID={route.call_count}; Path=/"}
            )
        )
        shared = AspenCache()
        for _ in range(3):
            with _client(shared, auth=("alice", "a")) as client:
                client.read(["TAG1"], start=START, end=END)
        assert route.call_count == 1

    def test_expired_cookie_does_not_count(self):
        with httpx.Client() as http, _client(http_client=http) as client:
            before = self._identity(client)
            http.cookies.extract_cookies(
                httpx.Response(
                    200,
                    headers={"Set-Cookie": "SID=abc; Path=/; Max-Age=1000"},
                    request=httpx.Request("GET", BASE_URL),
                )
            )
            assert self._identity(client) != before
            for cookie in http.cookies.jar:
                cookie.expires = 1
            assert self._identity(client) == before

    def test_headers_that_a_request_sets_do_not_count(self):
        with httpx.Client() as http, _client(http_client=http) as client:
            before = self._identity(client)
            http.headers["Content-Type"] = "text/plain"
            assert self._identity(client) == before
            http.headers["User-Agent"] = "someone"
            assert self._identity(client) != before

    @pytest.mark.parametrize(
        ("attributes", "counts"),
        [
            ("Path=/", True),
            ("Path=/ProcessData; Secure", True),
            ("Path=/ProcessData/AtProcessDataREST.dll/Browse", True),
            ("Path=/other", False),
        ],
    )
    def test_only_cookies_sent_to_the_server_count(self, attributes, counts):
        def set_cookie(url: str, value: str) -> None:
            http.cookies.extract_cookies(
                httpx.Response(
                    200,
                    headers={"Set-Cookie": f"SID={value}; {attributes}"},
                    request=httpx.Request("GET", url),
                )
            )

        with httpx.Client() as http, _client(http_client=http) as client:
            before = self._identity(client)
            set_cookie("https://login.example.com/x", "other")
            assert self._identity(client) == before
            set_cookie(BASE_URL, "own")
            assert (self._identity(client) != before) is counts

    def test_secure_cookie_does_not_count_for_http(self):
        url = BASE_URL.replace("https", "http")
        with httpx.Client() as http, _client(http_client=http, base_url=url) as client:
            before = self._identity(client)
            http.cookies.set("SID", "one", domain="aspen.local")
            (cookie,) = http.cookies.jar
            assert self._identity(client) != before
            cookie.secure = True
            assert self._identity(client) == before

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_cookie_of_another_server_changing_during_a_read(self):
        with httpx.Client() as http, _client(http_client=http) as client:

            def reply(request: httpx.Request) -> httpx.Response:
                http.cookies.set("SID", str(route.call_count), domain="login.example.com")
                return httpx.Response(200, json=SQL_ROWS)

            route = respx.post(f"{BASE_URL}/SQL").mock(side_effect=reply)
            for _ in range(3):
                client.read(["TAG1"], start=START, end=END)
            assert route.call_count == 1

    @pytest.mark.parametrize("rejected", [False, True])
    @pytest.mark.parametrize("login", ["auth", "url", None])
    @respx.mock
    def test_definitions_with_a_cookie_renewed_in_every_reply(self, login, rejected, caplog):
        """With a login they are asked for once; without one, the cookie may be the login."""
        lookups = []

        def reply(request: httpx.Request) -> httpx.Response:
            headers = {"Set-Cookie": f"SID={route.call_count}; Path=/"}
            if b"definition" in request.content.lower():
                lookups.append(request)
                if rejected:
                    return httpx.Response(403, headers=headers)
            rows = [{**row, "definition": "IP_AnalogDef"} for row in SQL_ROWS]
            return httpx.Response(200, json=rows, headers=headers)

        route = respx.post(f"{BASE_URL}/SQL").mock(side_effect=reply)
        url = BASE_URL.replace("//", "//alice:a@") if login == "url" else BASE_URL
        auth = ALICE if login == "auth" else None
        with (
            httpx.Client(auth=auth) as http,
            _client(False, base_url=url, http_client=http) as client,
        ):
            for _ in range(4):
                client.read(["TAG1"], start=START, end=END)
        asked = 1 if login else 4
        assert len(lookups) == asked
        assert caplog.text.count("Tag definitions unavailable, types") == (asked if rejected else 0)

    @respx.mock
    @pytest.mark.usefixtures("definitions_known")
    def test_no_secret_in_cache_or_log(self, caplog):
        """Not even a plain hash, which a short secret could be found from."""
        respx.post(url__startswith=f"{BASE_URL}/SQL").mock(side_effect=_sql_response)
        shared = AspenCache()
        http = httpx.Client(
            headers={"X-Token": PASSWORD}, params={"key": PASSWORD}, cookies={"SID": PASSWORD}
        )
        with caplog.at_level(logging.DEBUG, logger="aspy21"), http:
            client = _client(shared, http_client=http)
            client.read(["TAG1"], start=START, end=END)
            client.read(["TAG1"], start=START, end=END)
        (entry,) = _entries(shared)
        shown = f"{shared._cache!r} {entry.params!r} {entry!r} {client!r} {caplog.text}"
        assert PASSWORD not in shown
        assert hashlib.sha256(PASSWORD.encode()).hexdigest() not in shown


class TestVerifySsl:
    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_unverified_results_not_shared(self, mock_api):
        route = _mock_sql(mock_api)
        shared = AspenCache()
        with (
            _client(shared, verify_ssl=False) as unverified,
            _client(shared) as verified,
            _client(shared) as verified_too,
        ):
            for client, requests in [(unverified, 1), (verified, 2), (verified_too, 2)]:
                client.read(["TAG1"], start=START, end=END)
                assert route.call_count == requests

    def test_assigning_it_later_changes_nothing(self):
        """As for requests, only the value given at creation counts."""
        with _client(verify_ssl=False) as client:
            before = client._client_cache_identity()
            client.verify_ssl = True
            assert client._client_cache_identity() == before


class TestSignedBytes:
    """A login is identified by the bytes that httpx signs with."""

    def test_masked_text(self):
        logins = [
            (MaskedStr("alice"), MaskedStr("a")),
            (MaskedStr("alice"), MaskedStr("b")),
            (MaskedStr("bob"), MaskedStr("a")),
        ]
        assert len({_basic_identity(*login) for login in logins}) == 3

    def test_text_and_bytes(self):
        identity = _basic_identity("j\u00f6rg", "p\u00e4ss")
        assert identity == _basic_identity("j\u00f6rg".encode(), "p\u00e4ss".encode())
        assert identity == _basic_identity(MaskedStr("j\u00f6rg"), "p\u00e4ss")
        assert identity != _basic_identity("j\u00f6rg", "pass")


class TestEveryClientSettingConsidered:
    """Every setting of a client is a part of its identity, or cannot change its results."""

    IDENTITY: ClassVar[dict[str, Any]] = {
        "base_url": "https://other.local/x.dll",
        "auth": ("bob", "b"),
        "verify_ssl": False,
        "datasource": "OTHER",
        "http_client": httpx.Client(),
    }
    # Results do not depend on them; server_timezone is in the keys of reads
    OTHER: ClassVar[set[str]] = {"timeout", "retries", "cache", "server_timezone"}

    def test_no_setting_is_left_out(self):
        settings = set(inspect.signature(AspenClient.__init__).parameters) - {"self"}
        assert settings == self.IDENTITY.keys() | self.OTHER

    @pytest.mark.parametrize("setting", IDENTITY)
    def test_setting_changes_the_identity(self, setting):
        with _client() as default, _client(**{setting: self.IDENTITY[setting]}) as other:
            assert default._client_cache_identity() != other._client_cache_identity()


ALICE = httpx.BasicAuth("alice", "a")
BOB = httpx.BasicAuth("bob", "b")


# One reply for the data request of any read and for the look-up of definitions
ROW_OF_ANY_READ = {
    "ts": "2025-01-01T00:00:00Z",
    "name": "TAG1",
    "value": 10.5,
    "avg": 10.5,
    "name->ip_input_value": 10.5,
    "definition": "IP_AnalogDef",
}
READS: dict[str, dict[str, Any]] = {
    "history": {"start": START, "end": END},
    "aggregates": {"start": START, "end": END, "read_type": ReaderType.AVG},
    "snapshot": {},
}


def _change_datasource(client: AspenClient, http: httpx.Client) -> None:
    client.datasource = "OTHER"


def _change_base_url(client: AspenClient, http: httpx.Client) -> None:
    client.base_url = BASE_URL + "2"


def _change_timezone(client: AspenClient, http: httpx.Client) -> None:
    client.server_timezone = "Europe/Berlin"


def _respond_after(change, client_ref: list, http: httpx.Client, response: httpx.Response):
    """respx side effect: apply change (as another thread would), then respond."""

    def side_effect(request: httpx.Request) -> httpx.Response:
        change(client_ref[0], http)
        return response

    return side_effect


class TestAuthChangeDuringCall:
    """Another thread replaces the auth of a shared http_client while a call runs.

    Every request of a call sends the auth the call started with, and its result is
    cached under that auth's identity.
    """

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_read_keeps_starting_credentials(self, mock_api):
        shared = AspenCache()
        client_ref: list = []
        with httpx.Client(auth=ALICE) as http, _client(cache=shared, http_client=http) as client:
            client_ref.append(client)
            alice_identity = client._client_cache_identity()

            def to_bob(client: AspenClient, http: httpx.Client) -> None:
                http.auth = BOB

            route = mock_api.post(f"{BASE_URL}/SQL").mock(
                side_effect=[
                    _respond_after(to_bob, client_ref, http, httpx.Response(200, json=SQL_ROWS)),
                    httpx.Response(200, json=SQL_ROWS),
                ]
            )
            client.read(["TAG1"], start=START, end=END)

            assert route.calls[0].request.headers["Authorization"] == _basic("alice", "a")
            entries = _entries(shared)
            assert len(entries) == 1
            assert {k: entries[0].params[k] for k in alice_identity} == alice_identity

            # bob's read is not served alice's entry, and is sent as bob
            client.read(["TAG1"], start=START, end=END)
            assert route.call_count == 2
            assert route.calls[1].request.headers["Authorization"] == _basic("bob", "b")

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_read_reverted_change_sends_starting_credentials(self, mock_api, monkeypatch):
        """alice -> bob -> alice during one read: the request goes out as alice.

        Comparing the key before and after the read cannot see a reverted change, so
        without pinning the auth bob's rows would be cached under alice.
        """
        shared = AspenCache()
        with httpx.Client(auth=ALICE) as http, _client(cache=shared, http_client=http) as client:
            alice_identity = client._client_cache_identity()
            reader = next(r for r in client._readers if r.can_handle(ReaderType.INT, START, END))
            original_read = reader.read

            def read_after_switch(*args: Any, **kwargs: Any):
                http.auth = BOB  # thread 2, after the cache lookup
                return original_read(*args, **kwargs)

            def respond_and_revert(request: httpx.Request) -> httpx.Response:
                http.auth = ALICE  # thread 3, before the store
                return httpx.Response(200, json=SQL_ROWS)

            monkeypatch.setattr(reader, "read", read_after_switch)
            route = mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=respond_and_revert)
            client.read(["TAG1"], start=START, end=END)

            assert route.call_count == 1
            assert route.calls[0].request.headers["Authorization"] == _basic("alice", "a")
            entries = _entries(shared)
            assert len(entries) == 1
            assert {k: entries[0].params[k] for k in alice_identity} == alice_identity

    @pytest.mark.parametrize("read_args", READS.values(), ids=READS)
    @pytest.mark.parametrize(
        ("auth", "header"),
        [(ALICE, _basic("alice", "a")), (None, None)],
        ids=["login", "no_login"],
    )
    @respx.mock
    def test_every_request_of_a_read_sends_the_same_login(self, mock_api, auth, header, read_args):
        """The repeated data request and the look-up of definitions included."""
        with (
            httpx.Client(auth=auth) as http,
            _client(cache=False, http_client=http, retries=1) as client,
        ):

            def fail_once_and_switch(request: httpx.Request) -> httpx.Response:
                if http.auth is BOB:
                    return httpx.Response(200, json=[ROW_OF_ANY_READ])
                http.auth = BOB
                return httpx.Response(503)

            route = mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=fail_once_and_switch)
            assert client.read(["TAG1"], **read_args)

        is_aggregate = "read_type" in read_args
        sent = [call.request.headers.get("Authorization") for call in route.calls]
        assert sent == [header] * (2 if is_aggregate else 3)

    @pytest.mark.parametrize("description", [None, "temp"])
    @respx.mock
    def test_search_keeps_starting_credentials(self, mock_api, description):
        shared = AspenCache()
        client_ref: list = []
        with httpx.Client(auth=ALICE) as http, _client(cache=shared, http_client=http) as client:
            client_ref.append(client)
            alice_identity = client._client_cache_identity()

            def to_bob(client: AspenClient, http: httpx.Client) -> None:
                http.auth = BOB

            if description:
                response = httpx.Response(200, json=SQL_SEARCH_RESPONSE)
                route = mock_api.post(f"{BASE_URL}/SQL")
            else:
                response = httpx.Response(200, json=BROWSE_RESPONSE)
                route = mock_api.get(f"{BASE_URL}/Browse")
            route.mock(side_effect=_respond_after(to_bob, client_ref, http, response))
            client.search(tag="TEMP*", description=description)

            assert route.calls[0].request.headers["Authorization"] == _basic("alice", "a")
            entries = _entries(shared)
            assert len(entries) == 1
            assert {k: entries[0].params[k] for k in alice_identity} == alice_identity

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_hybrid_search_reads_with_search_credentials(self, mock_api):
        """An auth switch between the Browse step and the read of one hybrid search.

        The rows must come from the user whose search found the tags: the read sends the
        search's auth and is cached under it.
        """
        shared = AspenCache()
        client_ref: list = []
        with httpx.Client(auth=ALICE) as http, _client(cache=shared, http_client=http) as client:
            client_ref.append(client)
            alice_identity = client._client_cache_identity()

            def to_bob(client: AspenClient, http: httpx.Client) -> None:
                http.auth = BOB

            browse = mock_api.get(f"{BASE_URL}/Browse").mock(
                side_effect=_respond_after(
                    to_bob, client_ref, http, httpx.Response(200, json=BROWSE_RESPONSE)
                )
            )
            rows = [{**row, "name": "TEMP_101"} for row in SQL_ROWS]
            sql = mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=rows))
            assert client.search(tag="TEMP*", start=START, end=END)

            assert http.auth is BOB
            assert browse.calls[0].request.headers["Authorization"] == _basic("alice", "a")
            assert sql.call_count == 1
            assert sql.calls[0].request.headers["Authorization"] == _basic("alice", "a")
            entries = _entries(shared)
            assert [entry.operation for entry in entries] == ["search", "read_historical"]
            for entry in entries:
                assert {k: entry.params[k] for k in alice_identity} == alice_identity


class TestSettingChangeDuringCall:
    """Another thread changes base_url, datasource or server_timezone while a call runs.

    Not supported; the store check is a best-effort guard: when it sees a change, the
    result is not cached, as the requests may have been sent with either value. A change
    reverted before the call ends is not detected.
    """

    @pytest.mark.usefixtures("definitions_known")
    @pytest.mark.parametrize("change", [_change_datasource, _change_base_url, _change_timezone])
    @respx.mock
    def test_read_not_cached(self, mock_api, change, caplog):
        shared = AspenCache()
        client_ref: list = []
        with httpx.Client(auth=ALICE) as http, _client(cache=shared, http_client=http) as client:
            client_ref.append(client)
            route = mock_api.post(f"{BASE_URL}/SQL").mock(
                side_effect=_respond_after(
                    change, client_ref, http, httpx.Response(200, json=SQL_ROWS)
                )
            )
            with caplog.at_level(logging.DEBUG, logger="aspy21.client"):
                result = client.read(["TAG1"], start=START, end=END)

            assert len(result) > 0
            assert route.call_count == 1
            assert shared.get_stats()["size"] == 0
            assert "changed during the read" in caplog.text

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_unchanged_read_cached_under_identity_before_call(self, mock_api):
        shared = AspenCache()
        _mock_sql(mock_api)
        with httpx.Client(auth=ALICE) as http, _client(cache=shared, http_client=http) as client:
            before = client._client_cache_identity()
            client.read(["TAG1"], start=START, end=END)
            client.read(["TAG1"], start=START, end=END)
            assert len(mock_api.calls) == 1
            entries = _entries(shared)
            assert len(entries) == 1
            assert {k: entries[0].params[k] for k in before} == before

    @pytest.mark.parametrize("change", [_change_datasource, _change_base_url])
    @respx.mock
    def test_search_not_cached(self, mock_api, change, caplog):
        shared = AspenCache()
        client_ref: list = []
        with httpx.Client(auth=ALICE) as http, _client(cache=shared, http_client=http) as client:
            client_ref.append(client)
            route = mock_api.get(f"{BASE_URL}/Browse").mock(
                side_effect=_respond_after(
                    change, client_ref, http, httpx.Response(200, json=BROWSE_RESPONSE)
                )
            )
            with caplog.at_level(logging.DEBUG, logger="aspy21.client"):
                result = client.search(tag="TEMP*")

            assert result == ["TEMP_101"]
            assert route.call_count == 1
            assert shared.get_stats()["size"] == 0
            assert "changed during the search" in caplog.text

    @respx.mock
    def test_unchanged_search_cached(self, mock_api):
        shared = AspenCache()
        _mock_browse(mock_api)
        with _client(cache=shared, auth=("alice", "a")) as client:
            client.search(tag="TEMP*")
            client.search(tag="TEMP*")
        assert len(mock_api.calls) == 1


class TestCredentialsInBaseUrl:
    """user:password@ in base_url moves into auth and never reaches logs or cache keys."""

    URL_WITH_CREDENTIALS = f"https://alice:{PASSWORD}@aspen.local/ProcessData/AtProcessDataREST.dll"

    @respx.mock
    def test_moved_into_auth(self, mock_api, caplog):
        caplog.set_level(logging.DEBUG)
        route = _mock_sql(mock_api)
        _mock_browse(mock_api)
        shared = AspenCache()
        with _client(cache=shared, base_url=self.URL_WITH_CREDENTIALS) as client:
            assert client.base_url == BASE_URL
            assert client.auth == ("alice", PASSWORD)
            client.read(["TAG1"], start=START, end=END)
            client.search(tag="TEMP*")

        assert route.calls.last.request.headers["Authorization"] == _basic("alice", PASSWORD)
        assert caplog.records
        for record in caplog.records:
            assert PASSWORD not in record.getMessage()
        for entry in _entries(shared):
            assert PASSWORD not in repr(entry.params)
            assert PASSWORD not in repr(entry)

    def test_percent_escapes_decoded(self):
        url = "https://al%40ce:p%3Ass@aspen.local/ProcessData/AtProcessDataREST.dll"
        with _client(base_url=url) as client:
            assert client.auth == ("al@ce", "p:ss")
            assert client.base_url == BASE_URL

    def test_same_identity_as_auth_tuple(self):
        with (
            _client(base_url=self.URL_WITH_CREDENTIALS) as c1,
            _client(auth=("alice", PASSWORD)) as c2,
        ):
            assert c1._client_cache_identity() == c2._client_cache_identity()

    @respx.mock
    def test_auth_takes_precedence(self, mock_api, caplog):
        """As in httpx, an explicit auth wins over credentials in the URL."""
        caplog.set_level(logging.DEBUG)
        route = _mock_sql(mock_api)
        with _client(base_url=self.URL_WITH_CREDENTIALS, auth=("bob", "b")) as client:
            assert client.base_url == BASE_URL
            assert client.auth == ("bob", "b")
            client.read(["TAG1"], start=START, end=END)

        assert route.calls.last.request.headers["Authorization"] == _basic("bob", "b")
        assert any("ignored because auth is given" in r.getMessage() for r in caplog.records)
        for record in caplog.records:
            assert PASSWORD not in record.getMessage()

    @respx.mock
    def test_sent_by_http_client_without_auth(self, mock_api, caplog):
        """A provided http_client without auth sends the URL credentials, as httpx does."""
        caplog.set_level(logging.DEBUG)
        sql = _mock_sql(mock_api)
        browse = _mock_browse(mock_api)
        shared = AspenCache()
        with (
            httpx.Client() as http,
            _client(cache=shared, base_url=self.URL_WITH_CREDENTIALS, http_client=http) as client,
        ):
            assert client.base_url == BASE_URL
            client.read(["TAG1"], start=START, end=END)
            client.read(
                ["TAG1"],
                start=START,
                end=START.replace("00:00:00", "00:30:00"),
                read_type=ReaderType.AVG,
                interval=600,
            )
            client.search(tag="TEMP*")
            client.search(tag="TEMP*", description="Temp")

        expected = _basic("alice", PASSWORD)
        assert sql.calls
        for call in [*sql.calls, *browse.calls]:
            assert call.request.headers["Authorization"] == expected
        for record in caplog.records:
            assert PASSWORD not in record.getMessage()
        for entry in _entries(shared):
            assert PASSWORD not in repr(entry.params)

    @respx.mock
    def test_http_client_auth_takes_precedence(self, mock_api):
        route = _mock_sql(mock_api)
        with (
            httpx.Client(auth=("bob", "b")) as http,
            _client(base_url=self.URL_WITH_CREDENTIALS, http_client=http) as client,
        ):
            client.read(["TAG1"], start=START, end=END)

        assert route.calls.last.request.headers["Authorization"] == _basic("bob", "b")


def _ago(**delta: float) -> str:
    return (datetime.now() - timedelta(**delta)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.mark.usefixtures("definitions_known")
class TestHybridSearchFromCache:
    """A search that reads data takes the tag names from the cache as well."""

    HYBRID: ClassVar[dict[str, Any]] = {"tag": "TEMP*", "start": START, "end": END}

    @pytest.fixture
    def routes(self, mock_api) -> tuple[Any, Any]:
        rows = [{**row, "name": "TEMP_101"} for row in SQL_ROWS]
        sql = mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=rows))
        return _mock_browse(mock_api), sql

    @respx.mock
    def test_repeated_search_sends_nothing(self, routes):
        browse, sql = routes
        with _client() as client:
            first = client.search(**self.HYBRID)
            assert first
            for _ in range(4):
                assert client.search(**self.HYBRID) == first
            assert (browse.call_count, sql.call_count) == (1, 1)
            client.search(**{**self.HYBRID, "end": "2025-01-01 01:00:00"})
            assert (browse.call_count, sql.call_count) == (1, 2)
            # The same names as a search without start with the same number of tags
            assert client.search("TEMP*") == ["TEMP_101"]
            assert browse.call_count == 1

    @respx.mock
    def test_other_searches_are_kept_apart(self, routes):
        browse, _ = routes
        with _client() as client:
            for changed in ({}, {"max_tags": 5}, {"case_sensitive": True}, {"tag": "TEMP_1*"}):
                client.search(**{**self.HYBRID, **changed})
            assert browse.call_count == 4

    @respx.mock
    def test_new_tag_is_found_after_the_ttl_or_a_clear(self, mock_api, routes, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr("aspy21.cache.time.monotonic", lambda: now[0])
        browse, _ = routes
        with _client() as client:
            client.search(**self.HYBRID)
            now[0] += 3599
            client.search(**self.HYBRID)
            assert browse.call_count == 1
            now[0] += 1
            client.search(**self.HYBRID)
            assert browse.call_count == 2
            client.clear_cache()
            client.search(**self.HYBRID)
            assert browse.call_count == 3

    @respx.mock
    def test_no_tags_found_is_not_cached(self, mock_api):
        route = _mock_browse(mock_api, {"data": {"tags": []}})
        with _client() as client:
            for _ in range(2):
                assert client.search(**self.HYBRID) == []
        assert route.call_count == 2

    @each_setting
    @respx.mock
    def test_other_user_searches_again(self, setting):
        browse = respx.get(url__startswith=f"{BASE_URL}/Browse").mock(
            return_value=httpx.Response(200, json=BROWSE_RESPONSE)
        )
        rows = [{**row, "name": "TEMP_101"} for row in SQL_ROWS]
        sql = respx.post(url__startswith=f"{BASE_URL}/SQL").mock(
            return_value=httpx.Response(200, json=rows)
        )
        one, two = SETTINGS[setting]
        with httpx.Client(**{setting: one}) as http, _client(http_client=http) as client:
            for value, requests in [(one, 1), (two, 2), (one, 2), (two, 2)]:
                setattr(http, setting, value)
                client.search(**self.HYBRID)
                assert (browse.call_count, sql.call_count) == (requests, requests)


class TestHistoricalAfter:
    """Reads ending within the settle margin may still change and are not cached."""

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_recent_end_not_cached_by_default(self, mock_api):
        _mock_sql(mock_api)
        with _client() as client:
            for _ in range(2):
                client.read(["TAG1"], start=_ago(hours=2), end=_ago(minutes=30))

        assert len(mock_api.calls) == 2

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_end_before_margin_cached(self, mock_api):
        _mock_sql(mock_api)
        start, end = _ago(hours=3), _ago(hours=2)
        with _client() as client:
            for _ in range(2):
                client.read(["TAG1"], start=start, end=end)

        assert len(mock_api.calls) == 1

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_smaller_margin_caches_recent_end(self, mock_api):
        _mock_sql(mock_api)
        start, end = _ago(hours=2), _ago(minutes=30)
        with _client(cache=CacheConfig(historical_after=60)) as client:
            for _ in range(2):
                client.read(["TAG1"], start=start, end=end)

        assert len(mock_api.calls) == 1

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_read_without_end_is_not_stored(self, mock_api):
        """It ends now, so no later read has the same range."""
        route = _mock_sql(mock_api)
        with _client(cache=CacheConfig(historical_after=0)) as client:
            for _ in range(2):
                client.read(["TAG1"], start=START)
            stats = client.get_cache_stats()
        assert route.call_count == 2
        assert stats is not None
        assert (stats["size"], stats["misses"]) == (0, 0)

    def test_default(self):
        assert CacheConfig().historical_after == 3600

    def test_positional_arguments_keep_meaning(self):
        config = CacheConfig(True, 100, 600)
        assert config.ttl_search == 600
        assert config.historical_after == 3600

    @pytest.mark.parametrize("value", [-1, 1.5, True, "60", None])
    def test_invalid_rejected(self, value):
        with pytest.raises(ValueError, match="historical_after"):
            CacheConfig(historical_after=value)

    def test_zero_allowed(self):
        assert CacheConfig(historical_after=0).historical_after == 0


class TestEmptySearchNotCached:
    @respx.mock
    def test_empty_search_not_cached(self, mock_api):
        _mock_browse(mock_api, {"data": {"tags": []}})
        with _client() as client:
            assert client.search(tag="NOPE*") == []
            assert client.search(tag="NOPE*") == []
            stats = client.get_cache_stats()
            assert stats is not None
            assert stats["size"] == 0

        assert len(mock_api.calls) == 2


class TestCacheInternals:
    def test_key_is_full_sha256(self):
        key = AspenCache()._generate_key("read", a=1)
        assert len(key) == 64
        int(key, 16)

    def test_ttl_uses_monotonic_clock(self, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr("aspy21.cache.time.monotonic", lambda: now[0])
        cache = AspenCache()
        cache.set("search", ["T1"], ttl_seconds=10, tag="T*")
        now[0] += 9
        assert cache.get("search", tag="T*") == ["T1"]
        now[0] += 2
        assert cache.get("search", tag="T*") is None

    def test_values_copied_outside_lock(self, monkeypatch):
        """Copies are made without holding the lock, so large results do not block others."""
        cache = AspenCache()
        held: list[bool] = []

        def copy_value(value: Any) -> Any:
            held.append(cache._lock.locked())
            return list(value)

        monkeypatch.setattr("aspy21.cache._copy_value", copy_value)
        cache.set("search", ["T1"], tag="T*")
        assert cache.get("search", tag="T*") == ["T1"]
        assert held == [False, False]
