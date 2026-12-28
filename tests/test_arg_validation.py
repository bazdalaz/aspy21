"""read() and search() reject invalid arguments before the cache and any request."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any

import httpx
import numpy as np
import pytest
import respx

from aspy21 import AspenClient, OutputFormat, ReaderType
from aspy21.readers import SnapshotReader

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
START = "2025-01-01 00:00:00"
END = "2025-01-01 02:00:00"

SQL_ROWS = [
    {"ts": "2025-01-01T00:00:00Z", "name": "TAG1", "value": 10.5, "quality": 0},
    {"ts": "2025-01-01T01:00:00Z", "name": "TAG1", "value": 11.5, "quality": 0},
]
BROWSE_RESPONSE = {"data": {"tags": [{"t": "TAG1", "n": "Tag 1"}]}}


def _client(**kwargs: Any) -> AspenClient:
    kwargs.setdefault("base_url", BASE_URL)
    kwargs.setdefault("datasource", "IP21")
    return AspenClient(**kwargs)


@pytest.fixture
def routes():
    """SQL and Browse routes; tests check which were called."""
    with respx.mock(assert_all_called=False) as mock_api:
        sql = mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=SQL_ROWS))
        browse = mock_api.get(f"{BASE_URL}/Browse").mock(
            return_value=httpx.Response(200, json=BROWSE_RESPONSE)
        )
        yield sql, browse


def _assert_no_request(routes) -> None:
    for route in routes:
        assert not route.called


class TestReadTimeRange:
    @pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.INT, ReaderType.AVG])
    def test_end_without_start(self, routes, read_type):
        with _client() as client, pytest.raises(ValueError, match="end requires start"):
            client.read(["TAG1"], end=END, read_type=read_type)
        _assert_no_request(routes)

    def test_end_without_start_not_cached(self, routes):
        """An end-only read once returned current values and cached them for 24 h."""
        with _client(cache=True) as client:
            with pytest.raises(ValueError, match="end requires start"):
                client.read(["TAG1"], end=END, read_type=ReaderType.RAW)
            stats = client.get_cache_stats()
        assert stats is not None
        assert stats["size"] == 0
        assert stats["total_requests"] == 0
        _assert_no_request(routes)

    @pytest.mark.parametrize(
        "times", [{"start": START, "end": END}, {"start": START}, {"end": END}]
    )
    def test_snapshot_with_times(self, routes, times):
        with _client() as client, pytest.raises(ValueError, match="SNAPSHOT"):
            client.read(["TAG1"], read_type=ReaderType.SNAPSHOT, **times)
        _assert_no_request(routes)

    def test_snapshot_with_range_not_cached(self, routes):
        with _client(cache=True) as client:
            with pytest.raises(ValueError, match="SNAPSHOT"):
                client.read(["TAG1"], start=START, end=END, read_type=ReaderType.SNAPSHOT)
            stats = client.get_cache_stats()
        assert stats is not None
        assert stats["size"] == 0
        _assert_no_request(routes)

    def test_end_before_start(self, routes):
        with _client() as client, pytest.raises(ValueError, match="before start"):
            client.read(["TAG1"], start=END, end=START)
        _assert_no_request(routes)

    def test_end_before_start_after_time_zone_conversion(self, routes):
        """Times are compared as server times: 00:30+01:00 is before 00:00 UTC."""
        with (
            _client(server_timezone="UTC") as client,
            pytest.raises(ValueError, match="before start"),
        ):
            client.read(
                ["TAG1"], start="2025-01-01T00:00:00+00:00", end="2025-01-01T00:30:00+01:00"
            )
        _assert_no_request(routes)

    def test_future_start_without_end(self, routes):
        with _client() as client, pytest.raises(ValueError, match="before start"):
            client.read(["TAG1"], start="2999-01-01 00:00:00")
        _assert_no_request(routes)

    @pytest.mark.parametrize("end", [START, "2025-01-01 00:00:00.500"])
    @pytest.mark.parametrize("read_type", [ReaderType.AVG, ReaderType.MIN, ReaderType.RNG])
    def test_aggregate_without_interval_under_one_second(self, routes, end, read_type):
        with _client() as client, pytest.raises(ValueError, match="1 second"):
            client.read(["TAG1"], start=START, end=end, read_type=read_type)
        _assert_no_request(routes)

    def test_aggregate_with_interval_and_equal_times_allowed(self, routes):
        with _client() as client:
            client.read(["TAG1"], start=START, end=START, interval=60, read_type=ReaderType.AVG)
        assert routes[0].called

    def test_aggregate_without_interval_one_second_allowed(self, routes):
        with _client() as client:
            client.read(["TAG1"], start=START, end="2025-01-01 00:00:01", read_type=ReaderType.MAX)
        assert routes[0].called

    def test_int_with_equal_times_allowed(self, routes):
        with _client() as client:
            client.read(["TAG1"], start=START, end=START)
        assert routes[0].called


class TestReadIntervalAndLimit:
    @pytest.mark.parametrize(
        "interval",
        [
            0,
            -5,
            0.5,
            0.0,
            -60.0,
            60.5,
            float("nan"),
            float("inf"),
            np.float64(0.5),
            "60",
            Decimal(60),
            True,
            False,
            np.bool_(True),
        ],
    )
    def test_invalid_interval(self, routes, interval):
        with _client() as client, pytest.raises(ValueError, match="interval"):
            client.read(["TAG1"], start=START, end=END, interval=interval)
        _assert_no_request(routes)

    def test_invalid_interval_on_snapshot(self, routes):
        with _client() as client, pytest.raises(ValueError, match="interval"):
            client.read(["TAG1"], interval=-1)
        _assert_no_request(routes)

    @pytest.mark.parametrize(
        "limit", [0, -1, 1.5, 0.0, 0.5, float("nan"), float("inf"), "10", True, np.bool_(1), None]
    )
    def test_invalid_limit(self, routes, limit):
        with _client() as client, pytest.raises(ValueError, match="limit"):
            client.read(["TAG1"], start=START, end=END, limit=limit)
        _assert_no_request(routes)

    def test_invalid_arguments_never_touch_cache(self, routes):
        with _client(cache=True) as client:
            with pytest.raises(ValueError, match="interval"):
                client.read(["TAG1"], start=START, end=END, interval=0)
            stats = client.get_cache_stats()
        assert stats is not None
        assert stats["total_requests"] == 0

    @pytest.mark.usefixtures("definitions_known")
    def test_numpy_integers_accepted(self, routes):
        with _client() as client:
            client.read(  # pyright: ignore[reportCallIssue]
                ["TAG1"],
                start=START,
                end=END,
                interval=np.int64(60),  # pyright: ignore[reportArgumentType]
                limit=np.int32(10),  # pyright: ignore[reportArgumentType]
            )
        assert "period=600" in routes[0].calls.last.request.content.decode()

    @pytest.mark.usefixtures("definitions_known")
    @pytest.mark.parametrize(
        "interval",
        [60.0, np.float64(60), np.float32(60), Fraction(60), timedelta(minutes=1).total_seconds()],
    )
    def test_whole_number_float_interval_sent_as_int(self, routes, interval):
        with _client() as client:
            client.read(["TAG1"], start=START, end=END, interval=interval)
        content = routes[0].calls.last.request.content.decode()
        assert "period=600]" in content

    @pytest.mark.usefixtures("definitions_known")
    @pytest.mark.parametrize("limit", [10.0, np.float64(10)])
    def test_whole_number_float_limit_sent_as_int(self, routes, limit):
        with _client() as client:
            client.read(["TAG1"], start=START, end=END, limit=limit)
        assert 'm="10"' in routes[0].calls.last.request.content.decode()

    @pytest.mark.usefixtures("definitions_known")
    def test_float_and_int_share_cache_entry(self, routes):
        with _client(cache=True) as client:
            first = client.read(["TAG1"], start=START, end=END, interval=600, limit=100)
            second = client.read(["TAG1"], start=START, end=END, interval=600.0, limit=100.0)
        assert routes[0].call_count == 1
        assert second == first


class TestSearch:
    @pytest.mark.parametrize("limit", [0, -1, 1.5, 0.0, float("nan"), True])
    def test_invalid_limit_search_only(self, routes, limit):
        with _client() as client, pytest.raises(ValueError, match="at least 1"):
            client.search(tag="TAG*", limit=limit)
        _assert_no_request(routes)

    @pytest.mark.parametrize("limit", [0, -1])
    def test_invalid_limit_description_search(self, routes, limit):
        with _client() as client, pytest.raises(ValueError, match="at least 1"):
            client.search(description="temp", limit=limit)
        _assert_no_request(routes)

    @pytest.mark.parametrize("limit", [0, -1])
    def test_invalid_limit_hybrid(self, routes, limit):
        with _client() as client, pytest.raises(ValueError, match="at least 1"):
            client.search(tag="TAG*", start=START, end=END, limit=limit)
        _assert_no_request(routes)

    def test_end_without_start(self, routes):
        with _client() as client, pytest.raises(ValueError, match="end requires start"):
            client.search(tag="TAG*", end=END)  # type: ignore[call-overload]
        _assert_no_request(routes)

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("interval", 60),
            ("interval", 0),
            ("read_type", ReaderType.RAW),
            ("read_type", "AVG"),
            ("output", OutputFormat.DATAFRAME),
            ("output", "DATAFRAME"),
        ],
    )
    def test_read_arguments_without_start(self, routes, name, value):
        kwargs: dict[str, Any] = {name: value}
        with _client() as client, pytest.raises(ValueError, match=f"{name} applies to hybrid"):
            client.search("TAG*", **kwargs)
        _assert_no_request(routes)

    def test_default_read_arguments_without_start(self, routes):
        """The defaults may be given: a caller can pass them on."""
        with _client() as client:
            found = client.search(
                "TAG*",
                start=None,
                interval=None,
                read_type=ReaderType.INT,
                output=OutputFormat.JSON,
            )
        assert found == ["TAG1"]

    @pytest.mark.parametrize("times", [{}, {"start": START}, {"start": START, "end": END}])
    def test_snapshot(self, routes, times):
        with _client() as client, pytest.raises(ValueError, match="does not read SNAPSHOT") as e:
            client.search("TAG*", read_type=ReaderType.SNAPSHOT, **times)
        assert "read()" in str(e.value)
        _assert_no_request(routes)

    @pytest.mark.parametrize("name", ["tag", "description"])
    @pytest.mark.parametrize("times", [{}, {"start": START}])
    @pytest.mark.parametrize("value", [["TAG*"], ("TAG*",), 5, b"TAG*", np.nan])
    def test_pattern_that_is_not_text(self, routes, name, times, value):
        kwargs: dict[str, Any] = {name: value, **times}
        match = f"^{name} must be a string, got"
        with _client(cache=True) as client, pytest.raises(ValueError, match=match):
            client.search(**kwargs)
        _assert_no_request(routes)

    def test_tag_none(self, routes):
        tag: Any = None
        with _client() as client, pytest.raises(ValueError, match="tag must be a string"):
            client.search(tag)
        _assert_no_request(routes)

    def test_text_of_numpy_and_no_description(self, routes):
        with _client() as client:
            assert client.search(np.str_("TAG*"), description=None) == ["TAG1"]

    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"interval": 0}, "interval"),
            ({"interval": 0.5}, "interval"),
            ({"start": END, "end": START}, "before start"),
            ({"read_type": ReaderType.SNAPSHOT}, "SNAPSHOT"),
            ({"read_type": ReaderType.AVG, "end": START}, "1 second"),
        ],
    )
    def test_hybrid_checks_before_searching(self, routes, kwargs, match):
        args = {"start": START, "end": END, **kwargs}
        with _client() as client, pytest.raises(ValueError, match=match):
            client.search(tag="TAG*", **args)
        _assert_no_request(routes)

    def test_whole_number_float_limit_search_only(self, routes):
        with _client(cache=True) as client:
            client.search(tag="TAG*", limit=5.0)
            client.search(tag="TAG*", limit=5)
        assert routes[1].call_count == 1
        assert "max=5&" in str(routes[1].calls.last.request.url)

    @pytest.mark.usefixtures("definitions_known")
    def test_whole_number_float_hybrid(self, routes):
        with _client() as client:
            client.search(tag="TAG*", start=START, end=END, interval=60.0, limit=1.0, max_tags=1.0)
        # limit is rows per tag in hybrid mode; max_tags caps the tags
        assert "max=1&" in str(routes[1].calls.last.request.url)
        content = routes[0].calls.last.request.content.decode()
        assert "period=600]" in content
        assert 'm="1"' in content

    def test_valid_hybrid_still_reads(self, routes):
        with _client() as client:
            result = client.search(tag="TAG*", start=START, end=END, interval=60, limit=1)
        assert routes[1].called
        assert routes[0].called
        assert result


class TestSnapshotReaderCanHandle:
    @pytest.mark.parametrize(
        ("start", "end"), [(None, "2025-01-02"), ("2025-01-01", None), ("2025-01-01", "2025-01-02")]
    )
    def test_history_read_with_any_time_not_handled(self, start, end):
        with httpx.Client() as http_client:
            reader = SnapshotReader(
                base_url="https://aspen.local", datasource="IP21", http_client=http_client
            )
            assert not reader.can_handle(ReaderType.RAW, start=start, end=end)

    def test_no_times_handled(self):
        with httpx.Client() as http_client:
            reader = SnapshotReader(
                base_url="https://aspen.local", datasource="IP21", http_client=http_client
            )
            assert reader.can_handle(ReaderType.INT, start=None, end=None)
