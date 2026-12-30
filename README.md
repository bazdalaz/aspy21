
# Aspy21

**Python Client for Aspen InfoPlus.21 (IP.21)**

[![PyPI version](https://img.shields.io/pypi/v/aspy21.svg)](https://pypi.org/project/aspy21/)
[![Python versions](https://img.shields.io/pypi/pyversions/aspy21.svg)](https://pypi.org/project/aspy21/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/bazdalaz/aspy21/blob/main/LICENSE)
[![Tests](https://github.com/bazdalaz/aspy21/actions/workflows/tests.yml/badge.svg)](https://github.com/bazdalaz/aspy21/actions/workflows/tests.yml)
[![codecov](https://codecov.io/gh/bazdalaz/aspy21/branch/main/graph/badge.svg)](https://codecov.io/gh/bazdalaz/aspy21)

> **Note**: This is an independent, unofficial client library. Not affiliated with AspenTech.

**Documentation: [bazdalaz.github.io/aspy21](https://bazdalaz.github.io/aspy21/)**

**aspy21** is a Python client for Aspen InfoPlus.21 (IP.21), built on the AspenOne ProcessData REST
API:

- Reads raw, interpolated and current values, and averages, minimums, maximums and ranges over any
  period, for analog, discrete and text tags
- Reads many tags in one query, into a pandas DataFrame or a list of records, with optional status
  and descriptions
- Searches for tags by name and description, and reads the data of the tags it finds in one call
- Optional in-memory cache, automatic retries of transient failures, and time zone support
- Fully type-annotated

## Installation

```bash
pip install aspy21
```

Requires Python 3.11 or newer, httpx, pandas 2.2.2 or newer, and tenacity.

## Quick start

```python
from aspy21 import AspenClient, OutputFormat, ReaderType

with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21",  # Required for reads and searches
) as client:
    df = client.read(
        ["TEMP_201", "PRESS_201.PV"],
        start="2025-06-20 08:00:00",
        end="2025-06-20 09:00:00",
        read_type=ReaderType.RAW,
        output=OutputFormat.DATAFRAME,
    )
    print(df)
```

`base_url` is the address of the ProcessData REST API, including `AtProcessDataREST.dll`, and
`datasource` is the IP.21 data source name. Times are in the server's local time, see
[Time zones](https://bazdalaz.github.io/aspy21/time-zones/). The short examples below belong inside
the `with` block: at its end the client is closed.

## Read

Hourly averages of a day, as a list of records:

```python
data = client.read(
    ["TEMP_201"],
    start="2025-01-15 00:00:00",
    end="2025-01-16 00:00:00",
    interval=3600,  # seconds
    read_type=ReaderType.AVG,
)
# [{"timestamp": "...", "tag": "TEMP_201", "value": 285.4}, ...]
```

Without `start` and `end`, `read()` returns the current values. More in
[Reading data](https://bazdalaz.github.io/aspy21/reading/).

## Search

```python
names = client.search("TEMP*")
# ["TEMP_101", "TEMP_102", ...]

# With start, the data of the tags is read as well
df = client.search(
    "TEMP*",
    description="reactor",
    start="2025-01-15 08:00:00",
    end="2025-01-15 09:00:00",
    output=OutputFormat.DATAFRAME,
)
```

More in [Searching for tags](https://bazdalaz.github.io/aspy21/searching/).

## Cache

With `cache=True`, a repeated read of past data is answered from memory, without a request. Each
client has a cache of its own:

```python
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21",
    cache=True,
) as client:
    for _ in range(2):  # the second read comes from the cache
        data = client.read(["TEMP_201"], start="2025-01-15 08:00:00", end="2025-01-15 09:00:00")
```

What is cached, for how long, and how to remove entries: [Caching](https://bazdalaz.github.io/aspy21/caching/).

## Documentation

- [Start](https://bazdalaz.github.io/aspy21/): installation, quick start, and which version the site describes
- [Connecting](https://bazdalaz.github.io/aspy21/connecting/): authentication and connection settings
- [Reading data](https://bazdalaz.github.io/aspy21/reading/): types of read, aggregates, several tags, value types, row limits
- [Searching for tags](https://bazdalaz.github.io/aspy21/searching/): patterns, limits, search and read in one call
- [Caching](https://bazdalaz.github.io/aspy21/caching/): what is cached, configuration, invalidation
- [Time zones](https://bazdalaz.github.io/aspy21/time-zones/)
- [Errors, retries and logging](https://bazdalaz.github.io/aspy21/errors/)
- [Async programs](https://bazdalaz.github.io/aspy21/async/): asyncio and threads
- [API reference](https://bazdalaz.github.io/aspy21/api/)
- [Changelog](https://bazdalaz.github.io/aspy21/changelog/)

Example scripts are in
[examples](https://github.com/bazdalaz/aspy21/tree/main/examples).

## Development

```bash
uv sync --all-extras  # or with pip 25.1+: pip install -e ".[examples]" --group dev
pytest
ruff check . && ruff format --check . && pyright
```

Contributions are welcome: see
[CONTRIBUTING.md](https://github.com/bazdalaz/aspy21/blob/main/CONTRIBUTING.md). For issues,
questions, or feature requests, please open an issue on
[GitHub](https://github.com/bazdalaz/aspy21/issues).

## License

This project is licensed under the MIT License. See the
[LICENSE](https://github.com/bazdalaz/aspy21/blob/main/LICENSE) file for details.

## Disclaimer

This project is an independent open-source client library and is not affiliated with, endorsed by, or sponsored by AspenTech. "Aspen InfoPlus.21", "IP.21", and "AspenTech" are trademarks or registered trademarks of Aspen Technology, Inc.

This software interacts with Aspen InfoPlus.21 systems through their documented REST API endpoints. Users must have appropriate licenses and authorization to access AspenTech systems.

Users are responsible for compliance with their AspenTech license agreements and applicable terms of service. This library merely provides a technical interface and does not grant any rights to AspenTech software or services.
