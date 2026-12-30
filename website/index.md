# aspy21

**aspy21** is a Python client for Aspen InfoPlus.21 (IP.21), built on the AspenOne ProcessData REST
API. It reads process history and current values into pandas DataFrames or plain Python records,
searches for tags, and can cache results. A read asks for the values of all its tags in one query,
and asks for tags again only when the shared row limit cut them short.

!!! note

    This is an independent, unofficial client library. Not affiliated with AspenTech. See the
    [disclaimer](#disclaimer).

## Installation

```bash
pip install aspy21
```

Requirements:

- Python 3.11+
- httpx >= 0.27, the HTTP client
- pandas >= 2.2.2, for DataFrame output and date parsing
- tenacity >= 9.0, for retries

## Quick start

```python
from aspy21 import AspenClient, OutputFormat, ReaderType

# Initialize client using context manager (recommended)
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21",  # Required for reads and searches
) as client:
    # Read historical data
    df = client.read(
        ["TEMP_201", "PRESS_201.PV"],
        start="2025-06-20 08:00:00",
        end="2025-06-20 09:00:00",
        read_type=ReaderType.RAW,
        output=OutputFormat.DATAFRAME,
    )

    print(df)
    # Connection automatically closed
```

`base_url` is the address of the ProcessData REST API, including `AtProcessDataREST.dll`:
`https://<server>/ProcessData/AtProcessDataREST.dll`. `datasource` is the IP.21 data
source name; reads and searches raise `ValueError` without it.

The shorter examples on the other pages use a `client` like this one. They belong inside the `with`
block: at its end the client is closed.

## What it does

- [Reads](reading.md) raw, interpolated and current values, and averages, minimums, maximums and
  ranges over any period, for analog, discrete and text tags, with optional status and description
  fields
- [Searches for tags](searching.md) by name and description with wildcards, and reads the data of
  the tags it finds in the same call
- [Caches](caching.md) reads of past data and searches in memory, if you turn it on
- [Repeats requests](errors.md#retries) after transient failures (connection errors, HTTP
  429/502/503/504)
- [Connects](connecting.md) with HTTP Basic authentication, on any platform
- Is fully type-annotated: editors and type checkers know whether a call returns a DataFrame, a
  list of records or a list of tag names

It is used for data analysis and reporting, data pipelines, process monitoring and dashboards.

## Which version this describes

This site is built from the `main` branch, so it can be ahead of the release that `pip` installs.
Changes that are not released yet are listed at the top of the [changelog](changelog.md), under
*Unreleased*. What a program must change for a newer version is in [Upgrading](upgrading.md). To see
the version you have:

```python
import aspy21

print(aspy21.__version__)
```

The README on [PyPI](https://pypi.org/project/aspy21/) belongs to the latest release. The
documentation of an older one is in the files of its
[tag](https://github.com/bazdalaz/aspy21/tags) on GitHub: `README.md` up to 0.5.0, the `website`
folder after that.

## Support

For issues, questions, or feature requests, please open an issue on
[GitHub](https://github.com/bazdalaz/aspy21/issues).

## Disclaimer

This project is an independent open-source client library and is not affiliated with, endorsed by, or sponsored by AspenTech. "Aspen InfoPlus.21", "IP.21", and "AspenTech" are trademarks or registered trademarks of Aspen Technology, Inc.

This software interacts with Aspen InfoPlus.21 systems through their documented REST API endpoints. Users must have appropriate licenses and authorization to access AspenTech systems.

Users are responsible for compliance with their AspenTech license agreements and applicable terms of service. This library merely provides a technical interface and does not grant any rights to AspenTech software or services.
