# Caching

An optional in-memory cache returns repeated reads of past data without a server
round trip. It uses TTL (Time-To-Live) expiry with eviction of the least recently used entries, and is
thread-safe. It is off by default.

## What is cached

- **Historical reads** (RAW, INT) whose end time is more than an hour in the past
  (`historical_after`): 24 hours (`ttl_historical`) - this data doesn't change
- **Aggregate reads** (AVG, MIN, MAX, RNG) of past periods: 24 hours (`ttl_aggregates`)
- **Search results**: 1 hour (`ttl_search`) - tag lists change infrequently
- **Not cached**: snapshot reads, reads ending in the last hour or in the future, empty
  reads and searches, and failed requests

IP.21 can archive values late: store-and-forward replays values buffered during an
interface outage, and compression holds the latest value back until the next one arrives.
A read ending within `historical_after` seconds (default 3600) may still change, so it is
not cached. Without `server_timezone`, the end time (server local time) is compared with
this machine's clock, so a different time zone shifts this margin; set `server_timezone`
when the server is in another zone.

## Enabling the cache

### Default configuration

```python
from aspy21 import AspenClient

# Enable caching with defaults
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21",
    cache=True,  # Enable with default settings
) as client:
    # First read hits API
    data1 = client.read(["TAG1"], start="2025-01-01 08:00:00", end="2025-01-01 09:00:00")

    # Second identical read is answered from the cache, without a server request
    data2 = client.read(["TAG1"], start="2025-01-01 08:00:00", end="2025-01-01 09:00:00")

    # Check cache statistics
    stats = client.get_cache_stats()
    print(f"Cache hit rate: {stats['hit_rate_percent']}%")
```

### Custom configuration

```python
from aspy21 import AspenClient, CacheConfig

# Configure cache with custom TTLs and size
config = CacheConfig(
    enabled=True,
    max_size=500,           # Limit to 500 cached entries
    max_bytes=256 * 1024**2,  # Limit to about 256 MiB of memory
    historical_after=600,   # Cache reads that ended more than 10 minutes ago
    ttl_historical=7200,    # 2 hours for RAW and INT reads
    ttl_search=1800,        # 30 minutes for search results
    ttl_aggregates=7200,    # 2 hours for aggregates
)

with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21",
    cache=config,  # Use custom configuration
) as client:
    # Your code here
    pass
```

`max_size` and `max_bytes` must be ints of at least 1 (`max_bytes` can also be `None`), and
TTLs and `historical_after` ints of at least 0; other values raise `ValueError`. To turn caching off, use `enabled=False`.

### Share a cache across clients

```python
from aspy21 import AspenClient, AspenCache

# Create a shared cache instance
shared_cache = AspenCache()

# Use same cache for multiple clients
with AspenClient(base_url=url1, datasource="IP21", cache=shared_cache) as client1:
    with AspenClient(base_url=url2, datasource="IP21", cache=shared_cache) as client2:
        # Both clients share the same cache; their entries are kept apart by server,
        # datasource and credentials
        client1.read([...])
        client2.read([...])

        # Combined statistics
        stats = shared_cache.get_stats()
```

Clients only share cached results when they use the same server, datasource and
credentials: the same `(user, password)` tuple, or the same `httpx.Auth` object or
`http_client` object (with the same auth: replacing `http_client.auth` starts separate
entries). Two separate Auth objects or HTTP clients never share entries, even
with equal settings, because their credentials cannot be compared. Passwords are not
stored in the cache: keys hold a keyed digest of the tuple.

## Managing the cache

### Get statistics

```python
stats = client.get_cache_stats()
print(f"Cache size: {stats['size']} entries, about {stats['bytes'] / 1024**2:.1f} MiB")
print(f"Hit rate: {stats['hit_rate_percent']}%")
print(f"Hits: {stats['hits']}, Misses: {stats['misses']}")
```

### Clear the cache

```python
# Clear all cached entries
count = client.clear_cache()
print(f"Cleared {count} entries")
```

### Invalidate specific entries

```python
# Invalidate cached reads for specific tags/time range
count = client.invalidate_cache(
    tags=["TAG1", "TAG2"],
    start="2025-01-01 00:00:00",
    end="2025-01-01 01:00:00"
)

# Any argument can be omitted: this removes every cached read that includes TAG1
count = client.invalidate_cache(tags=["TAG1"])
```

A cached read is removed when it includes any of the given tags (in any letter case, as in
`read()`) and its start and end match. Only reads from this client's server, datasource and
credentials are affected; search results are kept. Without arguments, `invalidate_cache()`
does the same as `clear_cache()`: it also forgets the tag definitions that all clients in the
process remember (see [Value types](reading.md#value-types)).

## Performance

A cache hit skips the request to IP.21, so it takes milliseconds however long the query
took on the server. How much load it saves depends on how often the same reads repeat.

To measure it:

```python
import time

with AspenClient(base_url=url, auth=auth, datasource="IP21", cache=True) as client:
    # First call - hits API
    start = time.time()
    df1 = client.read(["TAG1"], start="2025-01-01 08:00:00", end="2025-01-01 09:00:00")
    api_time = time.time() - start
    print(f"API call: {api_time:.3f}s")

    # Second call - from cache
    start = time.time()
    df2 = client.read(["TAG1"], start="2025-01-01 08:00:00", end="2025-01-01 09:00:00")
    cache_time = time.time() - start
    print(f"Cache hit: {cache_time:.3f}s")
```

## Details

### Cache keys

- A cached result is only returned for a request with the same tags (in the same order),
  time range, interval, read type, fields, limit and output format, from the same server,
  datasource, credentials (see [Share a cache across clients](#share-a-cache-across-clients))
  and `server_timezone`
- Results are copied in and out of the cache, so changing a returned DataFrame or list
  does not change later cache hits

### Thread safety

- All cache operations are thread-safe
- Can be safely used in multi-threaded applications

### Memory

- `max_size` (default 1000) limits the number of entries, and `max_bytes` (default 512 MiB)
  the memory they take together. The least recently used entries are evicted to stay within
  both. `max_bytes=None` turns the memory limit off
- A result larger than `max_bytes` is returned but not cached
- Sizes are estimates: large results are measured from a sample. As a guide, 100,000 JSON
  records take about 28 MB, and the same values in a DataFrame of 6 tags about 1 MB
- Automatic cleanup of expired entries
