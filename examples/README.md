# Examples

This directory contains example scripts demonstrating how to use aspy21.

## Setup

1. Copy `.env.example` from the project root to `.env` in the project root:
   ```bash
   cp ../.env.example ../.env
   ```

2. Edit `.env` with your actual Aspen server details:
   ```env
   ASPEN_BASE_URL=https://YOUR_SERVER/ProcessData/AtProcessDataREST.dll
   ASPEN_USERNAME=yourusername
   ASPEN_PASSWORD=yourpassword
   ASPEN_DATASOURCE=datasource_name
   ASPEN_LOG_LEVEL=WARNING
   ```

3. Install the package with examples dependencies (from project root):
   ```bash
   pip install -e ".[examples]"
   ```

   Or if you already have python-dotenv installed:
   ```bash
   pip install -e .
   ```

## Examples

### basic_usage.py

Basic example demonstrating core functionality:
- Load configuration from `.env` file using python-dotenv
- Configure logging from environment variable
- Connect to Aspen IP.21 with Basic Authentication
- Read historical data for tags over a time range
- Error handling and connection management

**Run:**
```bash
python examples/basic_usage.py
```

**What it does:**
- Loads environment variables from `.env` file
- Configures logging level based on `ASPEN_LOG_LEVEL`
- Creates an AspenClient with context manager (auto-cleanup)
- Reads test tags specified in `ASPEN_TEST_TAGS` environment variable
- Retrieves data for the last hour and prints the time range
- Says so when the server returned no values
- Warns when an `ASPEN_*` environment variable differs from `.env` (the environment wins)
- Outputs results as a pandas DataFrame
- Prints the kind of an error and exits with status 1

**Environment variables used:**
- `ASPEN_BASE_URL` - Server endpoint URL
- `ASPEN_USERNAME` - Username for authentication
- `ASPEN_PASSWORD` - Password for authentication
- `ASPEN_DATASOURCE` - Datasource name (required for reads and searches)
- `ASPEN_TIMEOUT` - Longest wait for each step of a request in seconds (default: 60.0)
- `ASPEN_VERIFY_SSL` - SSL certificate verification (default: True; `false`, `0`, `no` or `off` turn it off)
- `ASPEN_LOG_LEVEL` - Logging level (INFO, DEBUG, etc.)
- `ASPEN_TEST_TAGS` - Comma-separated list of tag names to read (required)
- `ASPEN_SERVER_TIMEZONE` - IANA time zone of the server (unset: this machine's zone, which
  must then match the server's)

### caching_example.py

Demonstrates caching functionality to reduce API load and improve performance:
- Enable caching with default configuration
- Custom cache configuration with TTLs
- Cache management (stats, clear)
- What is cached (past data and searches, not current values)

**Run:**
```bash
python examples/caching_example.py
```

**What it does:**

It reads the first tags of `ASPEN_TEST_TAGS` (required). All reads cover the same hour, ending a
day ago. Reads ending within the last hour are not cached. The settings are those of
`basic_usage.py`, and each hit or miss of the cache is logged.

- **Example 1**: Basic caching with defaults
  - Times a cache miss (first call) and a cache hit (second call)
  - Displays cache statistics (hits, misses, hit rate)

- **Example 2**: Custom cache configuration with `CacheConfig`
  - Sets custom TTLs and a maximum of 500 entries
  - Caches a tag search

- **Example 3**: Cache management
  - Get cache statistics
  - Clear the whole cache

- **Example 4**: Cached and fresh results compared
  - The cached result is equal to the first one, but a separate copy

- **Example 5**: Different TTLs
  - Historical reads are kept for 24 hours, search results for 1 hour
  - Snapshot reads (current values) are never cached

**Key concepts demonstrated:**
- `cache=True` - Enable with default settings
- `cache=CacheConfig(...)` - Custom configuration
- `get_cache_stats()` - View cache statistics
- `clear_cache()` - Remove all cached entries

To remove only some entries, see `invalidate_cache()` in the
[caching documentation](https://bazdalaz.github.io/aspy21/caching/#invalidate-specific-entries).

### search_and_read.py

Comprehensive example demonstrating tag search and hybrid mode:
- Search-only mode: find tags then read separately
- Hybrid mode: search and read in a single operation
- Multiple search patterns and filters
- Different reader types and intervals

**Run:**
```bash
python examples/search_and_read.py
```

**What it does:**

All reads cover the last hour. The settings are those of `basic_usage.py`, without
`ASPEN_TEST_TAGS`. An error ends the script with status 1.

- **Example 1**: Search for tags matching pattern, get tag names, then read data separately
  - Uses `include=IncludeFields.NONE` to return `list[str]` of tag names
  - Reads 1 hour of interpolated data (the default read type) for found tags

- **Example 2**: Hybrid mode with tag pattern search
  - Uses tag pattern `FIC*` to search for tags
  - Reads interpolated data with 10-minute intervals in single operation
  - Demonstrates `read_type=ReaderType.INT` with `interval=600`

- **Example 3**: Hybrid mode with description filter
  - Searches by description keyword `Reactor`
  - Reads interpolated data with 1-hour intervals
  - Shows how to combine search filters with data reading

- **Example 4**: Search broadly, filter results, then read
  - Searches with broad pattern and description filter
  - Uses `include=IncludeFields.DESCRIPTION` to get tag metadata
  - Filters results programmatically (selects TI/PI tags only)
  - Reads raw data for filtered tag subset

**Key concepts demonstrated:**
- `IncludeFields.NONE` - Returns `list[str]` of tag names only
- `IncludeFields.DESCRIPTION` - Returns `list[dict[str, str]]` with name + description
- Hybrid mode - Combines search and read in one call (when `start`/`end` provided)
- Different reader types: `RAW`, `INT` (interpolated)
- Interval-based reads for aggregated/interpolated data

### multi_tag_merge.py

Checks how a read of several tags is merged into one result, and exits with status 1 if
a check fails.

**Run:**
```bash
python examples/multi_tag_merge.py            # live read of the last hour
python examples/multi_tag_merge.py --hours 24 # longer live read
```

**What it does:**
- **Offline** (needs `respx`): mocked responses with tags at different timestamps (gaps),
  two values of one tag at the same timestamp, and integer values. Checks that values line
  up on the time index, gaps are NaN, every value is kept once, and JSON values are plain
  Python types
- **Live** (needs `ASPEN_BASE_URL`, `ASPEN_DATASOURCE` and `ASPEN_TEST_TAGS`): reads raw data
  for the test tags as a DataFrame and as JSON, reports values, gaps and duplicate timestamps per tag, and
  checks that both outputs hold the same values

## Creating Your Own Scripts

```python
from aspy21 import AspenClient, ReaderType, configure_logging

# Optional: configure logging
configure_logging("INFO")

# Connect to Aspen using context manager (recommended)
with AspenClient(
    base_url="https://your-server/ProcessData/AtProcessDataREST.dll",
    auth=("your-username", "your-password"),
    datasource="IP21",  # Required for reads and searches
) as client:
    # Read data (JSON: a list of records; use output=OutputFormat.DATAFRAME for a DataFrame)
    data = client.read(
        tags=["TAG1", "TAG2"],
        start="2025-01-01 00:00:00",
        end="2025-01-01 01:00:00",
        read_type=ReaderType.RAW,
        limit=100000,  # Optional, rows per tag (default: 100000)
    )

    print(data)
    # Connection automatically closed at end of 'with' block
```

## Reader Types

- `ReaderType.RAW` - Raw data as stored
- `ReaderType.INT` - Interpolated data
- `ReaderType.SNAPSHOT` - Current snapshot
- `ReaderType.AVG`, `MIN`, `MAX`, `RNG` - Aggregates: one value per `interval`, or one for the
  whole range without it

## Aggregated Data Example

```python
# Get 10-minute averages
data = client.read(
    tags=["TAG1"],
    start="2025-01-01 00:00:00",
    end="2025-01-02 00:00:00",
    read_type=ReaderType.AVG,
    interval=600,  # 10 minutes in seconds
)
```

## Searching for Tags

**Note**: `search()` requires `datasource` to be configured in AspenClient

```python
from aspy21 import IncludeFields

# Search by tag name pattern (wildcards: * and ?)
# Default: returns list[str] of tag names only
tags = client.search(tag="TEMP*")  # All tags starting with TEMP
# Returns: ['TEMP01', 'TEMP02', 'TEMP_REACTOR', ...]

# Search with descriptions - returns list of dicts
tags = client.search(tag="TEMP*", include=IncludeFields.DESCRIPTION)
# Returns: [{'name': 'TEMP01', 'description': 'Temperature sensor 1'}, ...]

# Search all tags by description keyword
tags = client.search(description="pressure", include=IncludeFields.DESCRIPTION)

# Combine tag pattern and description filters
tags = client.search(tag="AI_1*", description="reactor", include=IncludeFields.DESCRIPTION)

# Process results with descriptions
for tag in tags:
    print(f"{tag['name']}: {tag['description']}")

# In a search without start, ALL returns the same as DESCRIPTION: name and description
tags = client.search(tag="*", limit=10, include=IncludeFields.ALL)
```
