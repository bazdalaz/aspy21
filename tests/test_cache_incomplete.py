"""Cached reads that lack values: tags without data, and tags cut at the row limit."""

from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest

from aspy21 import AspenClient, CacheConfig, IncludeFields, OutputFormat, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
RANGE: dict[str, Any] = {"start": "2025-01-01 00:00:00", "end": "2025-01-01 02:00:00"}
HOUR = 3600

each_output = pytest.mark.parametrize("output", list(OutputFormat))

pytestmark = pytest.mark.usefixtures("definitions_known")


@pytest.fixture
def clock(monkeypatch) -> list[float]:
    """The time of the cache, in seconds."""
    now = [1000.0]
    monkeypatch.setattr("aspy21.cache.time.monotonic", lambda: now[0])
    return now


class Server:
    """Returns the given values of each tag, one per second, and counts the requests."""

    def __init__(self, values: dict[str, list[Any]]) -> None:
        self.values = values
        self.requests = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        rows = [
            {"ts": f"2025-01-01T00:00:{i:02}Z", "name": tag, "value": v, "avg": v, "status": 0}
            for tag, values in self.values.items()
            if f"'{tag}'".encode() in request.content
            for i, v in enumerate(values)
        ]
        return httpx.Response(200, json=rows)


def new_client(server: Server, cache: CacheConfig | bool = True) -> AspenClient:
    http = httpx.Client(transport=httpx.MockTransport(server))
    return AspenClient(BASE_URL, datasource="IP21", http_client=http, cache=cache)


def lifetime(server: Server, clock: list[float], cache: CacheConfig | bool = True, **read) -> int:
    """Return for how many whole hours a read of the tags A and B is cached."""
    read = {"read_type": ReaderType.RAW, **RANGE, **read}
    client = new_client(server, cache)
    first = client.read(["A", "B"], **read)
    for hours in range(100):
        clock[0] += HOUR / 2
        again = client.read(["A", "B"], **read)
        if server.requests > 1:
            return hours
        assert type(again) is type(first)
        assert len(again) == len(first)
        clock[0] += HOUR / 2
    raise AssertionError("never expired")


@each_output
class TestLifetime:
    def test_complete(self, clock, output):
        assert lifetime(Server({"A": [1.0], "B": [2.0, None]}), clock, output=output) == 24

    @pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.INT, ReaderType.AVG])
    def test_tag_without_rows(self, clock, output, read_type):
        assert lifetime(Server({"A": [1.0]}), clock, output=output, read_type=read_type) == 1

    @pytest.mark.parametrize("include", [IncludeFields.NONE, IncludeFields.STATUS])
    def test_tag_with_missing_values_only(self, clock, output, include):
        server = Server({"A": [1.0], "B": [None, "????"]})
        assert lifetime(server, clock, output=output, include=include) == 1

    def test_all_values_missing(self, clock, output):
        """The same for both formats, although JSON output then has no records."""
        assert lifetime(Server({"A": [None], "B": ["????"]}), clock, output=output) == 1

    def test_no_rows(self, clock, output):
        assert lifetime(Server({}), clock, output=output) == 0

    def test_never_longer_than_configured(self, clock, output):
        config = CacheConfig(ttl_historical=60)
        assert lifetime(Server({"A": [1.0]}), clock, config, output=output) == 0


@each_output
def test_misspelt_tag_costs_one_request(output):
    server = Server({"A": [1.0]})
    client = new_client(server)
    for _ in range(5):
        client.read(["A", "MISSPELT"], read_type=ReaderType.RAW, output=output, **RANGE)
    assert server.requests == 1


@each_output
@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.AVG])
def test_row_limit_warning_is_repeated_on_a_hit(caplog, output, read_type):
    server = Server({"A": [1.0, 2.0, 3.0], "B": [1.0, 2.0, 3.0]})
    client = new_client(server)
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            client.read(["A", "B"], read_type=read_type, output=output, limit=2, **RANGE)
        sent = server.requests
        assert [record.levelname for record in caplog.records] == ["WARNING"] * 3
        assert len({record.getMessage() for record in caplog.records}) == 1
        assert "2 tags returned 2 rows, the row limit" in caplog.text
        # Complete reads log nothing
        client.read(["A", "B"], read_type=read_type, output=output, **RANGE)
        client.read(["A", "B"], read_type=read_type, output=output, **RANGE)
    assert len(caplog.records) == 3
    assert server.requests == sent + 1
