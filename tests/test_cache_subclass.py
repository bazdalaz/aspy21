"""A subclass of AspenCache with its own keys, lifetimes and storage, as written for 0.6.0."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from aspy21 import AspenCache, AspenClient, CacheConfig, IncludeFields, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
RANGE: dict[str, Any] = {"start": "2025-01-01 00:00:00", "end": "2025-01-01 02:00:00"}


class OwnCache(AspenCache):
    """Does not call any method of AspenCache, not even __init__()."""

    LIFETIME = 60

    def __init__(self) -> None:
        self.config = CacheConfig()
        self.stored: dict[str, tuple[Any, int, str, dict[str, Any]]] = {}

    def get(self, operation: str, **params: Any) -> Any | None:
        found = self.stored.get(self._own_key(operation, params))
        return found[0] if found else None

    def set(
        self, operation: str, value: Any, ttl_seconds: int | None = None, **params: Any
    ) -> None:
        lifetime = self.LIFETIME if ttl_seconds is None else ttl_seconds
        self.stored[self._own_key(operation, params)] = (value, lifetime, operation, params)

    def invalidate(self, operation: str | None = None, **params: Any) -> int:
        count = len(self.stored)
        self.stored.clear()
        return count

    def invalidate_where(self, predicate: Callable[[str, dict[str, Any]], bool]) -> int:
        keys = [k for k, (_, _, operation, p) in self.stored.items() if predicate(operation, p)]
        for key in keys:
            del self.stored[key]
        return len(keys)

    def get_stats(self) -> dict[str, Any]:
        return {"size": len(self.stored)}

    @staticmethod
    def _own_key(operation: str, params: dict[str, Any]) -> str:
        assert not [name for name in params if name.startswith("_")]
        return json.dumps([operation, params], sort_keys=True)


class CountingCache(AspenCache):
    """Adds to the methods of AspenCache."""

    calls = 0

    def get(self, operation: str, **params: Any) -> Any | None:
        self.calls += 1
        return super().get(operation, **params)

    def set(
        self, operation: str, value: Any, ttl_seconds: int | None = None, **params: Any
    ) -> None:
        self.calls += 1
        super().set(operation, value, ttl_seconds, **params)


CALLS: dict[str, Callable[[AspenClient], Any]] = {
    "read": lambda client: client.read(["T"], read_type=ReaderType.RAW, **RANGE),
    "aggregates": lambda client: client.read(["T"], read_type=ReaderType.AVG, **RANGE),
    "search": lambda client: client.search("T*"),
    "search with descriptions": lambda client: client.search(
        "T*", description="d", include=IncludeFields.DESCRIPTION
    ),
    "hybrid search": lambda client: client.search("T*", **RANGE),
}


@pytest.mark.usefixtures("definitions_known")
@pytest.mark.parametrize("cache_class", [OwnCache, CountingCache])
class TestSubclass:
    @pytest.fixture(autouse=True)
    def server(self, cache_class) -> None:
        self.requests = 0
        self.during: Callable[[], Any] = lambda: None
        self.cache = cache_class()
        self.http = httpx.Client(transport=httpx.MockTransport(self.reply))
        self.client = AspenClient(
            BASE_URL, datasource="IP21", http_client=self.http, cache=self.cache
        )

    def reply(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        self.during()
        if request.url.path.endswith("/Browse"):
            return httpx.Response(200, json={"data": {"tags": [{"t": "T"}]}})
        if b'g="aspy21_search"' in request.content:
            fields = [{"i": 0, "v": "T"}, {"i": 1, "v": "d"}]
            return httpx.Response(200, json={"data": [{"rows": [{"fld": fields}]}]})
        row = {"ts": "2025-01-01T00:00:00Z", "name": "T", "value": 1.0, "avg": 1.0}
        return httpx.Response(200, json=[row])

    @pytest.mark.parametrize("call", CALLS.values(), ids=CALLS)
    def test_repeated_call_is_a_hit(self, call):
        first = call(self.client)
        assert first
        sent = self.requests
        assert call(self.client) == first
        assert self.requests == sent
        if isinstance(self.cache, CountingCache):
            assert self.cache.calls

    @pytest.mark.parametrize("call", CALLS.values(), ids=CALLS)
    @pytest.mark.parametrize(
        "clear",
        [
            lambda client: client.clear_cache(),
            lambda client: client.invalidate_cache(),
            lambda client: client.invalidate_cache(tags=["T"]),
        ],
        ids=["clear_cache", "invalidate_cache", "invalidate_cache(tags)"],
    )
    def test_clear_during_a_call(self, call, clear):
        """The request that the clear interrupts leaves nothing behind."""
        self.during = lambda: clear(self.client)
        assert call(self.client)
        self.during = lambda: None
        stats = self.client.get_cache_stats()
        assert stats is not None
        assert stats["size"] == 0

    def test_own_lifetimes(self):
        """The client gives a lifetime only for a result that lacks one of the tags."""
        if not isinstance(self.cache, OwnCache):
            pytest.skip("has the lifetimes of AspenCache")
        self.client.search("T*", **RANGE)
        self.client.read(["T", "MISSPELT"], read_type=ReaderType.RAW, **RANGE)
        assert [lifetime for _, lifetime, _, _ in self.cache.stored.values()] == [60, 60, 3600]

    def test_invalidate_by_tag(self):
        for call in CALLS.values():
            call(self.client)
        stats = self.client.get_cache_stats()
        assert stats is not None
        assert self.client.invalidate_cache(tags=["T"]) == 3
