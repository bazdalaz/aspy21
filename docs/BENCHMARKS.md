# Benchmarks

## How to run

The benchmarks are not part of a plain `pytest` run. Run them alone, without other load on the
machine, and without coverage, which slows the code down:

```bash
uv run pytest tests/benchmark_cache.py tests/benchmark_formats.py --benchmark-only --no-cov
```

To compare a change with the state before it, save a run first and compare against it:

```bash
uv run pytest tests/benchmark_cache.py --benchmark-only --no-cov --benchmark-save=before
# make the change
uv run pytest tests/benchmark_cache.py --benchmark-only --no-cov --benchmark-compare
```

## What is measured

The server is mocked with `respx`, so the numbers are **client time only**: building the query,
parsing the response and producing the result. Network and IP.21 query time are not included,
and on a real server they usually dominate. Use the numbers to compare versions of aspy21 on
one machine, not to predict how long a read takes.

- `tests/benchmark_cache.py`: cache lookups, key generation and eviction, reads with and
  without the cache, and a large JSON result
- `tests/benchmark_formats.py`: JSON and DataFrame output, reader types, padded text values,
  and scaling with rows and tags

## Current numbers

Medians from one run on 2026-12-24: aspy21 0.2.1, Python 3.12.11, pandas 3.1.0, numpy 2.5.4,
httpx 0.28.1, pytest-benchmark 5.3.0, macOS 27.3.1 on an Apple M2 with 16 GB.
The rows for snapshots with status were measured the same day on the version after 0.2.1.

### Large reads

RAW history of 6 tags, 116,400 rows, values sent as padded text:

| Read | DataFrame | JSON |
|------|-----------|------|
| Values only | 220 ms | 266 ms |
| With status and descriptions | 229 ms | 281 ms |
| With `server_timezone` | 231 ms | 325 ms |

| Other reads | DataFrame | JSON |
|-------------|-----------|------|
| 10,000 rows of padded text, 5 tags | 15 ms | 21 ms |
| 100,000 rows of padded text, 5 tags | 128 ms | 204 ms |
| Snapshot of 3,000 tags | 31 ms | 45 ms |
| Snapshot of 3,000 tags with status | 47 ms | 73 ms |
| Snapshot of 3,000 tags with status and descriptions | 105 ms | 73 ms |
| Hourly averages of 300 tags over a day | 142 ms | 66 ms |

### Cache

| Operation | Time |
|-----------|------|
| Cache hit, small result | 0.025 ms |
| Cache hit, 116,400 JSON records | 21 ms |
| First read of 116,400 JSON records, cache off | 190 ms |
| First read of 116,400 JSON records, cache on | 204 ms |
| Read from a mocked server that waits 100 ms, cache off | 107 ms |
| Key generation | 0.004 ms |
| Lookup among 1,000 entries | 0.003 ms |
| 150 writes into a cache of 100 entries | 1.6 ms |

A cache hit sends no request, so it takes the same time however slow the server is. A large
result still takes time to copy out of the cache.
