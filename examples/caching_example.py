"""Example demonstrating caching functionality to reduce API load and improve performance."""

import logging
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from aspy21 import AspenClient, CacheConfig, OutputFormat, configure_logging


def verify_ssl_setting() -> bool:
    """ASPEN_VERIFY_SSL: only false, 0, no and off turn the certificate check off."""
    value = os.getenv("ASPEN_VERIFY_SSL", "").strip().lower()
    if value not in ("", "true", "1", "yes", "on", "false", "0", "no", "off"):
        sys.exit("ERROR: ASPEN_VERIFY_SSL must be true or false")
    return value not in ("false", "0", "no", "off")


# Load .env from project root
env_path = Path(__file__).parent.parent / ".env"
load_dotenv(env_path)

# Log level from ASPEN_LOG_LEVEL. The cache logs its hits and misses at DEBUG
configure_logging()
logging.getLogger("aspy21.cache").setLevel(logging.DEBUG)

print("\n" + "=" * 80)
print("Caching Example - Reduce API Load & Improve Performance")
print("=" * 80 + "\n")

# Get configuration from environment
base_url = os.getenv("ASPEN_BASE_URL")
username = os.getenv("ASPEN_USERNAME")
password = os.getenv("ASPEN_PASSWORD")
datasource = os.getenv("ASPEN_DATASOURCE", "")
server_timezone = os.getenv("ASPEN_SERVER_TIMEZONE") or None
timeout = float(os.getenv("ASPEN_TIMEOUT", "60.0"))
verify_ssl = verify_ssl_setting()
test_tags = [t.strip() for t in os.getenv("ASPEN_TEST_TAGS", "").split(",") if t.strip()]

# Validate required variables
if not all([base_url, username, password, datasource]):
    print("ERROR: Missing required environment variables!")
    print("Required: ASPEN_BASE_URL, ASPEN_USERNAME, ASPEN_PASSWORD, ASPEN_DATASOURCE")
    print("Please create .env file from .env.example")
    sys.exit(1)

if not test_tags:
    print("ERROR: No tags to read. Set ASPEN_TEST_TAGS, e.g. ASPEN_TEST_TAGS=tag1,tag2")
    sys.exit(1)

# Type narrowing
assert base_url is not None
assert username is not None
assert password is not None

# One hour ending a day ago, computed once so that repeated reads have the same cache key.
# Only reads ending more than CacheConfig.historical_after (1 hour) ago are cached. The offset
# in these strings lets read() convert them to server time; without ASPEN_SERVER_TIMEZONE,
# this machine must be in the server's time zone
zone = ZoneInfo(server_timezone) if server_timezone else None
range_end = datetime.now(UTC) - timedelta(days=1)
start = (range_end - timedelta(hours=1)).astimezone(zone).isoformat(timespec="seconds")
end = range_end.astimezone(zone).isoformat(timespec="seconds")
print(f"Time range: {start} to {end}\n")

# Example 1: Basic caching with default configuration
print("Example 1: Enable caching with defaults")
print("-" * 80)

with AspenClient(
    base_url=base_url,
    auth=(username, password),
    datasource=datasource,
    server_timezone=server_timezone,
    timeout=timeout,
    verify_ssl=verify_ssl,
    cache=True,  # Enable caching with default settings
) as client:
    # First read - will hit the API
    print("First read (cache miss, hits API)...")
    start_time = time.time()
    data1 = client.read(
        test_tags[:1],
        start=start,
        end=end,
        output=OutputFormat.JSON,
    )
    api_time = time.time() - start_time
    print(f"  Time: {api_time:.3f}s")
    print(f"  Data points: {len(data1) if isinstance(data1, list) else 0}")

    stats = client.get_cache_stats()
    if stats:
        print(f"  Cache now contains: {stats['size']} entry")

    # Second read with same parameters - will hit cache
    print("\nSecond read with same parameters (cache hit)...")
    start_time = time.time()
    data2 = client.read(
        test_tags[:1],
        start=start,
        end=end,
        output=OutputFormat.JSON,
    )
    cache_time = time.time() - start_time
    print(f"  Time: {cache_time:.3f}s")

    # Verify data is identical
    print("\nData comparison:")
    print(f"  data1 == data2: {data1 == data2}")
    print(f"  Both have {len(data1) if isinstance(data1, list) else 0} data points")

    # Show cache statistics
    stats = client.get_cache_stats()
    if stats:
        print(f"\nCache stats: {stats['hits']} hits, {stats['misses']} misses")
        print(f"Hit rate: {stats['hit_rate_percent']}%")

print()

# Example 2: Custom cache configuration
print("Example 2: Custom cache configuration")
print("-" * 80)

# Configure cache with custom TTLs
custom_config = CacheConfig(
    enabled=True,
    max_size=500,  # Limit cache to 500 entries
    max_bytes=256 * 1024**2,  # and to about 256 MiB of memory
    ttl_historical=7200,  # 2 hours for historical data
    ttl_search=1800,  # 30 minutes for search results
    ttl_aggregates=7200,  # 2 hours for aggregates
)

with AspenClient(
    base_url=base_url,
    auth=(username, password),
    datasource=datasource,
    server_timezone=server_timezone,
    timeout=timeout,
    verify_ssl=verify_ssl,
    cache=custom_config,
) as client:
    print(
        f"Cache configured: max_size={custom_config.max_size}, max_bytes={custom_config.max_bytes}"
    )
    print(f"  Historical TTL: {custom_config.ttl_historical}s")
    print(f"  Search TTL: {custom_config.ttl_search}s")
    print(f"  Aggregates TTL: {custom_config.ttl_aggregates}s\n")

    # Search for tags - results will be cached
    print("Searching for tags (will be cached)...")
    tags1 = client.search("TEMP*", limit=5)
    print(f"Found {len(tags1)} tags: {tags1[:3]}")

    # Same search - from cache
    print("\nSame search again (from cache)...")
    tags2 = client.search("TEMP*", limit=5)
    print(f"Found {len(tags2)} tags (from cache)")

    stats = client.get_cache_stats()
    if stats:
        print(f"\nCache stats: size={stats['size']}, hit_rate={stats['hit_rate_percent']}%")

print()

# Example 3: Cache management
print("Example 3: Cache management (stats, clear)")
print("-" * 80)

with AspenClient(
    base_url=base_url,
    auth=(username, password),
    datasource=datasource,
    server_timezone=server_timezone,
    timeout=timeout,
    verify_ssl=verify_ssl,
    cache=True,
) as client:
    # Make some requests to populate cache
    print("Populating cache with multiple operations...")
    for tag in test_tags[:2]:
        client.read([tag], start=start, end=end)
    client.search("TEMP*", limit=5)

    # Check cache stats. Empty results are not cached, so the size can be smaller
    stats = client.get_cache_stats()
    if stats:
        print(f"\nCache populated: {stats['size']} entries")
        print(f"Total requests: {stats['total_requests']}")

    # Clear entire cache
    print("\nClearing cache...")
    count = client.clear_cache()
    print(f"Cleared {count} entries")

    stats = client.get_cache_stats()
    if stats:
        print(f"Cache after clear: {stats['size']} entries")

print()

# Example 4: Comparing cached vs fresh data
print("Example 4: Comparing cached vs fresh data")
print("-" * 80)

with AspenClient(
    base_url=base_url,
    auth=(username, password),
    datasource=datasource,
    server_timezone=server_timezone,
    timeout=timeout,
    verify_ssl=verify_ssl,
    cache=True,
) as client:
    # First request - hits API
    print("First request (from API)...")
    data_from_api = client.read(
        test_tags[:1],
        start=start,
        end=end,
        output=OutputFormat.JSON,
    )
    print(
        f"  Got {len(data_from_api) if isinstance(data_from_api, list) else 0} data points from API"
    )

    # Second request - from cache
    print("\nSecond request (from cache)...")
    data_from_cache = client.read(
        test_tags[:1],
        start=start,
        end=end,
        output=OutputFormat.JSON,
    )
    print(
        f"  Got {len(data_from_cache) if isinstance(data_from_cache, list) else 0} data points from cache"
    )

    # Compare the data
    print("\nData comparison:")
    print(f"  Identical data: {data_from_api == data_from_cache}")
    print(f"  Same object in memory: {data_from_api is data_from_cache}")

    # Show first few data points
    if isinstance(data_from_api, list) and len(data_from_api) > 0:
        print(f"\nFirst data point from API:   {data_from_api[0]}")
        print(f"First data point from cache: {data_from_cache[0]}")

    stats = client.get_cache_stats()
    if stats:
        print(f"\nCache stats: {stats['hits']} hits, {stats['misses']} misses")

print()

# Example 5: Smart caching with different TTLs
print("Example 5: Smart caching - different TTLs for different data types")
print("-" * 80)

with AspenClient(
    base_url=base_url,
    auth=(username, password),
    datasource=datasource,
    server_timezone=server_timezone,
    timeout=timeout,
    verify_ssl=verify_ssl,
    cache=True,
) as client:
    # Read historical data (will be cached with long TTL - 24h)
    print("Reading historical data (cached for 24 hours)...")
    client.read(
        test_tags[:1],
        start=start,
        end=end,
    )

    # Search tags (cached for 1 hour)
    print("Searching tags (cached for 1 hour)...")
    client.search("TEMP*", limit=3)

    stats = client.get_cache_stats()
    if stats:
        print(f"\nCache contains {stats['size']} entries, about {stats['bytes']:,} bytes")

    print("\nNote: Historical data is cached longer (24h) than search results (1h).")
    print("      Snapshot reads (current values) are never cached")

print()

print("=" * 80)
print("Caching:")
print("  - A repeated read of past data is answered without a server request")
print("  - Historical and aggregate reads are kept longer than search results")
print("  - Thread-safe for concurrent requests")
print("  - max_size limits the number of entries, max_bytes their memory")
print("=" * 80)
