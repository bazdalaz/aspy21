"""Tests for the cache memory limit (CacheConfig.max_bytes) and the size estimate."""

from __future__ import annotations

import gc
import logging
import random
import threading
import tracemalloc
from collections.abc import Callable
from typing import Any

import pandas as pd
import pytest

from aspy21 import AspenCache, CacheConfig
from aspy21.cache import _estimate_size

MIB = 1024**2


def text(size: int) -> str:
    return "x" * size


def total(cache: AspenCache) -> int:
    """The sum over the entries, which the reported total must equal."""
    return sum(entry.size for entry in cache._cache.values())


def stored(cache: AspenCache) -> list[Any]:
    return [entry.params["n"] for entry in cache._cache.values()]


class TestMaxBytesConfig:
    def test_default(self):
        assert CacheConfig().max_bytes == 512 * 1024**2

    @pytest.mark.parametrize("value", [None, 1, 10 * MIB])
    def test_accepted(self, value):
        assert CacheConfig(max_bytes=value).max_bytes == value

    @pytest.mark.parametrize("value", [0, -1, 1.5, 1e9, True, "10"])
    def test_rejected(self, value):
        with pytest.raises(ValueError, match="max_bytes must be a positive integer"):
            CacheConfig(max_bytes=value)

    def test_is_the_last_field(self):
        """Positional arguments keep their meaning."""
        assert list(CacheConfig.__dataclass_fields__)[-2:] == ["historical_after", "max_bytes"]


class TestEviction:
    def test_least_recently_used_entries_make_room(self):
        cache = AspenCache(CacheConfig(max_bytes=5 * MIB))
        for n in range(4):
            cache.set("read", text(MIB), n=n)
        assert cache.get("read", n=0) is not None

        cache.set("read", text(3 * MIB), n=4)

        assert stored(cache) == [0, 4]
        stats = cache.get_stats()
        assert 4 * MIB < stats["bytes"] == total(cache) <= 5 * MIB

    def test_too_large_value_is_not_cached_and_evicts_nothing(self, caplog):
        cache = AspenCache(CacheConfig(max_size=2, max_bytes=2 * MIB))
        cache.set("read", text(100), n=0)
        cache.set("read", text(100), n=1)
        before = cache.get_stats()["bytes"]

        with caplog.at_level(logging.DEBUG, logger="aspy21.cache"):
            cache.set("read", text(2 * MIB), n=2)

        assert stored(cache) == [0, 1]
        assert cache.get_stats()["bytes"] == before
        assert "Not cached" in caplog.text
        assert "Evicted" not in caplog.text

    def test_too_large_value_removes_the_one_it_replaces(self):
        """The older value must not be returned after set() was called with a newer one."""
        cache = AspenCache(CacheConfig(max_bytes=MIB))
        cache.set("read", "old", n=0)
        cache.set("read", text(MIB), n=0)
        assert cache.get("read", n=0) is None
        assert cache.get_stats()["bytes"] == 0

    def test_no_limit(self):
        cache = AspenCache(CacheConfig(max_bytes=None))
        for n in range(3):
            cache.set("read", text(10 * MIB), n=n)
        assert stored(cache) == [0, 1, 2]
        assert cache.get_stats()["max_bytes"] is None
        assert cache.get_stats()["bytes"] > 30 * MIB

    def test_max_size_still_applies(self):
        cache = AspenCache(CacheConfig(max_size=2))
        for n in range(4):
            cache.set("read", "value", n=n)
        assert stored(cache) == [2, 3]
        assert cache.get_stats()["bytes"] == total(cache)


class TestByteTotal:
    def test_using_a_result_does_not_grow_the_entry(self):
        """pandas builds lookup tables on an index when it is used."""
        cache = AspenCache()
        frame = make_frame(1, 5000, number)
        cache.set("read", frame, n=0)
        for used in (frame, cache.get("read", n=0)):
            assert used is not None
            used.reindex(used.index[::2])
            assert "AREA_0.PV" in used.columns
            assert used.index.get_loc(used.index[7]) == 7

        (entry,) = cache._cache.values()
        for stored_axis, frame_axis in zip(entry.value.axes, frame.axes, strict=True):
            fresh = frame_axis.copy(deep=True)
            assert stored_axis.memory_usage(deep=True) == fresh.memory_usage(deep=True)

    def test_copies_keep_the_index(self):
        cache = AspenCache()
        frame = make_frame(2, 10, number).rename_axis(index="time", columns="tag")
        cache.set("read", frame, n=0)
        result = cache.get("read", n=0)
        assert result is not None
        pd.testing.assert_frame_equal(result, frame, check_freq=True)

    def test_replacing(self):
        cache = AspenCache()
        cache.set("read", text(MIB), n=0)
        cache.set("read", text(10), n=0)
        assert 0 < cache.get_stats()["bytes"] == total(cache) < MIB

    def test_replacing_with_the_same_size_does_not_evict(self):
        cache = AspenCache(CacheConfig(max_bytes=5 * MIB))
        cache.set("read", text(2 * MIB), n=0)
        cache.set("read", text(2 * MIB), n=1)
        cache.set("read", text(2 * MIB), n=1)
        assert stored(cache) == [0, 1]

    @pytest.mark.parametrize(
        "remove",
        [
            lambda cache: cache.invalidate("read", n=0),
            lambda cache: cache.invalidate_where(lambda op, params: params["n"] == 0),
        ],
        ids=["invalidate", "invalidate_where"],
    )
    def test_invalidate(self, remove: Callable[[AspenCache], int]):
        cache = AspenCache()
        cache.set("read", text(MIB), n=0)
        cache.set("read", text(10), n=1)
        assert remove(cache) == 1
        assert 0 < cache.get_stats()["bytes"] == total(cache) < MIB

    def test_clear(self):
        cache = AspenCache()
        cache.set("read", text(MIB), n=0)
        cache.invalidate()
        assert cache.get_stats()["bytes"] == 0

    @pytest.mark.parametrize("found_by", ["get", "set"])
    def test_expiry(self, found_by, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr("aspy21.cache.time.monotonic", lambda: now[0])
        cache = AspenCache()
        cache.set("read", text(MIB), n=0)
        now[0] += 24 * 3600
        if found_by == "get":  # of any entry
            assert cache.get("read", n=2) is None
        else:
            cache.set("read", text(10), n=1)
        assert cache.get_stats()["bytes"] == total(cache) < MIB

    def test_each_entry_leaves_at_its_time(self, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr("aspy21.cache.time.monotonic", lambda: now[0])
        cache = AspenCache()
        for ttl in (30, 10, 20, 0):
            cache.set("read", ttl, ttl_seconds=ttl, n=ttl)
        for seconds, left in [(0, 3), (10, 2), (15, 2), (20, 1), (29, 1), (30, 0)]:
            now[0] = 1000.0 + seconds
            cache.get("read", n="other")
            assert cache.get_stats()["size"] == left
        cache.set("read", 1, ttl_seconds=5, n=1)
        now[0] += 5
        assert cache.get("read", n=1) is None

    def test_stats_keep_their_keys(self):
        assert set(AspenCache().get_stats()) == {
            "enabled",
            "size",
            "max_size",
            "bytes",
            "max_bytes",
            "hits",
            "misses",
            "total_requests",
            "hit_rate_percent",
        }

    def test_concurrent_use(self):
        """Set, get, invalidation, eviction and expiry in several threads at once."""
        limit = 200_000
        cache = AspenCache(CacheConfig(max_size=30, max_bytes=limit))
        errors: list[Exception] = []
        over_limit: list[int] = []
        barrier = threading.Barrier(8)

        def work(seed: int) -> None:
            rng = random.Random(seed)
            barrier.wait()
            try:
                for _ in range(1500):
                    n = rng.randrange(60)
                    action = rng.random()
                    if action < 0.6:
                        # A negative TTL has expired already
                        value = text(rng.randrange(20_000))
                        cache.set("read", value, ttl_seconds=rng.choice([60, 60, -1]), n=n)
                    elif action < 0.8:
                        cache.get("read", n=n)
                    elif action < 0.9:
                        cache.invalidate("read", n=n)
                    elif action < 0.99:
                        cache.invalidate_where(lambda op, params, n=n: params["n"] == n)
                    else:
                        cache.invalidate()
                    used = cache.get_stats()["bytes"]
                    if not 0 <= used <= limit:
                        over_limit.append(used)
            except Exception as error:  # noqa: BLE001 - reported by the main thread
                errors.append(error)

        threads = [threading.Thread(target=work, args=(seed,)) for seed in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        assert over_limit == []
        assert cache.get_stats()["bytes"] == total(cache)
        cache.invalidate()
        assert cache.get_stats()["bytes"] == 0


def make_records(tags: int, rows: int, value: Callable[[int, int], Any], description: bool) -> list:
    """Records as a JSON read returns them: tag names and descriptions are shared."""
    names = [f"AREA_{tag}.PV" for tag in range(tags)]
    descriptions = [f"Temperature after heat exchanger number {tag}" for tag in range(tags)]
    records = []
    for row in range(rows):
        for tag in range(tags):
            record = {
                "timestamp": f"2025-01-01T{row:09d}",
                "tag": names[tag],
                "value": value(tag, row),
            }
            if description:
                record["description"] = descriptions[tag]
            records.append(record)
    return records


def number(tag: int, row: int) -> float:
    return row * 0.1


def long_text_in_one_tag(tag: int, row: int) -> object:
    return f"{row:0200d}" if tag == 1 else row * 0.1


STATES = [f"STATE {n}" for n in range(200)]


def some_values_shared(tag: int, row: int) -> str:
    return STATES[row // 5 % 200] if row % 5 == 0 else f"{row:0900d}"


def make_frame(tags: int, rows: int, value: Callable[[int, int], Any]) -> pd.DataFrame:
    return pd.DataFrame(
        {f"AREA_{tag}.PV": [value(tag, row) for row in range(rows)] for tag in range(tags)},
        index=pd.date_range("2025-01-01", periods=rows, freq="min"),
    )


def text_value(tag: int, row: int) -> str:
    return f"BATCH-{tag}-{row}"


class TestEstimate:
    @pytest.mark.parametrize(
        "make",
        [
            lambda: make_records(1, 900, number, False),
            lambda: make_records(6, 5000, number, False),
            lambda: make_records(6, 5000, number, True),
            lambda: make_records(6, 5000, long_text_in_one_tag, False),
            lambda: make_records(1, 20_000, some_values_shared, False),
            lambda: make_records(2000, 15, number, True),
            lambda: [f"AREA_{n}.PV" for n in range(20_000)],
            lambda: make_frame(6, 20_000, number),
        ],
        ids=[
            "measured completely",
            "few tags",
            "descriptions",
            "one tag with long text",
            "some values shared",
            "many tags",
            "tag names",
            "number frame",
        ],
    )
    def test_close_to_the_allocated_memory(self, make: Callable[[], Any]):
        make()  # anything created once only is created now
        gc.collect()
        tracemalloc.start()
        try:
            value = make()
            gc.collect()
            allocated = tracemalloc.get_traced_memory()[0]
        finally:
            tracemalloc.stop()
        assert _estimate_size(value) == pytest.approx(allocated, rel=0.15)

    @pytest.mark.parametrize("dtype", [object, "string[python]"])
    def test_text_frame(self, dtype):
        rows = 5000
        frame = make_frame(3, rows, text_value).astype(dtype)
        strings = sum(len(text_value(tag, row)) for tag in range(3) for row in range(rows))
        # Per value: a pointer and the string object (49 bytes in Python 3.11, 41 from 3.12)
        expected = strings + 3 * rows * (8 + 45) + 8 * rows
        assert _estimate_size(frame) == pytest.approx(expected, rel=0.15)

    @pytest.mark.parametrize("position", [0, 777, 4999])
    @pytest.mark.parametrize(
        "make",
        [
            lambda values: [{"tag": "A", "value": value} for value in values],
            lambda values: values,
            lambda values: pd.DataFrame({"A": pd.Series(values, dtype=object)}),
            lambda values: pd.DataFrame({"A": pd.Series(values, dtype="string[python]")}),
            lambda values: pd.DataFrame(
                [values[i : i + 1000] for i in range(0, 5000, 1000)], dtype=object
            ),
        ],
        ids=["records", "list", "object frame", "string frame", "wide frame"],
    )
    def test_one_large_text_is_found_anywhere(self, make, position):
        values = [f"value {n}" for n in range(5000)]
        plain = _estimate_size(make(list(values)))
        values[position] = text(20 * MIB)
        assert _estimate_size(make(values)) - plain == pytest.approx(20 * MIB, rel=0.01)

    def test_large_texts_count_once_each(self):
        shared = text(2000)
        records = [{"value": shared if n % 2 else text(2000) + str(n)} for n in range(5000)]
        assert _estimate_size(records) == pytest.approx(2500 * 2050 + 5000 * 190, rel=0.15)

    def test_large_text_is_not_cached_above_the_limit(self):
        cache = AspenCache(CacheConfig(max_bytes=MIB))
        records = [{"value": float(n)} for n in range(1100)]
        records[611]["value"] = text(20 * MIB)  # type: ignore[assignment]
        cache.set("read", records, n=0)
        assert cache.get_stats()["size"] == 0

    def test_shared_text_counts_once(self):
        """A description column holds the same string in every row."""
        rows = 5000
        frame = pd.DataFrame({"d": pd.Series([text(10_000)] * rows, dtype=object)})
        assert _estimate_size(frame) < 100_000

    def test_other_extension_columns(self):
        frame = pd.DataFrame({"n": pd.array([1, None] * 5000, dtype="Int64")})
        assert _estimate_size(frame) == pytest.approx(10_000 * 9, rel=0.15)

    def test_attrs_count(self):
        frame = pd.DataFrame({"a": [1.0]})
        plain = _estimate_size(frame)
        frame.attrs["tag_descriptions"] = {"a": text(50_000)}
        assert _estimate_size(frame) - plain > 50_000

    def test_wide_text_frame_looks_at_some_columns(self):
        """Text in thousands of columns must not take a pass over every value."""
        columns = {f"T{n}": [f"value {n} {row}" for row in range(50)] for n in range(1000)}
        frame = pd.DataFrame(columns, dtype=object)
        strings = sum(len(value) for values in columns.values() for value in values)
        assert _estimate_size(frame) == pytest.approx(strings + 50_000 * (8 + 45), rel=0.15)

    def test_nested_and_cyclic_values(self):
        cyclic: list[Any] = [{"inner": [text(1000)]}]
        cyclic.append(cyclic)
        assert 1000 < _estimate_size(cyclic) < 2000

    def test_equal_values_get_equal_estimates(self):
        records = make_records(6, 1000, number, True)
        assert _estimate_size(records) == _estimate_size([dict(r) for r in records])

    def test_params_count(self):
        cache = AspenCache()
        cache.set("read", 1, tags=[text(1000) + str(n) for n in range(100)])
        assert cache.get_stats()["bytes"] > 100_000
