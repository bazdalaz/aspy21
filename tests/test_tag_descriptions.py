"""df.attrs["tag_descriptions"]: a dict to callers that pandas can copy for every column."""

from __future__ import annotations

import copy
import json
import pickle
import pickletools
import sys
from typing import Any, cast

import pandas as pd
import pytest

from aspy21.cache import AspenCache, _estimate_size
from aspy21.readers.formatter import DataFormatter
from aspy21.tag_descriptions import TagDescriptions


def expected(count: int) -> dict[str, str]:
    return {f"T{n}": f"about T{n}" for n in range(count)}


def make_frame(count: int) -> pd.DataFrame:
    """A result with descriptions, as read() returns it."""
    descriptions = expected(count)
    index = pd.DatetimeIndex(["2025-01-01"], name="time")
    result = DataFormatter.format_output(
        frames=[pd.DataFrame(dict.fromkeys(descriptions, 1.0), index=index)],
        tags=list(descriptions),
        tag_descriptions=descriptions,
        as_df=True,
        include_status=False,
        with_description=True,
    )
    assert isinstance(result, pd.DataFrame)
    return result


def python_calls(action: Any) -> int:
    """Count the calls of Python functions during action()."""
    calls = 0

    def count(frame: Any, event: str, arg: Any) -> None:
        nonlocal calls
        calls += event == "call"

    before = sys.getprofile()
    sys.setprofile(count)
    try:
        action()
    finally:
        sys.setprofile(before)
    return calls


@pytest.mark.parametrize(
    "take",
    [
        lambda df: df["T1"],
        lambda df: df.iloc[:, 1],
        lambda df: df[["T1", "T2"]],
    ],
    ids=["column", "iloc", "columns"],
)
def test_work_does_not_grow_with_the_tags(take):
    """Counts calls, not seconds, so a slow machine cannot make it fail."""
    counts = []
    for tags in (10, 1000):
        frame = make_frame(tags)
        take(frame)  # anything done on first use only is done now
        # From a copy: pandas 2 keeps the columns it has taken from a frame
        fresh = frame.copy()
        counts.append(python_calls(lambda fresh=fresh: take(fresh)))
    assert counts[1] <= counts[0] + 20


class TestIsADict:
    def test_lookup_iteration_and_equality(self):
        found = make_frame(3).attrs["tag_descriptions"]
        assert isinstance(found, dict)
        assert found == expected(3)
        assert expected(3) == found
        assert found["T1"] == "about T1"
        assert found.get("T9", "none") == "none"
        assert list(found.items()) == list(expected(3).items())
        assert {**found} == expected(3)
        assert repr(found) == repr(expected(3))
        assert json.loads(json.dumps(found)) == expected(3)

    def test_can_be_changed(self):
        found = make_frame(2).attrs["tag_descriptions"]
        found["T1"] = "changed"
        found.update(T5="new")
        del found["T0"]
        assert found == {"T1": "changed", "T5": "new"}

    @pytest.mark.parametrize("protocol", range(pickle.HIGHEST_PROTOCOL + 1))
    def test_pickle_does_not_need_aspy21(self, protocol):
        frame = make_frame(3)
        data = pickle.dumps(frame.attrs, protocol)
        assert not any("aspy21" in str(arg) for _, arg, _ in pickletools.genops(data))
        assert pickle.loads(data) == {"tag_descriptions": expected(3)}
        loaded = pickle.loads(pickle.dumps(frame, protocol))
        pd.testing.assert_frame_equal(loaded, frame)
        assert loaded.attrs == frame.attrs

    @pytest.mark.parametrize("protocol", range(pickle.HIGHEST_PROTOCOL + 1))
    def test_pickle_of_a_dict_that_holds_itself(self, protocol):
        original: Any = TagDescriptions(expected(2))
        original["self"] = original
        loaded = pickle.loads(pickle.dumps(original, protocol))
        assert type(loaded) is dict
        assert loaded.pop("self") is loaded
        assert loaded == expected(2)

    def test_shallow_copy(self):
        original = TagDescriptions(expected(2))
        copied = copy.copy(original)
        copied["T1"] = "changed"
        assert original == expected(2)


class TestCopiesAreIndependent:
    @pytest.mark.parametrize("take", [lambda df: df["T1"], lambda df: df.copy()])
    def test_taken_from_a_frame(self, take):
        frame = make_frame(3)
        taken = take(frame)
        taken.attrs["tag_descriptions"]["T1"] = "changed"
        assert frame.attrs["tag_descriptions"] == expected(3)
        frame.attrs["tag_descriptions"]["T2"] = "changed"
        assert taken.attrs["tag_descriptions"]["T2"] == "about T2"

    def test_cached_result(self):
        cache = AspenCache()
        frame = make_frame(3)
        cache.set("read", frame, key=1)
        frame.attrs["tag_descriptions"]["T1"] = "changed"
        for _ in range(2):
            result = cache.get("read", key=1)
            assert result is not None
            assert result.attrs["tag_descriptions"] == expected(3)
            result.attrs["tag_descriptions"]["T1"] = "changed"
            result.attrs["tag_descriptions"].clear()

    def test_the_readers_dict(self):
        descriptions = expected(2)
        stored = TagDescriptions(descriptions)
        stored["T1"] = "changed"
        assert descriptions == expected(2)

    def test_stored_values_that_can_change(self):
        """A caller may store anything in the dict, as in a plain one."""
        original: Any = TagDescriptions(expected(2))
        original["notes"] = ["one"]
        original["self"] = original
        copied: Any = copy.deepcopy(original)
        assert type(copied) is TagDescriptions
        assert copied["self"] is copied
        cast(Any, copied["notes"]).append("two")
        assert original["notes"] == ["one"]


def test_the_cache_counts_the_descriptions():
    frame = make_frame(1000)
    size = _estimate_size(frame)
    descriptions = frame.attrs.pop("tag_descriptions")
    without = _estimate_size(frame)
    assert size - without == pytest.approx(_estimate_size(dict(descriptions)), rel=0.5)
    assert size - without > 50_000
