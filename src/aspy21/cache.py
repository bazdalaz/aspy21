"""Caching layer for Aspen API responses to reduce load and improve performance."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from itertools import chain
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)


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
        return value.copy(deep=True)
    if _is_flat_records(value):
        # JSON reads: the same isolation as a deep copy, several times faster
        return [record.copy() for record in value]
    return copy.deepcopy(value)


@dataclass
class CacheConfig:
    """Configuration for caching behavior.

    Only reads whose end time is more than ``historical_after`` seconds in the past are
    cached, and empty read and search results are never cached.

    Sizes and times are ints: at least 1 for ``max_size``, at least 0 for the others.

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

    def __post_init__(self) -> None:
        """Validate the size, the TTLs and the settle margin."""
        for name, minimum, kind in (
            ("max_size", 1, "positive"),
            ("ttl_search", 0, "non-negative"),
            ("ttl_metadata", 0, "non-negative"),
            ("ttl_historical", 0, "non-negative"),
            ("ttl_snapshot", 0, "non-negative"),
            ("ttl_aggregates", 0, "non-negative"),
            ("historical_after", 0, "non-negative"),
        ):
            value = getattr(self, name)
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
    ):
        """Initialize cache entry.

        Args:
            value: Value to cache
            ttl_seconds: Time-to-live in seconds
            operation: Operation the value was cached for
            params: Parameters the value was cached with, used by invalidate_where()
        """
        self.value = value
        self.operation = operation
        self.params = params or {}
        # Monotonic: unaffected by changes of the system clock
        self.created_at = time.monotonic()
        self.expires_at = self.created_at + ttl_seconds

    def is_expired(self) -> bool:
        """Check if entry has expired."""
        return time.monotonic() > self.expires_at

    def __repr__(self) -> str:
        """String representation."""
        now = time.monotonic()
        age = now - self.created_at
        ttl_remaining = self.expires_at - now
        return f"CacheEntry(age={age:.1f}s, ttl_remaining={ttl_remaining:.1f}s)"


class AspenCache:
    """Thread-safe LRU cache with TTL support for Aspen API responses."""

    def __init__(self, config: CacheConfig | None = None):
        """Initialize cache with configuration.

        Args:
            config: Cache configuration. If None, uses default config.
        """
        self.config = config or CacheConfig()
        self._cache: dict[str, CacheEntry] = {}
        self._lock = threading.Lock()
        self._hits = 0
        self._misses = 0

        logger.info(
            f"Initialized AspenCache: enabled={self.config.enabled}, "
            f"max_size={self.config.max_size}"
        )

    def _generate_key(self, operation: str, **params: Any) -> str:
        """Generate cache key from operation and parameters.

        Args:
            operation: Operation type (read, search, etc.)
            **params: Parameters to include in key

        Returns:
            SHA-256 hex digest of the operation and parameters
        """
        # Sort parameters for consistent keys
        sorted_params = sorted(params.items())

        # Handle special types
        key_data: dict[str, Any] = {"op": operation}
        for k, v in sorted_params:
            if isinstance(v, (list, tuple)):
                # Sort and convert to tuple for consistent hashing
                key_data[k] = tuple(str(x) for x in sorted(v)) if v else ()
            elif isinstance(v, pd.DataFrame):
                # Don't cache DataFrames as keys
                continue
            elif hasattr(v, "value"):  # Enum
                key_data[k] = v.value
            else:
                key_data[k] = v

        # Generate hash
        key_str = json.dumps(key_data, sort_keys=True, default=str)
        return hashlib.sha256(key_str.encode()).hexdigest()

    def _evict_if_needed(self) -> None:
        """Evict the least recently used entry if cache is full (LRU policy)."""
        if self._cache and len(self._cache) >= self.config.max_size:
            # Entries are kept in order of use (see get and set), so the first is the LRU
            lru_key = next(iter(self._cache))
            del self._cache[lru_key]
            logger.debug(f"Evicted cache entry: {lru_key}")

    def _cleanup_expired(self) -> None:
        """Remove expired entries from cache."""
        expired_keys = [k for k, v in self._cache.items() if v.is_expired()]
        for key in expired_keys:
            del self._cache[key]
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
        if not self.config.enabled:
            return None

        key = self._generate_key(operation, **params)

        with self._lock:
            entry = self._cache.get(key)

            if entry is None:
                self._misses += 1
                logger.debug(f"Cache miss: {operation} (key={key})")
                return None

            if entry.is_expired():
                del self._cache[key]
                self._misses += 1
                logger.debug(f"Cache expired: {operation} (key={key})")
                return None

            self._hits += 1
            # Move to the end: most recently used
            self._cache[key] = self._cache.pop(key)
            logger.debug(f"Cache hit: {operation} (key={key}, {entry})")
            value = entry.value
        # Copied outside the lock: stored values are never modified in place
        return _copy_value(value)

    def set(
        self, operation: str, value: Any, ttl_seconds: int | None = None, **params: Any
    ) -> None:
        """Store value in cache with TTL.

        Args:
            operation: Operation type
            value: Value to cache
            ttl_seconds: Time-to-live in seconds. If None, uses default for operation.
            **params: Parameters that were used for the operation
        """
        if not self.config.enabled:
            return

        # Determine TTL based on operation type
        if ttl_seconds is None:
            ttl_map = {
                "search": self.config.ttl_search,
                "metadata": self.config.ttl_metadata,
                "read_historical": self.config.ttl_historical,
                "read_snapshot": self.config.ttl_snapshot,
                "read_aggregates": self.config.ttl_aggregates,
            }
            ttl_seconds = ttl_map.get(operation, 3600)  # Default 1 hour

        key = self._generate_key(operation, **params)
        # Copied before taking the lock, so other threads are not held up by large results
        entry = CacheEntry(_copy_value(value), ttl_seconds, operation, dict(params))

        with self._lock:
            self._cleanup_expired()
            # Replacing an entry moves it to the end and must not evict another one
            self._cache.pop(key, None)
            self._evict_if_needed()
            self._cache[key] = entry
            logger.debug(f"Cache set: {operation} (key={key}, ttl={ttl_seconds}s)")

    def invalidate(self, operation: str | None = None, **params: Any) -> int:
        """Invalidate cache entries.

        Args:
            operation: If specified, only invalidate entries for this operation.
                      If None, clear entire cache.
            **params: If specified, only invalidate entries matching these params.

        Returns:
            Number of entries invalidated
        """
        with self._lock:
            if operation is None and not params:
                # Clear entire cache
                count = len(self._cache)
                self._cache.clear()
                logger.info(f"Cleared entire cache ({count} entries)")
                return count

            # Invalidate specific entry
            key = self._generate_key(operation or "", **params)
            if key in self._cache:
                del self._cache[key]
                logger.debug(f"Invalidated cache entry: {operation} (key={key})")
                return 1

            return 0

    def invalidate_where(self, predicate: Callable[[str, dict[str, Any]], bool]) -> int:
        """Invalidate every entry for which predicate(operation, params) is true.

        Args:
            predicate: Called with each entry's operation and the parameters it was
                cached with. Entries for which it returns True are removed.

        Returns:
            Number of entries invalidated
        """
        with self._lock:
            keys = [k for k, v in self._cache.items() if predicate(v.operation, v.params)]
            for key in keys:
                del self._cache[key]
        logger.debug(f"Invalidated {len(keys)} matching cache entries")
        return len(keys)

    def get_stats(self) -> dict[str, Any]:
        """Get cache statistics.

        Returns:
            Dictionary with cache stats: hits, misses, hit_rate, size, etc.
        """
        with self._lock:
            total_requests = self._hits + self._misses
            hit_rate = (self._hits / total_requests * 100) if total_requests > 0 else 0

            return {
                "enabled": self.config.enabled,
                "size": len(self._cache),
                "max_size": self.config.max_size,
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
