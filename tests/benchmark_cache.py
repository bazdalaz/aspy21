"""Performance benchmarks for cache operations.

The server is mocked, so the times are client time only (see docs/BENCHMARKS.md).

Run with: pytest tests/benchmark_cache.py --benchmark-only
"""

from datetime import datetime, timedelta
from typing import Any, ClassVar

import httpx
import pandas as pd
import pytest

from aspy21 import AspenCache, AspenClient, CacheConfig, OutputFormat, ReaderType

# The mocked replies are data only: without this, every read would ask for definitions as well
pytestmark = pytest.mark.usefixtures("definitions_known")


@pytest.fixture
def mock_slow_api(respx_mock):
    """Mock API with realistic network latency."""
    import time

    def slow_response(request):
        # Simulate 100ms network + processing time
        time.sleep(0.1)
        return httpx.Response(
            200,
            json=[
                {"ts": "2025-01-01T08:00:00.000Z", "name": "TAG1", "value": 25.5},
                {"ts": "2025-01-01T08:10:00.000Z", "name": "TAG1", "value": 26.1},
                {"ts": "2025-01-01T08:20:00.000Z", "name": "TAG1", "value": 25.8},
            ],
        )

    respx_mock.post("https://aspen.local/ProcessData/SQL").mock(side_effect=slow_response)
    return respx_mock


@pytest.fixture
def mock_fast_api(respx_mock):
    """Mock API with minimal latency for cache-only tests."""
    respx_mock.post("https://aspen.local/ProcessData/SQL").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"ts": "2025-01-01T08:00:00.000Z", "name": "TAG1", "value": 25.5},
                {"ts": "2025-01-01T08:10:00.000Z", "name": "TAG1", "value": 26.1},
            ],
        )
    )
    return respx_mock


class TestCachePerformance:
    """Benchmarks for cache hit/miss performance."""

    def test_benchmark_cache_miss_vs_hit(self, benchmark, mock_fast_api):
        """Benchmark: Cache hit after a first read."""
        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=True,
        )

        # Parameters for historical read (cacheable)
        params = {
            "tags": ["TAG1"],
            "start": "2025-01-01 08:00:00",
            "end": "2025-01-01 09:00:00",
            "read_type": ReaderType.RAW,
            "output": OutputFormat.JSON,
        }

        # Warm up cache
        client.read(**params)

        # Benchmark cache hit
        result = benchmark(client.read, **params)

        assert result is not None
        stats = client.get_cache_stats()
        assert stats is not None
        assert stats["hit_rate_percent"] > 0
        client.close()

    def test_benchmark_cache_operations(self, benchmark):
        """Benchmark: Pure cache get/set operations."""
        cache = AspenCache()

        # Prepare test data
        test_data = pd.DataFrame(
            {
                "timestamp": pd.date_range("2025-01-01", periods=100, freq="10min"),
                "value": range(100),
            }
        )

        params = {
            "tags": ["TAG1"],
            "start": "2025-01-01 08:00:00",
            "end": "2025-01-01 09:00:00",
            "read_type": "RAW",
        }

        # Warm cache
        cache.set("read_historical", test_data, **params)

        # Benchmark cache retrieval
        result = benchmark(cache.get, "read_historical", **params)

        assert result is not None

    def test_benchmark_cache_key_generation(self, benchmark):
        """Benchmark: Cache key generation overhead."""
        cache = AspenCache()

        params = {
            "tags": ["TAG1", "TAG2", "TAG3"],
            "start": "2025-01-01 08:00:00",
            "end": "2025-01-01 09:00:00",
            "read_type": "RAW",
            "interval": 600,
            "include_status": True,
        }

        # Benchmark key generation
        benchmark(cache._generate_key, "read_historical", **params)

    def test_benchmark_lru_eviction(self, benchmark):
        """Benchmark: LRU eviction performance under load."""
        cache = AspenCache(CacheConfig(max_size=100))

        def fill_and_evict():
            # Fill cache to trigger eviction
            for i in range(150):
                cache.set("operation", f"value_{i}", tag=f"TAG_{i}", iteration=i)
            return cache.get_stats()

        stats = benchmark(fill_and_evict)
        assert stats["size"] <= 100


class TestReadPerformance:
    """Benchmarks for read operations with and without cache."""

    def test_benchmark_read_without_cache(self, benchmark, mock_slow_api):
        """Benchmark: Read operation without caching (baseline)."""
        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=False,  # No cache
        )

        params = {
            "tags": ["TAG1"],
            "start": "2025-01-01 08:00:00",
            "end": "2025-01-01 09:00:00",
            "read_type": ReaderType.RAW,
            "output": OutputFormat.JSON,
        }

        result = benchmark(client.read, **params)
        assert len(result) > 0
        client.close()

    def test_benchmark_read_with_cache_cold(self, benchmark, mock_slow_api):
        """Benchmark: First read with cache (cold cache, cache miss)."""
        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=True,
        )

        params = {
            "tags": ["TAG1"],
            "start": "2025-01-01 08:00:00",
            "end": "2025-01-01 09:00:00",
            "read_type": ReaderType.RAW,
            "output": OutputFormat.JSON,
        }

        def setup():
            client.clear_cache()  # every round starts cold; the count it returns is not used
            return (), params

        result = benchmark.pedantic(client.read, setup=setup, rounds=10)
        stats = client.get_cache_stats()
        assert stats is not None
        assert stats["hits"] == 0
        assert len(result) > 0
        client.close()

    def test_benchmark_read_with_cache_warm(self, benchmark, mock_fast_api):
        """Benchmark: Repeated read with cache (warm cache, cache hit)."""
        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=True,
        )

        params = {
            "tags": ["TAG1"],
            "start": "2025-01-01 08:00:00",
            "end": "2025-01-01 09:00:00",
            "read_type": ReaderType.RAW,
            "output": OutputFormat.JSON,
        }

        # Warm up cache
        client.read(**params)

        # Benchmark warm cache read
        result = benchmark(client.read, **params)

        assert len(result) > 0
        stats = client.get_cache_stats()
        assert stats is not None
        assert stats["hits"] > 0
        client.close()

    def test_benchmark_multiple_tags_cached(self, benchmark, mock_fast_api):
        """Benchmark: Read multiple tags with cache enabled."""
        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=True,
        )

        # Mock response for multiple tags
        mock_fast_api.post("https://aspen.local/ProcessData/SQL").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {"ts": "2025-01-01T08:00:00.000Z", "name": "TAG1", "value": 25.5},
                    {"ts": "2025-01-01T08:00:00.000Z", "name": "TAG2", "value": 30.1},
                    {"ts": "2025-01-01T08:00:00.000Z", "name": "TAG3", "value": 15.8},
                ],
            )
        )

        params = {
            "tags": ["TAG1", "TAG2", "TAG3"],
            "start": "2025-01-01 08:00:00",
            "end": "2025-01-01 09:00:00",
            "read_type": ReaderType.RAW,
            "output": OutputFormat.DATAFRAME,
        }

        # Warm cache
        client.read(**params)

        # Benchmark
        result = benchmark(client.read, **params)

        assert isinstance(result, pd.DataFrame)
        client.close()


class TestCacheScalability:
    """Benchmarks for cache behavior under load."""

    def test_benchmark_cache_with_1000_entries(self, benchmark):
        """Benchmark: Cache performance with 1000 entries."""
        cache = AspenCache(CacheConfig(max_size=2000))

        # Pre-fill cache with 1000 entries
        for i in range(1000):
            cache.set("operation", f"value_{i}", tag=f"TAG_{i}")

        # Benchmark retrieval from large cache
        result = benchmark(cache.get, "operation", tag="TAG_500")
        assert result == "value_500"

    def test_benchmark_cache_hit_rate_simulation(self, benchmark, mock_fast_api):
        """Benchmark: 10 queries repeated 5 times each.

        This test doesn't assert exact counts since benchmark runs multiple iterations.
        Instead, it validates hit rate percentage which should remain consistent.
        """

        # Simulate 10 unique queries repeated 5 times each (50 total queries)
        # Expected: 10 misses + 40 hits = 80% hit rate
        def workload():
            # Create fresh client for each benchmark iteration
            client = AspenClient(
                base_url="https://aspen.local/ProcessData",
                datasource="IP21",
                cache=True,
            )

            for _repeat in range(5):
                for query_id in range(10):
                    # Historical time that won't change
                    start_hour = 8 + query_id
                    client.read(
                        tags=["TAG1"],
                        start=f"2025-01-01 {start_hour:02d}:00:00",
                        end=f"2025-01-01 {start_hour:02d}:30:00",
                        read_type=ReaderType.RAW,
                        output=OutputFormat.JSON,
                    )

            stats = client.get_cache_stats()
            client.close()

            # Validate hit rate (should be 80% for this workload)
            assert stats is not None
            assert stats["total_requests"] == 50, (
                f"Expected 50 requests, got {stats['total_requests']}"
            )
            assert stats["hit_rate_percent"] >= 75.0, (
                f"Hit rate too low: {stats['hit_rate_percent']}%"
            )

            return stats["hit_rate_percent"]

        hit_rate = benchmark(workload)
        # Hit rate should be consistent across benchmark iterations
        assert hit_rate >= 75.0


class TestLargeJsonCache:
    """Benchmarks for caching a large JSON read (116,400 records)."""

    PARAMS: ClassVar[dict[str, Any]] = {
        "tags": [f"TAG{n}" for n in range(6)],
        "start": "2025-01-01 00:00:00",
        "end": "2025-01-31 00:00:00",
        "read_type": ReaderType.RAW,
        "output": OutputFormat.JSON,
    }

    @pytest.fixture
    def mock_large_api(self, respx_mock):
        """Mock API returning 19,400 rows for each of 6 tags."""
        first = datetime(2025, 1, 1)
        times = [(first + timedelta(minutes=2 * i)).isoformat() + ".000Z" for i in range(19_400)]
        rows = [
            {"ts": ts, "name": tag, "value": 20.0 + i % 100 * 0.1}
            for tag in self.PARAMS["tags"]
            for i, ts in enumerate(times)
        ]
        respx_mock.post("https://aspen.local/ProcessData/SQL").mock(
            return_value=httpx.Response(200, json=rows)
        )

    @pytest.mark.parametrize("cache", [False, True], ids=["no_cache", "cache"])
    def test_benchmark_large_json_first_read(self, benchmark, mock_large_api, cache):
        """Benchmark: First read of a large JSON result, with and without the cache."""
        with AspenClient(
            base_url="https://aspen.local/ProcessData", datasource="IP21", cache=cache
        ) as client:

            def setup():
                client.clear_cache()  # its result must not be returned: used as arguments
                return (), self.PARAMS

            result = benchmark.pedantic(client.read, setup=setup, rounds=15)
        assert len(result) == 116_400

    def test_benchmark_large_json_hit(self, benchmark, mock_large_api):
        """Benchmark: Cache hit of a large JSON result."""
        with AspenClient(
            base_url="https://aspen.local/ProcessData", datasource="IP21", cache=True
        ) as client:
            client.read(**self.PARAMS)
            result = benchmark.pedantic(client.read, kwargs=self.PARAMS, rounds=30)
            stats = client.get_cache_stats()
        assert len(result) == 116_400
        assert stats is not None
        # Only the first read missed. The number of hits is the number of rounds, which is 1
        # with --benchmark-disable
        assert stats["misses"] == 1
        assert stats["hits"] >= 1


if __name__ == "__main__":
    # Run benchmarks with: python -m pytest tests/benchmark_cache.py --benchmark-only -v
    pytest.main([__file__, "--benchmark-only", "-v"])
