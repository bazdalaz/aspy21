"""The descriptions of tags as stored in the attrs of a DataFrame."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from typing import Any

_TEXT = frozenset({str})


class TagDescriptions(dict[str, str]):
    """A dict of descriptions by tag name that is cheap to deep-copy.

    pandas deep-copies the attrs of a DataFrame for each column taken from it. For a plain
    dict that is a Python call per tag and column, which takes seconds with thousands of tags.
    """

    __slots__ = ()

    def __deepcopy__(self, memo: dict[int, Any]) -> TagDescriptions:
        # Text cannot change, so copies may share it. Types are compared exactly: an instance
        # of a subclass can hold attributes that change
        if _TEXT.issuperset(map(type, self.values())):
            return TagDescriptions(self)
        # The caller has stored something else
        copied = TagDescriptions()
        memo[id(self)] = copied  # before the values, which can refer to this dict
        for tag, value in self.items():
            copied[tag] = copy.deepcopy(value, memo)
        return copied

    def __reduce__(self) -> tuple[type[dict], tuple[()], None, None, Iterator[tuple[str, str]]]:
        # Pickled as a plain dict, so a saved DataFrame can be loaded without aspy21. The items
        # come last, to be added to the new dict: a value can refer to this dict
        return dict, (), None, None, iter(self.items())
