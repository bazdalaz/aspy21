"""Clearing the cache while other threads read: what started before is not stored."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from aspy21 import AspenCache, AspenClient, ReaderType
from aspy21.cache import store
from aspy21.tag_types import TAG_TYPES

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
RANGE: dict[str, Any] = {"start": "2025-01-01 00:00:00", "end": "2025-01-01 02:00:00"}
WAIT = 10  # seconds until a test that hangs fails


class Server:
    """Holds back the first reply of one kind until the test releases it."""

    def __init__(self) -> None:
        self.held = ""  # kind of request to hold back: "Browse", "definition" or "values"
        self.waiting = threading.Event()
        self.release = threading.Event()
        self.value = 1.0
        self.definition = "IP_AnalogDef"
        self.reject = False
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/Browse"):
            kind = "Browse"
        else:
            kind = "definition" if b"definition" in request.content.lower() else "values"
        self.requests.append(kind)
        reply = self._reply(kind)
        if kind == self.held:
            self.held = ""
            self.waiting.set()
            assert self.release.wait(WAIT)
        return reply

    def _reply(self, kind: str) -> httpx.Response:
        if kind == "Browse":
            return httpx.Response(200, json={"data": {"tags": [{"t": "T"}]}})
        if kind == "definition":
            if self.reject:
                return httpx.Response(403)
            return httpx.Response(200, json=[{"name": "T", "definition": self.definition}])
        row = {"ts": "2025-01-01T00:00:00Z", "name": "T", "value": self.value, "avg": self.value}
        return httpx.Response(200, json=[row])


@pytest.fixture
def server() -> Server:
    return Server()


@pytest.fixture
def http(server) -> Iterator[httpx.Client]:
    with httpx.Client(transport=httpx.MockTransport(server)) as http:
        yield http


def new_client(http: httpx.Client, cache: Any) -> AspenClient:
    return AspenClient(BASE_URL, datasource="IP21", http_client=http, cache=cache)


def during(server: Server, held: str, call: Callable[[], Any], action: Callable[[], Any]) -> Any:
    """Return what call() gives when action() runs while its request of kind held waits."""
    server.held = held
    with ThreadPoolExecutor(1) as pool:
        try:
            result = pool.submit(call)
            assert server.waiting.wait(WAIT)
            # In a thread of its own: action() must not wait for the request
            pool_of_action = ThreadPoolExecutor(1)
            pool_of_action.submit(action).result(WAIT)
            pool_of_action.shutdown()
        finally:
            server.release.set()
        return result.result(WAIT)


INVALIDATIONS: dict[str, Callable[[AspenClient], Any]] = {
    "clear_cache": lambda client: client.clear_cache(),
    "invalidate_cache": lambda client: client.invalidate_cache(),
    "invalidate_cache(tags)": lambda client: client.invalidate_cache(tags=["T"]),
    "AspenCache.invalidate": lambda client: client._cache and client._cache.invalidate(),
    "AspenCache.invalidate_where": lambda client: (
        client._cache and client._cache.invalidate_where(lambda operation, params: False)
    ),
}
each_invalidation = pytest.mark.parametrize("invalidate", INVALIDATIONS.values(), ids=INVALIDATIONS)


@each_invalidation
@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.AVG])
def test_read_under_way_is_not_stored(server, http, invalidate, read_type):
    client = new_client(http, True)

    def read() -> list[dict]:
        return client.read(["T"], read_type=read_type, **RANGE)

    def correct_and_invalidate() -> None:
        server.value = 2.0
        invalidate(client)

    old = during(server, "values", read, correct_and_invalidate)
    assert [record["value"] for record in old] == [1.0]
    assert [record["value"] for record in read()] == [2.0]
    # The later read is stored as usual
    sent = len(server.requests)
    assert [record["value"] for record in read()] == [2.0]
    assert len(server.requests) == sent


@each_invalidation
def test_search_under_way_is_not_stored(server, http, invalidate):
    client = new_client(http, True)

    during(server, "Browse", lambda: client.search("T*"), lambda: invalidate(client))
    client.search("T*")
    client.search("T*")

    assert server.requests == ["Browse", "Browse"]


@pytest.mark.parametrize("shared", [True, False])
def test_other_client(server, http, shared):
    """Another client counts when it uses the same cache, not when it has its own."""
    cache = AspenCache()
    reading = new_client(http, cache)
    clearing = new_client(http, cache if shared else True)

    def read() -> list[dict]:
        return reading.read(["T"], read_type=ReaderType.AVG, **RANGE)

    during(server, "values", read, clearing.clear_cache)
    read()

    assert server.requests == ["values"] * (2 if shared else 1)


def test_result_with_types_from_before_is_not_stored(server, http):
    client = new_client(http, True)

    def read() -> Any:
        return client.read(["T"], read_type=ReaderType.RAW, **RANGE)[0]["value"]

    def change_definition() -> None:
        server.definition = "IP_TextDef"
        client.clear_cache()

    assert during(server, "definition", read, change_definition) == 1.0
    assert read() == "1"


def test_rejected_look_up_from_before_is_not_remembered(server, http, caplog):
    client = new_client(http, True)
    server.reject = True

    def read() -> list[dict]:
        return client.read(["T"], read_type=ReaderType.RAW, **RANGE)

    def grant_rights() -> None:
        server.reject = False
        client.clear_cache()

    during(server, "definition", read, grant_rights)
    assert "Tag definitions unavailable" in caplog.text
    assert not TAG_TYPES._rejected
    read()
    assert server.requests == ["definition", "values"] * 2
    read()  # from the cache
    assert len(server.requests) == 4


def test_newer_entry_is_kept():
    """A late result does not replace or remove one that was stored after the invalidation."""
    cache = AspenCache()
    before = cache._generation
    cache.invalidate()
    cache.set("search", ["new"], tag="T*")

    store(cache, "search", ["old"], {"tag": "T*"}, generation=before)

    assert cache.get("search", tag="T*") == ["new"]
