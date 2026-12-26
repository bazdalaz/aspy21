"""
aspy21 - Modern Python client for Aspen InfoPlus.21 (IP.21).

A high-performance REST API client for accessing Aspen process data
with pandas DataFrame output. A read asks for the values of all its tags in one query.
"""

from .cache import AspenCache, CacheConfig
from .client import AspenClient, configure_logging
from .errors import AspenBrowseError, AspenError, AspenSqlError
from .models import IncludeFields, OutputFormat, ReaderType

try:
    from ._version import __version__  # type: ignore[import-not-found]
except ImportError:
    # Development mode - no version file generated yet
    __version__ = "0.0.0.dev0"

__all__ = [
    "AspenBrowseError",
    "AspenCache",
    "AspenClient",
    "AspenError",
    "AspenSqlError",
    "CacheConfig",
    "IncludeFields",
    "OutputFormat",
    "ReaderType",
    "__version__",
    "configure_logging",
]
