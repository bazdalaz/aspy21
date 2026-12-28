"""Text from the server and the caller in log messages."""

from __future__ import annotations

from collections.abc import Callable, Sequence

# How many tags a warning names
_NAMED_TAGS = 3


def name_some(tags: Sequence[str], detail: Callable[[str], str] | None = None) -> str:
    """Return the first tags for a warning, and how many more there are: "A, B, C and 12 more".

    Args:
        tags: Tag names
        detail: Returns what to add after a name
    """
    shown = ", ".join(tag + (detail(tag) if detail else "") for tag in tags[:_NAMED_TAGS])
    more = len(tags) - _NAMED_TAGS
    return f"{shown} and {more} more" if more > 0 else shown
