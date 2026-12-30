"""Text from the server and the caller in log messages."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

# How many tags a warning names
_NAMED_TAGS = 3
# Longest text of one name, pattern or description: the longest tag name fits
_MAX_LENGTH = 256


class _OneLine(logging.Filter):
    """Escapes line breaks and other control characters, so no text can look like a log line."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if not message.isprintable():
            record.msg = "".join(
                char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
                for char in message
            )
            record.args = None
        return True


_ONE_LINE = _OneLine()


def get_logger(name: str) -> logging.Logger:
    """Return a logger of the package. Each of its messages is one line, whatever it holds."""
    logger = logging.getLogger(name)
    logger.addFilter(_ONE_LINE)  # added once, also when several modules share the logger
    return logger


def shorten(text: str, length: int = _MAX_LENGTH) -> str:
    """Return text for a message, cut to a sensible length."""
    return text if len(text) <= length else f"{text[:length]}... ({len(text)} characters)"


def name_some(tags: Sequence[str], detail: Callable[[str], str] | None = None) -> str:
    """Return the first tags for a warning, and how many more there are: "A, B, C and 12 more".

    Args:
        tags: Tag names
        detail: Returns what to add after a name
    """
    shown = ", ".join(shorten(tag) + (detail(tag) if detail else "") for tag in tags[:_NAMED_TAGS])
    more = len(tags) - _NAMED_TAGS
    return f"{shown} and {more} more" if more > 0 else shown
