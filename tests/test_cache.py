"""Tests for caching functionality."""

import copy
import threading
import time
from collections import OrderedDict
from datetime import date
from typing import Any

import numpy as np
import pandas as pd
import pytest

from aspy21 import AspenCache, CacheConfig, ReaderType


class TestCacheConfig:
    """Test CacheConfig dataclass."""

    def test_default_config(self):
        """Test default configuration values."""
        config = CacheConfig()

        assert config.enabled is True
        assert config.max_size == 1000
        assert config.ttl_search == 3600  # 1 hour
        assert config.ttl_metadata == 3600  # 1 hour
        assert config.ttl_historical == 86400  # 24 hours
        assert config.ttl_snapshot == 60  # 1 minute
        assert config.ttl_aggregates == 86400  # 24 hours

    def test_custom_config(self):
        """Test custom configuration."""
        config = CacheConfig(
            enabled=False,
            max_size=500,
            ttl_search=1800,
            ttl_historical=43200,
        )

        assert config.enabled is False
        assert config.max_size == 500
        assert config.ttl_search == 1800
        assert config.ttl_historical == 43200


class TestAspenCache:
    """Test AspenCache class."""

    def test_cache_initialization(self):
        """Test cache initialization."""
        cache = AspenCache()

        assert cache.config.enabled is True
        stats = cache.get_stats()
        assert stats["size"] == 0
        assert stats["hits"] == 0
        assert stats["misses"] == 0

    def test_cache_initialization_with_config(self):
        """Test cache initialization with custom config."""
        config = CacheConfig(max_size=100, ttl_search=600)
        cache = AspenCache(config)

        assert cache.config.max_size == 100
        assert cache.config.ttl_search == 600

    def test_cache_disabled(self):
        """Test cache when disabled."""
        config = CacheConfig(enabled=False)
        cache = AspenCache(config)

        # Try to set and get
        cache.set("test", "value", key="test")
        result = cache.get("test", key="test")

        assert result is None
        stats = cache.get_stats()
        assert stats["hits"] == 0
        assert stats["misses"] == 0

    def test_cache_set_and_get(self):
        """Test basic cache set and get."""
        cache = AspenCache()

        # Set a value
        cache.set("read", {"data": "test"}, tags=["TAG1"], start="2025-01-01")

        # Get the value
        result = cache.get("read", tags=["TAG1"], start="2025-01-01")

        assert result == {"data": "test"}

        stats = cache.get_stats()
        assert stats["hits"] == 1
        assert stats["misses"] == 0
        assert stats["size"] == 1

    def test_cache_miss(self):
        """Test cache miss."""
        cache = AspenCache()

        # Try to get non-existent value
        result = cache.get("read", tags=["TAG_MISSING"])

        assert result is None

        stats = cache.get_stats()
        assert stats["hits"] == 0
        assert stats["misses"] == 1

    def test_cache_ttl_expiration(self):
        """Test that cache entries expire after TTL."""
        cache = AspenCache()

        # Set with 1 second TTL
        cache.set("test", "value", ttl_seconds=1, key="test_key")

        # Immediately should be in cache
        assert cache.get("test", key="test_key") == "value"

        # Wait for expiration
        time.sleep(1.1)

        # Should be expired
        assert cache.get("test", key="test_key") is None

        stats = cache.get_stats()
        assert stats["hits"] == 1
        assert stats["misses"] == 1

    def test_cache_lru_eviction(self):
        """Test LRU eviction when cache is full."""
        config = CacheConfig(max_size=3)
        cache = AspenCache(config)

        # Fill cache
        cache.set("test", "value1", key=1)
        time.sleep(0.01)  # Ensure different timestamps
        cache.set("test", "value2", key=2)
        time.sleep(0.01)
        cache.set("test", "value3", key=3)

        assert cache.get_stats()["size"] == 3

        # Add one more - should evict oldest (key=1)
        cache.set("test", "value4", key=4)

        assert cache.get_stats()["size"] == 3
        assert cache.get("test", key=1) is None  # Evicted
        assert cache.get("test", key=2) == "value2"  # Still there
        assert cache.get("test", key=3) == "value3"  # Still there
        assert cache.get("test", key=4) == "value4"  # New entry

    def test_eviction_keeps_recently_used(self):
        """A cache hit makes an entry the most recently used, so it is evicted last."""
        cache = AspenCache(CacheConfig(max_size=3))
        for key in (1, 2, 3):
            cache.set("test", f"value{key}", key=key)

        assert cache.get("test", key=1) == "value1"  # 2 is now least recently used
        cache.set("test", "value4", key=4)

        assert cache.get("test", key=2) is None
        assert cache.get("test", key=1) == "value1"

    def test_replacing_entry_does_not_evict(self):
        """Setting an existing key in a full cache replaces it without evicting another."""
        cache = AspenCache(CacheConfig(max_size=2))
        cache.set("test", "value1", key=1)
        cache.set("test", "value2", key=2)

        cache.set("test", "new1", key=1)

        assert cache.get("test", key=1) == "new1"
        assert cache.get("test", key=2) == "value2"

    def test_cache_invalidate_all(self):
        """Test invalidating entire cache."""
        cache = AspenCache()

        # Add some entries
        cache.set("test", "value1", key=1)
        cache.set("test", "value2", key=2)
        cache.set("test", "value3", key=3)

        assert cache.get_stats()["size"] == 3

        # Invalidate all
        count = cache.invalidate()

        assert count == 3
        assert cache.get_stats()["size"] == 0

    def test_cache_invalidate_specific(self):
        """Test invalidating specific entry."""
        cache = AspenCache()

        # Add entries
        cache.set("read", "value1", tags=["TAG1"])
        cache.set("read", "value2", tags=["TAG2"])

        # Invalidate one specific entry
        count = cache.invalidate("read", tags=["TAG1"])

        assert count == 1
        assert cache.get("read", tags=["TAG1"]) is None
        assert cache.get("read", tags=["TAG2"]) == "value2"

    @pytest.mark.parametrize(
        ("operation", "params", "left"),
        [
            ("search", {}, ["r1", "r2"]),
            ("read", {}, ["s1", "s2"]),
            ("read", {"n": 1}, ["r2", "s1", "s2"]),
            (None, {"n": 1}, ["r2", "s2"]),
            ("read", {"tags": ["B", "A"]}, ["r2", "s1", "s2"]),
            ("read", {"tags": ["A", "B"]}, ["r1", "r2", "s1", "s2"]),
            ("read", {"n": 1, "tags": ["C"]}, ["r1", "r2", "s1", "s2"]),
            ("read", {"other": None}, ["r1", "r2", "s1", "s2"]),
            ("other", {}, ["r1", "r2", "s1", "s2"]),
        ],
    )
    def test_invalidate_filters(self, operation, params, left):
        """Entries of the operation that have the given parameters, whatever others they have."""
        cache = AspenCache()
        entries: dict[str, tuple[str, dict]] = {
            "r1": ("read", {"n": 1, "tags": ["B", "A"]}),
            "r2": ("read", {"n": 2, "tags": ["C"]}),
            "s1": ("search", {"n": 1}),
            "s2": ("search", {"n": 2}),
        }
        for value, (entry_operation, entry_params) in entries.items():
            cache.set(entry_operation, value, **entry_params)

        assert cache.invalidate(operation, **params) == 4 - len(left)
        assert [v for v, (op, p) in entries.items() if cache.get(op, **p) == v] == left

    def test_cache_stats(self):
        """Test cache statistics."""
        cache = AspenCache()

        # Initial stats
        stats = cache.get_stats()
        assert stats["enabled"] is True
        assert stats["size"] == 0
        assert stats["hits"] == 0
        assert stats["misses"] == 0
        assert stats["total_requests"] == 0
        assert stats["hit_rate_percent"] == 0

        # Add and retrieve data
        cache.set("test", "value", key=1)
        cache.get("test", key=1)  # hit
        cache.get("test", key=2)  # miss
        cache.get("test", key=1)  # hit

        stats = cache.get_stats()
        assert stats["size"] == 1
        assert stats["hits"] == 2
        assert stats["misses"] == 1
        assert stats["total_requests"] == 3
        assert stats["hit_rate_percent"] == 66.67

    def test_cache_key_generation_consistency(self):
        """The order of the parameters does not matter, the order within a list does."""
        cache = AspenCache()
        cache.set("read", "value", tags=["TAG2", "TAG1"], start="2025-01-01")

        assert cache.get("read", start="2025-01-01", tags=["TAG2", "TAG1"]) == "value"
        assert cache.get("read", tags=["TAG1", "TAG2"], start="2025-01-01") is None

    @pytest.mark.parametrize(
        ("one", "other"),
        [
            pytest.param([1], ["1"], id="number-and-text"),
            pytest.param([["A", "B"]], ["['A', 'B']"], id="list-and-text"),
            pytest.param(date(2025, 1, 1), "2025-01-01", id="date-and-text"),
            pytest.param(None, "None", id="none-and-text"),
        ],
    )
    def test_different_values_with_the_same_text(self, one, other):
        cache = AspenCache()
        cache.set("read", "value", key=one)
        assert cache.get("read", key=one) == "value"
        assert cache.get("read", key=other) is None

    def test_enum_and_its_value_are_the_same(self):
        cache = AspenCache()
        cache.set("read", "value", types=[ReaderType.RAW], one=ReaderType.RAW)
        assert cache.get("read", types=["RAW"], one="RAW") == "value"

    def test_parameter_named_like_the_operation(self):
        cache = AspenCache()
        cache.set("one", "value", op="two")
        assert cache.get("two", op="two") is None

    @pytest.mark.parametrize("nested", [False, True])
    @pytest.mark.parametrize(
        "data",
        [pd.DataFrame({"a": [1]}), pd.Series([1]), pd.Index([1]), np.array([1])],
        ids=lambda data: type(data).__name__,
    )
    def test_data_as_parameter_is_refused(self, data, nested):
        cache = AspenCache()
        value = [data] if nested else data
        for call in (
            lambda: cache.set("read", "value", data=value),
            lambda: cache.get("read", data=value),
            lambda: cache.invalidate("read", data=value),
        ):
            with pytest.raises(TypeError, match=f"A {type(data).__name__} cannot be a cache"):
                call()

    def test_cache_with_different_parameters(self):
        """Test that different parameters create different cache entries."""
        cache = AspenCache()

        # Set different entries
        cache.set("read", "data1", tags=["TAG1"], start="2025-01-01")
        cache.set("read", "data2", tags=["TAG1"], start="2025-01-02")
        cache.set("read", "data3", tags=["TAG2"], start="2025-01-01")

        # Retrieve each
        assert cache.get("read", tags=["TAG1"], start="2025-01-01") == "data1"
        assert cache.get("read", tags=["TAG1"], start="2025-01-02") == "data2"
        assert cache.get("read", tags=["TAG2"], start="2025-01-01") == "data3"

    def test_cache_clear_stats(self):
        """Test clearing statistics."""
        cache = AspenCache()

        # Generate some stats
        cache.set("test", "value", key=1)
        cache.get("test", key=1)
        cache.get("test", key=2)

        stats = cache.get_stats()
        assert stats["hits"] > 0
        assert stats["misses"] > 0

        # Clear stats
        cache.clear_stats()

        stats = cache.get_stats()
        assert stats["hits"] == 0
        assert stats["misses"] == 0
        assert stats["size"] == 1  # Data still there, just stats cleared

    def test_cache_with_dataframe(self):
        """Test caching pandas DataFrame."""
        cache = AspenCache()

        df = pd.DataFrame({"time": [1, 2, 3], "value": [10.5, 20.3, 30.1]})

        # Cache DataFrame
        cache.set("read", df, tags=["TAG1"])

        # Retrieve
        result = cache.get("read", tags=["TAG1"])

        assert isinstance(result, pd.DataFrame)
        pd.testing.assert_frame_equal(result, df)

    @pytest.mark.parametrize(
        ("operation", "lifetime"),
        [
            ("search", 100),
            ("metadata", 200),
            ("read_historical", 300),
            ("read_snapshot", 400),
            ("read_aggregates", 500),
            ("another operation", 3600),
        ],
    )
    def test_lifetime_of_each_operation(self, monkeypatch, operation, lifetime):
        """An entry is there until just before its lifetime ends, and gone just after it."""
        now = 1000.0
        monkeypatch.setattr("aspy21.cache.time.monotonic", lambda: now)
        cache = AspenCache(
            CacheConfig(
                ttl_search=100,
                ttl_metadata=200,
                ttl_historical=300,
                ttl_snapshot=400,
                ttl_aggregates=500,
            )
        )
        cache.set(operation, "data", key=1)

        now = 1000.0 + lifetime - 0.1
        assert cache.get(operation, key=1) == "data"
        now = 1000.0 + lifetime + 0.1
        assert cache.get(operation, key=1) is None


class TestCacheCopies:
    """Cached values are isolated from the objects passed in and handed out."""

    def test_get_returns_copy_of_dataframe(self):
        cache = AspenCache()
        cache.set("test", pd.DataFrame({"a": [1, 2]}), key=1)
        first = cache.get("test", key=1)
        assert isinstance(first, pd.DataFrame)
        first.loc[0, "a"] = 99
        cached = cache.get("test", key=1)
        assert isinstance(cached, pd.DataFrame)
        pd.testing.assert_frame_equal(cached, pd.DataFrame({"a": [1, 2]}))

    def test_set_stores_copy_of_dataframe(self):
        cache = AspenCache()
        df = pd.DataFrame({"a": [1, 2]})
        cache.set("test", df, key=1)
        df.loc[0, "a"] = 99
        cached = cache.get("test", key=1)
        assert isinstance(cached, pd.DataFrame)
        pd.testing.assert_frame_equal(cached, pd.DataFrame({"a": [1, 2]}))

    def test_get_returns_deep_copy_of_records(self):
        cache = AspenCache()
        cache.set("test", [{"value": 1}], key=1)
        first = cache.get("test", key=1)
        assert isinstance(first, list)
        first[0]["value"] = 99
        first.append({"value": 2})
        assert cache.get("test", key=1) == [{"value": 1}]

    def test_set_stores_deep_copy_of_records(self):
        cache = AspenCache()
        records = [{"value": 1}]
        cache.set("test", records, key=1)
        records[0]["value"] = 99
        assert cache.get("test", key=1) == [{"value": 1}]

    @pytest.mark.parametrize("nested_at", [0, 1, 2])
    @pytest.mark.parametrize("nested", [[1, 2], {"a": [1, 2]}], ids=["list", "dict"])
    def test_nested_value_in_any_record_is_isolated(self, nested, nested_at):
        """One nested value among flat records, the last one included, is copied deeply."""
        records: list[dict[str, Any]] = [{"value": 0}, {"value": 1}, {"value": 2}]
        records[nested_at]["value"] = nested
        expected = copy.deepcopy(records)

        def change(value: Any) -> None:
            inner = value[nested_at]["value"]
            (inner["a"] if isinstance(inner, dict) else inner).append(99)

        cache = AspenCache()
        cache.set("test", records, key=1)
        change(records)
        first = cache.get("test", key=1)
        assert first == expected
        change(first)
        assert cache.get("test", key=1) == expected

    def test_adding_and_removing_fields_is_isolated(self):
        cache = AspenCache()
        records: list[dict[str, Any]] = [{"tag": "T1", "value": 1.5}, {"tag": "T2", "value": None}]
        expected = copy.deepcopy(records)
        cache.set("test", records, key=1)
        records[0]["extra"] = 1
        del records[1]
        first = cache.get("test", key=1)
        assert isinstance(first, list)
        assert first == expected
        del first[0]["value"]
        first[1]["extra"] = 1
        first.clear()
        assert cache.get("test", key=1) == expected

    @pytest.mark.parametrize("in_key", [False, True], ids=["value", "key"])
    def test_str_subclass_with_attributes_is_isolated(self, in_key):
        """A subclass of an immutable type can hold attributes that change."""

        class Label(str):
            notes: list[str]

        label = Label("T1")
        label.notes = []
        cache = AspenCache()
        cache.set("test", [{label: 1} if in_key else {"tag": label}], key=1)
        label.notes.append("changed")

        def cached_label() -> Label:
            record = cache.get("test", key=1)[0]  # type: ignore[index]
            return next(iter(record if in_key else record.values()))

        first = cached_label()
        assert type(first) is Label
        assert first.notes == []
        first.notes.append("changed")
        assert cached_label().notes == []

    @pytest.mark.parametrize(
        "value",
        [
            [],
            {},
            "text",
            ["T1", "T2"],
            [{}],
            [{"name": "T1", "description": ""}],
            [{"a": 1, "b": 1.0, "c": True, "d": None, "e": "x"}],
            [{"a": 1}, None],
            [{"a": 1}, ["b"]],
            [OrderedDict(a=1), {"a": 1}],
            ({"a": 1},),
        ],
        ids=repr,
    )
    def test_types_are_kept(self, value):
        cache = AspenCache()
        cache.set("test", value, key=1)
        result = cache.get("test", key=1)
        # repr tells 1, 1.0 and True apart and names container types
        assert repr(result) == repr(value)
        assert type(result) is type(value)

    def test_dataframe_attrs_are_isolated(self):
        cache = AspenCache()
        df = pd.DataFrame({"a": [1]})
        df.attrs["descriptions"] = {"T1": "one"}
        cache.set("test", df, key=1)
        df.attrs["descriptions"]["T1"] = "changed"
        for _ in range(2):
            result = cache.get("test", key=1)
            assert isinstance(result, pd.DataFrame)
            assert result.attrs == {"descriptions": {"T1": "one"}}
            result.attrs["descriptions"]["T1"] = "changed"


class TestInvalidateWhere:
    """Tests for AspenCache.invalidate_where()."""

    def test_removes_matching_entries(self):
        cache = AspenCache()
        cache.set("a", 1, tag="X")
        cache.set("a", 2, tag="Y")
        cache.set("b", 3, tag="X")

        count = cache.invalidate_where(lambda op, params: params.get("tag") == "X")

        assert count == 2
        assert cache.get("a", tag="Y") == 2
        assert cache.get("a", tag="X") is None
        assert cache.get("b", tag="X") is None

    def test_predicate_sees_operation(self):
        cache = AspenCache()
        cache.set("a", 1, tag="X")
        cache.set("b", 2, tag="X")

        assert cache.invalidate_where(lambda op, params: op == "b") == 1
        assert cache.get("a", tag="X") == 1

    def test_predicate_may_use_the_cache(self):
        cache = AspenCache()
        for n in range(3):
            cache.set("read", f"value{n}", n=n)

        def matches(operation: str, params: dict) -> bool:
            if params["n"] == 0:
                cache.set("read", "newer", n=0)  # stored after the call began: stays
            return cache.get(operation, **params) != "value1"

        # In a daemon thread, so that a deadlock fails the test and does not hang it
        counts: list[int] = []
        thread = threading.Thread(
            target=lambda: counts.append(cache.invalidate_where(matches)), daemon=True
        )
        thread.start()
        thread.join(10)
        assert counts == [1]
        assert [cache.get("read", n=n) for n in range(3)] == ["newer", "value1", None]

    def test_no_match_returns_zero(self):
        cache = AspenCache()
        cache.set("a", 1, tag="X")

        assert cache.invalidate_where(lambda op, params: False) == 0
        assert cache.get_stats()["size"] == 1
