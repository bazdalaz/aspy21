"""Caching layer for Aspen API responses to reduce load and improve performance."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import random
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from itertools import chain, repeat
from typing import Any, TypedDict

import numpy as np
import pandas as pd

from .log_text import get_logger

logger = get_logger(__name__)


# Exact types whose values cannot change, so copies may share them
_IMMUTABLE_TYPES = frozenset({str, int, float, bool, type(None)})


def _is_flat_records(value: Any) -> bool:
    """Return True for a list of dicts whose keys and values are all plain immutable values.

    Every record is checked, as a single nested value anywhere needs a deep copy. Types are
    compared exactly: an instance of a subclass can hold attributes that change.
    """
    return (
        type(value) is list
        and all(kind is dict for kind in set(map(type, value)))
        and _IMMUTABLE_TYPES.issuperset(map(type, chain.from_iterable(value)))
        and _IMMUTABLE_TYPES.issuperset(map(type, chain.from_iterable(map(dict.values, value))))
    )


def _copy_value(value: Any) -> Any:
    """Return an independent copy of a cached value.

    Results are copied on the way in and out so that callers modifying a returned
    DataFrame or list cannot change what later cache hits return.
    """
    if isinstance(value, pd.DataFrame):
        copied = value.copy(deep=True)
        # Even a deep copy shares the lookup tables that pandas builds for an index on first
        # use, so using a returned DataFrame would make the cached one grow
        copied.index = value.index.copy(deep=True)
        copied.columns = value.columns.copy(deep=True)
        return copied
    if _is_flat_records(value):
        # JSON reads: the same isolation as a deep copy, several times faster
        return [record.copy() for record in value]
    return copy.deepcopy(value)


# Size estimates look at this many items of a longer list, or at all of up to twice as many
_SAMPLE_SIZE = 500

# Record fields whose text is shared by all records of a tag
_SHARED_FIELDS = frozenset({"tag", "description"})

# Text above this size, in bytes, is not left to the sample but counted: a few such values
# can take more memory than everything else
_LARGE_TEXT = 1000

# Measured memory of the objects around the data, in bytes: a cache entry, a DataFrame, and a
# DataFrame column that is stored on its own, as text is in pandas 3
_ENTRY_OVERHEAD = 1000
_FRAME_OVERHEAD = 6000
_COLUMN_OVERHEAD = 1200


def _sample(items: list, size: int) -> tuple[list, float]:
    """Return items, or size of them if there are many, and how many items each stands for.

    The sample is random, as at every n-th record a list that repeats its tags in turn could
    show only some of them. The seed is fixed, so equal results get equal estimates.
    """
    count = len(items)
    if count <= 2 * size:
        return items, 1.0
    return random.Random(0).sample(items, size), count / size


def _add_large(values: list, large: dict[int, int]) -> None:
    """Add the sizes of the values above _LARGE_TEXT to large, by id."""
    # Most results have none, and max() finds that out several times faster than a loop
    if max(map(sys.getsizeof, values, repeat(0)), default=0) > _LARGE_TEXT:
        sizes = ((id(value), sys.getsizeof(value, 0)) for value in values)
        large.update((key, size) for key, size in sizes if size > _LARGE_TEXT)


@dataclass(slots=True)
class _Found:
    """An object found by _estimate_size()."""

    size: int
    weight: float  # how many objects it stands for, if it is not shared
    field: Any  # the dict key it was found under
    times: int = 1


def _frame_size(frame: pd.DataFrame, large: dict[int, int]) -> tuple[int, list[tuple[list, float]]]:
    """Return the size of a DataFrame without its Python objects, and a sample of those.

    The sample holds, for each column looked at, values and their weight. The sizes of all
    large values are added to large.
    """
    rows = len(frame)
    # A new frame without attrs, which pandas copies for each column taken from a frame
    frame = pd.DataFrame(frame, copy=False)
    size = _FRAME_OVERHEAD + frame.index.memory_usage(deep=True)
    size += frame.columns.memory_usage(deep=True)
    with_objects = []
    for position, dtype in enumerate(frame.dtypes):
        if isinstance(dtype, np.dtype):
            size += rows * dtype.itemsize
            if dtype.hasobject:
                with_objects.append(position)
        elif isinstance(dtype, pd.StringDtype) and dtype.storage == "python":
            size += rows * np.dtype(object).itemsize + _COLUMN_OVERHEAD
            with_objects.append(position)
        else:
            column = frame.iloc[:, position]
            size += column.memory_usage(index=False, deep=True) + _COLUMN_OVERHEAD

    samples = []
    positions, column_weight = _sample(with_objects, _SAMPLE_SIZE // 5)
    sampled = set(positions)
    for position in with_objects:
        values = frame.iloc[:, position].tolist()
        _add_large(values, large)
        if position not in sampled:
            continue
        values, weight = _sample(values, max(_SAMPLE_SIZE // len(positions), 20))
        samples.append((values, weight * column_weight))
    return int(size), samples


def _estimate_size(value: Any) -> int:
    """Estimate the memory a value takes, in bytes.

    Long lists are measured from a sample. An object found more than once, such as the tag
    name in every record, is shared and counts once. An object found once stands for others
    that are not in the sample. Large text in the values is counted, wherever it is.
    """
    found: dict[int, _Found] = {}  # by id
    large: dict[int, int] = {}  # sizes by id
    stack: list[tuple[Any, float, Any]] = [(value, 1.0, None)]
    while stack:
        item, weight, field = stack.pop()
        known = found.get(id(item))
        if known is not None:
            known.times += 1
            continue
        if isinstance(item, pd.DataFrame):
            size, columns = _frame_size(item, large)
            stack.append((item.attrs, weight, None))
            for values, value_weight in columns:
                stack.extend((child, weight * value_weight, None) for child in values)
        else:
            size = sys.getsizeof(item, 0)
            if isinstance(item, dict):
                stack.extend((key, weight, None) for key in item)
                stack.extend((child, weight, key) for key, child in item.items())
            elif isinstance(item, (list, tuple, set, frozenset)):
                children, child_weight = _sample(list(item), _SAMPLE_SIZE)
                if child_weight > 1:
                    _add_large([i.get("value") if isinstance(i, dict) else i for i in item], large)
                stack.extend((child, weight * child_weight, field) for child in children)
        found[id(item)] = _Found(size, weight, field)

    # Thousands of tags leave many shared names that are in the sample only once. The number
    # found twice tells how many there are in all (Chao's estimate of unseen species). Not
    # used for values: a few shared ones among long unique text would hide most of the text
    once = Counter(item.field for item in found.values() if item.times == 1)
    twice = Counter(item.field for item in found.values() if item.times == 2)
    total = float(sum(large.values()))
    for key, item in found.items():
        if key in large:
            continue
        weight = item.weight if item.times == 1 else 1.0
        if weight > 1 and item.field in _SHARED_FIELDS and twice[item.field]:
            weight = min(weight, 1 + once[item.field] / (2 * twice[item.field]))
        total += item.size * weight
    return int(total)


def _key_part(value: Any) -> Any:
    """Return what stands for a value in a cache key that JSON has no form for."""
    if isinstance(value, (pd.DataFrame, pd.Series, pd.Index, np.ndarray)):
        # Their text leaves out rows, so different data could look the same
        raise TypeError(
            f"A {type(value).__name__} cannot be a cache parameter; pass what identifies it, "
            "such as a name"
        )
    if isinstance(value, Enum):
        return value.value
    return f"{type(value).__qualname__}: {value}"


def _key_text(value: Any) -> str:
    """Return a value of a cache key as text. Lists with another order have another text."""
    return json.dumps(value, sort_keys=True, default=_key_part)


@dataclass
class CacheConfig:
    """Configuration for caching behavior.

    Only reads whose end time is more than ``historical_after`` seconds in the past are
    cached. Searches that find nothing and reads for which the server returns no rows are
    never cached. A read without a value for one of its tags is cached for at most an hour,
    as the values may arrive late.

    Results are copied in and out of the cache. Only a cell of a DataFrame that itself holds a
    list or dict is shared by the copies; IP.21 is not known to send such values.

    Sizes and times are ints: at least 1 for ``max_size`` and ``max_bytes``, at least 0 for
    the others. ``max_bytes`` can also be None.

    Attributes:
        enabled: Enable/disable caching (default: True)
        max_size: Maximum number of cache entries (default: 1000). Use enabled=False, not
            0, to turn caching off
        ttl_search: TTL for search results in seconds (default: 3600 = 1h)
        ttl_metadata: Not used; kept for compatibility
        ttl_historical: TTL for RAW and INT reads in seconds (default: 86400 = 24h)
        ttl_snapshot: Not used: snapshot reads are not cached; kept for compatibility
        ttl_aggregates: TTL for AVG, MIN, MAX and RNG reads in seconds (default: 86400 = 24h)
        historical_after: How long ago, in seconds, a read must end to be cached
            (default: 3600 = 1h). IP.21 can archive values late: store-and-forward
            replays values buffered during an interface outage, and compression holds
            the latest value back until the next one arrives or its maximum time
            passes. A read ending within this margin may still change, so it is not
            cached. With ``server_timezone=None`` on the client, the end time (server
            local time) is compared with this machine's local clock: if the two are in
            different zones, the margin is shifted by the difference. Set
            ``server_timezone`` on the client to compare correctly.
        max_bytes: Memory limit for all entries together, in bytes (default: 512 MiB), or
            None for no limit. The least recently used entries are evicted to stay within
            it, and a result larger than the limit is not cached. Sizes are estimates:
            large results are measured from a sample, to which text values over 1 kB are
            added

    Raises:
        ValueError: If a size or time is not an int or is too small
    """

    enabled: bool = True
    max_size: int = 1000
    ttl_search: int = 3600  # 1 hour
    ttl_metadata: int = 3600  # 1 hour
    ttl_historical: int = 86400  # 24 hours
    ttl_snapshot: int = 60  # 1 minute
    ttl_aggregates: int = 86400  # 24 hours
    # Last, so positional arguments keep their meaning
    historical_after: int = 3600  # 1 hour
    max_bytes: int | None = 512 * 1024**2  # 512 MiB

    def __post_init__(self) -> None:
        """Validate the sizes, the TTLs and the settle margin."""
        for name, minimum, kind in (
            ("max_size", 1, "positive"),
            ("ttl_search", 0, "non-negative"),
            ("ttl_metadata", 0, "non-negative"),
            ("ttl_historical", 0, "non-negative"),
            ("ttl_snapshot", 0, "non-negative"),
            ("ttl_aggregates", 0, "non-negative"),
            ("historical_after", 0, "non-negative"),
            ("max_bytes", 1, "positive"),
        ):
            value = getattr(self, name)
            if name == "max_bytes" and value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ValueError(f"{name} must be a {kind} integer, got {value!r}")


class CacheEntry:
    """Cache entry with TTL support."""

    def __init__(
        self,
        value: Any,
        ttl_seconds: int,
        operation: str = "",
        params: dict[str, Any] | None = None,
        size: int = 0,
        notes: tuple[str, ...] = (),
    ):
        """Initialize cache entry.

        Args:
            value: Value to cache
            ttl_seconds: Time-to-live in seconds
            operation: Operation the value was cached for
            params: Parameters the value was cached with, used by invalidate_where()
            size: Estimated memory of the entry in bytes
            notes: Warnings about the value, for those who get it from the cache
        """
        self.value = value
        self.size = size
        self.operation = operation
        self.params = params or {}
        self.notes = notes
        # Monotonic: unaffected by changes of the system clock
        self.created_at = time.monotonic()
        self.expires_at = self.created_at + ttl_seconds

    def is_expired(self) -> bool:
        """Check if entry has expired."""
        return time.monotonic() >= self.expires_at

    def __repr__(self) -> str:
        """String representation."""
        now = time.monotonic()
        age = now - self.created_at
        ttl_remaining = self.expires_at - now
        return f"CacheEntry(age={age:.1f}s, ttl_remaining={ttl_remaining:.1f}s)"


class CacheStats(TypedDict):
    """What AspenCache.get_stats() returns."""

    enabled: bool
    size: int
    max_size: int
    bytes: int
    max_bytes: int | None
    hits: int
    misses: int
    total_requests: int
    hit_rate_percent: float


class AspenCache:
    """Thread-safe LRU cache with TTL support and a memory limit for Aspen API responses."""

    # Replaced by every invalidation. store() compares it, so that a result requested before
    # one is not stored after it. Set here as well for subclasses with their own __init__()
    _generation: object = object()

    def __init__(self, config: CacheConfig | None = None):
        """Initialize cache with configuration.

        Args:
            config: Cache configuration. If None, uses default config.
        """
        self.config = config or CacheConfig()
        self._cache: dict[str, CacheEntry] = {}
        self._bytes = 0  # sum of the entries' sizes
        self._next_expiry = math.inf  # no entry expires before this time
        self._lock = threading.Lock()
        self._hits = 0
        self._misses = 0

        logger.info(
            f"Initialized AspenCache: enabled={self.config.enabled}, "
            f"max_size={self.config.max_size}, max_bytes={self.config.max_bytes}"
        )

    def _generate_key(self, operation: str, **params: Any) -> str:
        """Generate cache key from operation and parameters.

        Args:
            operation: Operation type (read, search, etc.)
            **params: Parameters to include in key

        Returns:
            SHA-256 hex digest of the operation and parameters

        Raises:
            TypeError: If a parameter is or holds a DataFrame, Series, Index or array
        """
        key_str = _key_text([operation, params])
        return hashlib.sha256(key_str.encode()).hexdigest()

    def _ttl(self, operation: str) -> int:
        """Return the configured TTL of an operation in seconds."""
        ttl_map = {
            "search": self.config.ttl_search,
            "metadata": self.config.ttl_metadata,
            "read_historical": self.config.ttl_historical,
            "read_snapshot": self.config.ttl_snapshot,
            "read_aggregates": self.config.ttl_aggregates,
        }
        return ttl_map.get(operation, 3600)  # Default 1 hour

    def _remove(self, key: str) -> None:
        """Remove an entry, if present, and its size from the total."""
        entry = self._cache.pop(key, None)
        if entry is not None:
            self._bytes -= entry.size

    def _evict_for(self, size: int) -> None:
        """Evict the least recently used entries until one of the given size fits."""
        max_bytes = self.config.max_bytes
        while self._cache and (
            len(self._cache) >= self.config.max_size
            or (max_bytes is not None and self._bytes + size > max_bytes)
        ):
            # Entries are kept in order of use (see get and set), so the first is the LRU
            lru_key = next(iter(self._cache))
            self._remove(lru_key)
            logger.debug(f"Evicted cache entry: {lru_key}")

    def _cleanup_expired(self) -> None:
        """Remove expired entries from cache."""
        if time.monotonic() < self._next_expiry:
            return  # looking at every entry would slow down each hit
        expired_keys = [k for k, v in self._cache.items() if v.is_expired()]
        for key in expired_keys:
            self._remove(key)
        self._next_expiry = min((v.expires_at for v in self._cache.values()), default=math.inf)
        if expired_keys:
            logger.debug(f"Cleaned up {len(expired_keys)} expired cache entries")

    def get(self, operation: str, **params: Any) -> Any | None:
        """Get value from cache if present and not expired.

        Args:
            operation: Operation type
            **params: Parameters that were used for the operation

        Returns:
            Cached value or None if not found or expired
        """
        return self._lookup(operation, params)[0]

    def _lookup(self, operation: str, params: dict[str, Any]) -> tuple[Any | None, tuple[str, ...]]:
        """get(), with the notes of the entry."""
        if not self.config.enabled:
            return None, ()

        key = self._generate_key(operation, **params)

        with self._lock:
            # All of them, so that old results do not wait in memory for the next set()
            self._cleanup_expired()
            entry = self._cache.get(key)

            if entry is None:
                self._misses += 1
                logger.debug(f"Cache miss: {operation} (key={key})")
                return None, ()

            self._hits += 1
            # Move to the end: most recently used
            self._cache[key] = self._cache.pop(key)
            logger.debug(f"Cache hit: {operation} (key={key}, {entry})")
            value = entry.value
        # Copied outside the lock: stored values are never modified in place
        return _copy_value(value), entry.notes

    def set(
        self, operation: str, value: Any, ttl_seconds: int | None = None, **params: Any
    ) -> None:
        """Store value in cache with TTL.

        A value whose estimated size is above ``max_bytes`` is not stored. An older value
        stored for the same operation and parameters is removed all the same.

        Args:
            operation: Operation type
            value: Value to cache
            ttl_seconds: Time-to-live in seconds. If None, uses default for operation.
            **params: Parameters that were used for the operation
        """
        self._store(operation, value, params, ttl_seconds)

    def _store(
        self,
        operation: str,
        value: Any,
        params: dict[str, Any],
        ttl_seconds: int | None = None,
        *,
        generation: object = None,
        notes: Iterable[str] = (),
    ) -> None:
        """set(), with notes, and only if there was no invalidation since generation."""
        if not self.config.enabled:
            return

        if ttl_seconds is None:
            ttl_seconds = self._ttl(operation)

        key = self._generate_key(operation, **params)
        # Copied and measured before taking the lock, so other threads are not held up by
        # large results
        value = _copy_value(value)
        size = _ENTRY_OVERHEAD + _estimate_size((value, params))
        entry = CacheEntry(value, ttl_seconds, operation, dict(params), size, tuple(notes))

        with self._lock:
            if generation is not None and generation is not self._generation:
                # The value may be one that the invalidation was meant to remove
                logger.debug(f"Not cached: {operation} (key={key}), invalidated meanwhile")
                return
            self._cleanup_expired()
            # Replacing an entry moves it to the end and must not evict another one
            self._remove(key)
            max_bytes = self.config.max_bytes
            if max_bytes is not None and size > max_bytes:
                logger.debug(
                    f"Not cached: {operation} (key={key}), about {size} bytes is more than "
                    f"max_bytes={max_bytes}"
                )
                return
            self._evict_for(size)
            self._cache[key] = entry
            self._next_expiry = min(self._next_expiry, entry.expires_at)
            self._bytes += size
            logger.debug(
                f"Cache set: {operation} (key={key}, ttl={ttl_seconds}s, about {size} bytes)"
            )

    def invalidate(self, operation: str | None = None, **params: Any) -> int:
        """Invalidate cache entries.

        Args:
            operation: If specified, only invalidate entries for this operation.
                      If None, clear entire cache.
            **params: If specified, only invalidate entries that have these params with
                these values, whatever other params they have.

        Returns:
            Number of entries invalidated
        """
        if operation is None and not params:
            with self._lock:
                self._generation = object()
                count = len(self._cache)
                self._cache.clear()
                self._bytes = 0
            logger.info(f"Cleared entire cache ({count} entries)")
            return count

        wanted = {name: _key_text(value) for name, value in params.items()}

        def matches(entry_operation: str, entry_params: dict[str, Any]) -> bool:
            return (operation is None or entry_operation == operation) and all(
                name in entry_params and _key_text(entry_params[name]) == text
                for name, text in wanted.items()
            )

        return self.invalidate_where(matches)

    def invalidate_where(self, predicate: Callable[[str, dict[str, Any]], bool]) -> int:
        """Invalidate every entry for which predicate(operation, params) is true.

        Args:
            predicate: Called with each entry's operation and the parameters it was
                cached with. Entries for which it returns True are removed. It may use
                the cache itself.

        Returns:
            Number of entries invalidated
        """
        with self._lock:
            self._generation = object()
            entries = list(self._cache.items())
        # Without the lock, as the predicate may use the cache. An entry stored from here on
        # comes from a request made after this call began, so it can stay
        matching = [(k, entry) for k, entry in entries if predicate(entry.operation, entry.params)]
        count = 0
        with self._lock:
            for key, entry in matching:
                if self._cache.get(key) is entry:
                    self._remove(key)
                    count += 1
        logger.debug(f"Invalidated {count} matching cache entries")
        return count

    def get_stats(self) -> CacheStats:
        """Get cache statistics.

        Returns:
            Dictionary with cache stats: ``enabled``, ``size`` and ``max_size`` (number of
            entries), ``bytes`` (their estimated memory) and ``max_bytes``, ``hits``,
            ``misses``, ``total_requests`` and ``hit_rate_percent``
        """
        with self._lock:
            total_requests = self._hits + self._misses
            hit_rate = (self._hits / total_requests * 100) if total_requests > 0 else 0

            return {
                "enabled": self.config.enabled,
                "size": len(self._cache),
                "max_size": self.config.max_size,
                "bytes": self._bytes,
                "max_bytes": self.config.max_bytes,
                "hits": self._hits,
                "misses": self._misses,
                "total_requests": total_requests,
                "hit_rate_percent": round(hit_rate, 2),
            }

    def clear_stats(self) -> None:
        """Reset hit/miss counters."""
        with self._lock:
            self._hits = 0
            self._misses = 0
        logger.debug("Cache stats cleared")


def _is_original(method: Callable[..., Any], original: Callable[..., Any]) -> bool:
    """Return False if a subclass or an instance has a method of its own instead."""
    return getattr(method, "__func__", None) is original


def lookup(
    cache: AspenCache, operation: str, params: dict[str, Any]
) -> tuple[Any | None, tuple[str, ...]]:
    """Return the cached value, or None, and the notes stored with it.

    A get() of a subclass is called with its public arguments only, and gives no notes.
    """
    if _is_original(cache.get, AspenCache.get):
        return cache._lookup(operation, params)
    return cache.get(operation, **params), ()


def store(
    cache: AspenCache,
    operation: str,
    value: Any,
    params: dict[str, Any],
    *,
    generation: object,
    ttl_seconds: int | None = None,
    notes: Iterable[str] = (),
) -> None:
    """Store a value, unless the cache was invalidated since generation.

    A set() of a subclass is called with its public arguments only, with a lifetime only if one
    is given here. An invalidation in the moment between the check and that call is missed.
    """
    if _is_original(cache.set, AspenCache.set):
        cache._store(operation, value, params, ttl_seconds, generation=generation, notes=notes)
    elif generation is not cache._generation:
        logger.debug(f"Not cached: {operation}, invalidated meanwhile")
    elif ttl_seconds is None:
        cache.set(operation, value, **params)
    else:
        cache.set(operation, value, ttl_seconds=ttl_seconds, **params)
