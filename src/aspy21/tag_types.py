"""Types of tags by their definition, remembered for all clients in the process."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable
from enum import Enum

from .errors import AspenSqlError
from .utils import tag_key


class TagType(Enum):
    """What the definition of a tag says about its values."""

    ANALOG = "analog"  # numbers
    TEXT = "text"  # strings: text tags, and the labels of discrete tags
    OTHER = "other"  # any other definition: the values decide


_DEFINITIONS = {
    "IP_ANALOGDEF": TagType.ANALOG,
    "IP_TEXTDEF": TagType.TEXT,
    "IP_DISCRETEDEF": TagType.TEXT,
}

# Server, datasource and credentials, as in the cache keys of results
Identity = tuple[str | None, ...]


def parse_definitions(response: object) -> dict[str, TagType]:
    """Return the tag types in a definition response, by ``tag_key(name)``.

    Field names match in any case: IP.21 returns "name", but "DEFINITION". Rows without a
    name or a definition are left out.

    Raises:
        AspenSqlError: If the response is not a list of records, or if it has rows and none
            of them has a definition field, not even an empty one
    """
    if not isinstance(response, list):
        kind = type(response).__name__
        raise AspenSqlError(f"Unexpected definition response: expected a list, got {kind}")
    records = [
        {str(field).lower(): value for field, value in record.items()}
        for record in response
        if isinstance(record, dict)
    ]
    if response and not any("definition" in record for record in records):
        fields = sorted({str(field) for r in response if isinstance(r, dict) for field in r})
        raise AspenSqlError(
            f"Unexpected definition response: no definition field in {len(response)} row(s), "
            f"fields: {', '.join(fields[:10]) or 'none'}"
        )
    types = {}
    for record in records:
        name, definition = record.get("name"), record.get("definition")
        if not name or not isinstance(definition, str) or not definition.strip():
            continue
        types[tag_key(name)] = _DEFINITIONS.get(definition.strip().upper(), TagType.OTHER)
    return types


class TagTypeStore:
    """Thread-safe store of tag types with a time to live and a maximum size.

    Entries expire ``ttl`` seconds after they were added, whether they are used or not, so
    the order in which they were added is also the order in which they expire. When the
    store is full, the oldest entries leave first.

    A look-up that a server rejected is remembered as well, for ``rejection_ttl`` seconds,
    so that a server without the needed rights is not asked again on every read.
    """

    def __init__(self, max_size: int, ttl: float, rejection_ttl: float = 600):
        """Initialize an empty store.

        Args:
            max_size: Maximum number of tags, of all servers and users together
            ttl: Seconds a tag type is kept
            rejection_ttl: Seconds a rejected look-up is kept
        """
        self.max_size = max_size
        self.ttl = ttl
        self.rejection_ttl = rejection_ttl
        # (identity, tag key) -> (type, expiry); oldest first
        self._entries: dict[tuple[Identity, str], tuple[TagType, float]] = {}
        self._rejected: dict[Identity, float] = {}  # expiry of each rejection
        self._lock = threading.Lock()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def get(self, identity: Identity, keys: Iterable[str]) -> dict[str, TagType]:
        """Return the types of the tags that are known, by tag key."""
        now = time.monotonic()
        found = {}
        with self._lock:
            for key in keys:
                entry = self._entries.get((identity, key))
                if entry is not None and now < entry[1]:
                    found[key] = entry[0]
        return found

    def add(self, identity: Identity, types: dict[str, TagType]) -> None:
        """Remember tag types, by tag key."""
        now = time.monotonic()
        expires_at = now + self.ttl
        with self._lock:
            for key, tag_type in types.items():
                self._entries.pop((identity, key), None)  # moves a known tag to the end
                self._entries[(identity, key)] = (tag_type, expires_at)
            while self._entries:
                oldest = next(iter(self._entries))
                if len(self._entries) <= self.max_size and now < self._entries[oldest][1]:
                    break
                del self._entries[oldest]

    def reject(self, identity: Identity) -> bool:
        """Remember that a look-up was rejected; return False if that was known already."""
        now = time.monotonic()
        with self._lock:
            self._rejected = {key: end for key, end in self._rejected.items() if now < end}
            if identity in self._rejected:
                return False
            self._rejected[identity] = now + self.rejection_ttl
            return True

    def is_rejected(self, identity: Identity) -> bool:
        """Return True while a rejected look-up is remembered."""
        with self._lock:
            expires_at = self._rejected.get(identity)
        return expires_at is not None and time.monotonic() < expires_at

    def clear(self) -> None:
        """Forget every tag and every rejected look-up."""
        with self._lock:
            self._entries.clear()
            self._rejected.clear()


# One store per process: an application may create a client per call, which must not repeat
# the look-up each time. A definition hardly ever changes, so it is kept for a day
TAG_TYPES = TagTypeStore(max_size=100_000, ttl=24 * 3600)
