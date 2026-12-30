# Caching

An optional in-memory cache returns repeated reads of past data without a server
round trip. It uses TTL (Time-To-Live) expiry with eviction of the least recently used entries, and is
thread-safe. It is off by default.

## What is cached

- **Historical reads** (RAW, INT) whose end time is more than an hour in the past
  (`historical_after`): 24 hours (`ttl_historical`) - this data doesn't change
- **Aggregate reads** (AVG, MIN, MAX, RNG) of past periods: 24 hours (`ttl_aggregates`)
- **Reads without a value for one of their tags**, such as a misspelt one: at most 1 hour, as the
  values may arrive late
- **Search results**: 1 hour (`ttl_search`) - tag lists change infrequently. This includes the tags
  found by a search that also reads data (with `start`): a new tag can take an hour to appear in
  it, and a deleted one an hour to leave. `clear_cache()` makes the next search ask the server
- **Not cached**: snapshot reads, reads ending in the last hour or in the future, reads without
  `end`, reads for which the server returns no rows, searches that find nothing, and failed requests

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
with equal settings, because their credentials cannot be compared. `verify_ssl` must be the
same, too.

The default headers and default parameters of an `http_client` count as well, as they can hold a
login, and so do the cookies that it sends to `base_url`. Cookies of other servers do not count. When one of them changes, the next read asks the server again; results for the
earlier values are used again if these come back. So a value that changes with every request, such
as a request ID in the default headers or a session cookie that the server renews in every reply,
means that nothing is found in the cache. The first reply that sets a cookie has the same effect
once. The cookies of a client without `http_client` do not count.

The [tag definitions](reading.md#value-types) are shared in the same way, but cookies count for them
only if the client has no `auth` and no credentials in `base_url`. In that case, a cookie renewed in
every reply also repeats the request for the definitions on every read.

If your program makes a client for each call, two things decide whether anything is remembered:

- Pass the same `auth` each time: an equal `(user, password)` tuple, or one `httpx.Auth` object kept
  for all clients. With a new Auth object, or a new `http_client`, for each client, every client
  counts as another user: it finds nothing in the cache and asks for the tag definitions again
- Keep one `AspenCache` and pass it to every client. The cache made by `cache=True` ends with its
  client

Use one client for each user when event hooks, or an Auth object that signs for changing users, add
the login to a request: the cache cannot see what they send. It cannot see either how a provided
`http_client` checks certificates.

Passwords, header values and cookies are not stored in the cache: keys hold a keyed digest of them.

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
credentials are affected, whatever headers, parameters and cookies they were stored with; search
results are kept. Without arguments, `invalidate_cache()`
does the same as `clear_cache()`: it also forgets the tag definitions that all clients in the
process remember (see [Value types](reading.md#value-types)).

The result of a read or search that is under way in another thread during `clear_cache()` or
`invalidate_cache()` is returned but not cached. This holds for all clients that share the cache.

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
  datasource, credentials and settings (see
  [Share a cache across clients](#share-a-cache-across-clients)) and `server_timezone`
- With your own `AspenCache`: lists in a different order are different parameters, and a DataFrame
  or array as a parameter raises `TypeError`
- Results are copied in and out of the cache, so changing a returned DataFrame or list
  does not change later cache hits

### Thread safety

- All cache operations are thread-safe
- Can be safely used in multi-threaded applications
- Equal reads that run at the same time are all sent to the server: a result is found in the cache
  only after the first of them has finished

### Memory

- `max_size` (default 1000) limits the number of entries, and `max_bytes` (default 512 MiB)
  the memory they take together. The least recently used entries are evicted to stay within
  both. `max_bytes=None` turns the memory limit off
- A result larger than `max_bytes` is returned but not cached. This is logged at `DEBUG`
- Sizes are estimates: large results are measured from a sample, to which text values over 1 kB are
  added. As a guide, 100,000 JSON
  records take about 28 MB, and the same values in a DataFrame of 6 tags with equal times (INT)
  about 1 MB
- A DataFrame of RAW history is larger, see
  [Memory for many tags](reading.md#memory-for-many-tags): 100,000 values with different times take
  about 6 MB for 6 tags and 81 MB for 100 tags. With 260 tags of 1,000 values each it is larger than
  the default `max_bytes`, so it is never cached
- Expired entries are removed with the next read or search
