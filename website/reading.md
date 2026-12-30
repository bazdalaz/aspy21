# Reading data

`read()` returns historical or current values of one or more tags. Its parameters, return value and
exceptions are in the [API reference](api.md#aspy21.AspenClient.read).

```python
# JSON output (default)
data = client.read(
    ["TEMP_201"],
    start="2025-01-01 00:00:00",
    end="2025-01-01 01:00:00"
)

# DataFrame output with status and descriptions
df = client.read(
    ["TEMP_201", "PRESS_201.PV"],
    start="2025-01-01 00:00:00",
    end="2025-01-01 01:00:00",
    output=OutputFormat.DATAFRAME,
    include=IncludeFields.ALL
)
```

- `start` and `end` are ISO 8601 text or `datetime` objects; other formats raise `ValueError`, see
  [Which times are accepted](time-zones.md#which-times-are-accepted). With only `start`, the read
  ends at the current time. With neither, it returns the [current values](#current-values-snapshot).
  See [Time zones](time-zones.md) for the zone they are in
- Case does not matter in tag names (`tag1.pv` reads `TAG1.PV`); results use the names as given. A
  tag listed twice (in any case) is read once, under its first spelling. Names can have up to 256
  characters
- `tags` is a list or any other iterable of names, such as a pandas Index. A single string is
  rejected
- `read_type`, `include` and `output` also accept the enum values as plain strings, such as
  `"RAW"`; other values raise `ValueError`

## Types of read

`read_type` selects how the values are read:

- `ReaderType.RAW` - Raw data points as stored in historian
- `ReaderType.INT` - Interpolated values, `interval` seconds apart (default)
- `ReaderType.SNAPSHOT` - Current snapshot of tag values
- `ReaderType.AVG` - Average values from aggregates table (with or without interval)
- `ReaderType.MIN` - Minimum value over the period (from aggregates table)
- `ReaderType.MAX` - Maximum value over the period (from aggregates table)
- `ReaderType.RNG` - Range (max-min) over the period (from aggregates table)

## Raw and interpolated data

```python
# Raw historical data (as stored in historian)
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21"
) as client:
    raw_df = client.read(
        ["FLOW_101", "LEVEL_205"],
        start="2025-01-15 08:00:00",
        end="2025-01-15 09:00:00",
        read_type=ReaderType.RAW,
        output=OutputFormat.DATAFRAME
    )
    print(f"Raw data points: {len(raw_df)}")

    # Interpolated data at regular intervals
    int_df = client.read(
        ["FLOW_101", "LEVEL_205"],
        start="2025-01-15 08:00:00",
        end="2025-01-15 09:00:00",
        interval=60,  # 1-minute intervals
        read_type=ReaderType.INT,
        output=OutputFormat.DATAFRAME
    )
    print(f"Interpolated data points: {len(int_df)}")
```

An INT read without `interval` returns one value per minute, also over long ranges: a day has 1,440
values per tag. Give `interval` for another spacing.

## Current values (snapshot)

```python
# Get current values for multiple tags
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21"
) as client:
    # Method 1: Explicit SNAPSHOT read type
    df = client.read(
        ["TEMP_101", "PRESSURE_102", "FLOW_103"],
        read_type=ReaderType.SNAPSHOT,
        output=OutputFormat.DATAFRAME
    )

    # Method 2: Omit start/end (defaults to SNAPSHOT)
    df = client.read(
        ["TEMP_101", "PRESSURE_102", "FLOW_103"],
        output=OutputFormat.DATAFRAME
    )

    print(df)
```

With `include=IncludeFields.STATUS` or `IncludeFields.ALL`, the values come with their status codes.

## Aggregates

The aggregates reader types (AVG, MIN, MAX, RNG) query the IP.21 aggregates table for period-based statistics. Each
value is stamped at the end of its period.

### Average values over time intervals

```python
from aspy21 import AspenClient, ReaderType, OutputFormat

with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21"
) as client:
    # Get 10-minute averages for a 1-hour period
    df = client.read(
        ["REACTOR_TEMP", "REACTOR_PRESSURE"],
        start="2025-01-15 08:00:00",
        end="2025-01-15 09:00:00",
        interval=600,  # 10 minutes (600 seconds)
        read_type=ReaderType.AVG,
        output=OutputFormat.DATAFRAME
    )
    # Returns 6 rows (one average per 10-minute interval)
    print(df)
```

### One value for the whole period

```python
# Get a single average value over 24 hours (no interval)
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21"
) as client:
    data = client.read(
        ["REACTOR_TEMP"],
        start="2025-01-15 00:00:00",
        end="2025-01-16 00:00:00",
        read_type=ReaderType.AVG,  # No interval specified
        output=OutputFormat.JSON
    )
    # Returns: [{"timestamp": "...", "tag": "REACTOR_TEMP", "value": 285.4}]
    print(f"24-hour average: {data[0]['value']}")
```

### Minimum and maximum values

```python
# Find daily min/max temperatures
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21"
) as client:
    # Minimum values per hour
    min_df = client.read(
        ["REACTOR_TEMP"],
        start="2025-01-15 00:00:00",
        end="2025-01-16 00:00:00",
        interval=3600,  # 1 hour
        read_type=ReaderType.MIN,
        output=OutputFormat.DATAFRAME
    )

    # Maximum values per hour
    max_df = client.read(
        ["REACTOR_TEMP"],
        start="2025-01-15 00:00:00",
        end="2025-01-16 00:00:00",
        interval=3600,
        read_type=ReaderType.MAX,
        output=OutputFormat.DATAFRAME
    )

    print(f"Hourly minimums:\n{min_df}")
    print(f"Hourly maximums:\n{max_df}")
```

### Range (max - min)

```python
# Calculate hourly temperature ranges (variability)
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21"
) as client:
    df = client.read(
        ["REACTOR_TEMP", "COLUMN_TEMP"],
        start="2025-01-15 00:00:00",
        end="2025-01-15 12:00:00",
        interval=3600,  # 1 hour
        read_type=ReaderType.RNG,  # Range = Max - Min
        output=OutputFormat.DATAFRAME
    )
    # Shows temperature variability over each hour
    print(df)
```

### Combining aggregates

```python
# Get comprehensive statistics for a process variable
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21"
) as client:
    tag = "REACTOR_TEMP"
    period_start = "2025-01-15 08:00:00"
    period_end = "2025-01-15 16:00:00"

    # Get all statistics for 1-hour intervals
    avg = client.read([tag], start=period_start, end=period_end,
                      interval=3600, read_type=ReaderType.AVG)
    min_vals = client.read([tag], start=period_start, end=period_end,
                           interval=3600, read_type=ReaderType.MIN)
    max_vals = client.read([tag], start=period_start, end=period_end,
                           interval=3600, read_type=ReaderType.MAX)
    rng = client.read([tag], start=period_start, end=period_end,
                      interval=3600, read_type=ReaderType.RNG)

    # Combine into analysis
    import pandas as pd
    stats = pd.DataFrame({
        'avg': [d['value'] for d in avg],
        'min': [d['value'] for d in min_vals],
        'max': [d['value'] for d in max_vals],
        'range': [d['value'] for d in rng],
    })
    print(stats)
```

### How the period is computed

Aggregate reads query the `aggregates` table with a period in tenths of seconds:

- **Without interval**: `period = (end - start) * 10` → returns 1 aggregate value for entire range.
  `end - start` is the wall-clock difference in server local time, as IP.21 computes
  aggregate periods, also on a day on which clocks change (a 25-hour day has a period of
  24 hours). Timezone-aware `start` and `end` are converted to server time first. A
  difference under 1 second raises `ValueError` before any request
- **With interval**: `period = interval * 10` → returns multiple values (one per interval period).
  Only whole periods count: over 08:00 to 09:00, an interval of 1500 seconds returns 2 values, for
  08:00 to 08:50, and the last 10 minutes are left out. An interval longer than the range from
  `start` to `end` raises `ValueError` before any request, as IP.21 would return no value. Without
  `end`, such a read returns no value until the first interval is over

Example: A 24-hour period becomes `864000` tenths of seconds (24 × 60 × 60 × 10), while a 10-minute interval becomes `6000` (600 × 10).

## Several tags

Values of all tags are merged on one time index, sorted by time. A tag that has no value
at a timestamp is `NaN` there in a DataFrame, and has no record in JSON output:

```python
df = client.read(
    ["FLOW_101", "LEVEL_205"],
    start="2025-01-15 08:00:00",
    end="2025-01-15 09:00:00",
    read_type=ReaderType.RAW,
    include=IncludeFields.STATUS,
    output=OutputFormat.DATAFRAME,
)
#                      FLOW_101  FLOW_101_status  LEVEL_205  LEVEL_205_status
# time
# 2025-01-15 08:00:00      12.5              0.0        NaN               NaN
# 2025-01-15 08:00:30       NaN              NaN       40.1               0.0
# 2025-01-15 08:01:00      12.7              0.0       40.3               0.0
```

- Status and description columns are named `<tag>_status` and `<tag>_description` and
  follow their tag's column. A DataFrame cannot hold both such a column and a requested tag of
  the same name (`PUMP` and `PUMP_status` with status included): the read raises `ValueError`.
  Use JSON output, or read the two tags in separate calls
- Raw history can hold several values of one tag at the same timestamp. Each is kept on
  its own row, so the index of a RAW read can contain a timestamp more than once
- Tags that returned no data have no column (DataFrame) or no records (JSON). One warning names them:
  up to three, and how many more there are. Without data for any tag, the DataFrame is empty but has a time index like any other, so `df.resample("1h")` works
- The type of the values depends on the definition of the tag, see [Value types](#value-types)
- JSON values are plain Python `int`, `float` or `str`. In a DataFrame, a tag column with
  gaps holds floats, since pandas needs a float column to hold `NaN`

### Memory for many tags

A DataFrame has a row for each time at which any of the tags has a value. INT and aggregate reads
return the same times for all tags. RAW history of many tags mostly has a different time for each
value, so the DataFrame is mostly `NaN` and grows with the number of tags times the number of
values. In a test, 1,000 values for each of 200 tags took 320 MB when all times were different, and
2 MB when the tags had the same times.

For RAW history of many tags, use JSON output, read fewer tags in one call, or read `INT` with an
`interval`.

## Status and descriptions

`include` adds optional fields to the values:

- `IncludeFields.NONE` - Include only timestamp and value (default)
- `IncludeFields.STATUS` - Include status/quality codes
- `IncludeFields.DESCRIPTION` - Include tag descriptions
- `IncludeFields.ALL` - Include both status and description

```python
from aspy21 import IncludeFields

with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21"
) as client:
    # Include quality status codes (RAW, INT and snapshot reads)
    df = client.read(
        ["REACTOR_TEMP"],
        start="2025-01-15 08:00:00",
        end="2025-01-15 09:00:00",
        read_type=ReaderType.RAW,
        include=IncludeFields.STATUS,
        output=OutputFormat.DATAFRAME
    )
    # DataFrame includes REACTOR_TEMP and REACTOR_TEMP_status columns

    # Include descriptions
    df = client.read(
        ["REACTOR_TEMP"],
        start="2025-01-15 08:00:00",
        end="2025-01-15 09:00:00",
        interval=600,
        read_type=ReaderType.AVG,
        include=IncludeFields.DESCRIPTION,
        output=OutputFormat.DATAFRAME
    )

    # Include both status and descriptions
    df = client.read(
        ["REACTOR_TEMP"],
        start="2025-01-15 08:00:00",
        end="2025-01-15 09:00:00",
        interval=600,
        read_type=ReaderType.INT,
        include=IncludeFields.ALL,
        output=OutputFormat.DATAFRAME
    )
```

Aggregate reads (AVG, MIN, MAX, RNG) have no status: with `include=IncludeFields.STATUS` or
`ALL` they log a warning and add no status column or field.

A tag without a description has `""` in JSON and `NA` in the description column of a DataFrame. A
value without a status has no `status` key in JSON and `NaN` in the status column.
`df.attrs["tag_descriptions"]` maps the name of each tag that has a column to its description, `""`
if it has none, for every read type. It is empty when no tag returned data.

pandas copies `df.attrs` to every part of the DataFrame, with the names and descriptions of all tags:

- `df[["TEMP_201"]]` still has the descriptions of the other tags, and pickle, Parquet and Feather
  files store them. Call `df.attrs.clear()` before you save or share a part
- Taking the columns one by one is slow with thousands of tags. For a single row, such as current
  values, take the row first:

```python
row = df.iloc[0]
for tag in tags:
    print(tag, row[tag])
```

## Output formats

- `OutputFormat.JSON` (default): a list of dictionaries with `timestamp`, `tag`, `value`, and
  optional `description` and `status` fields
- `OutputFormat.DATAFRAME`: a pandas DataFrame with a time index and a column for each tag. See
  [Several tags](#several-tags)

Type checkers and editors infer the exact type from `output`: `pd.DataFrame` for
`OutputFormat.DATAFRAME`, `list[dict]` for `OutputFormat.JSON`.

## Row limits

`limit` applies to each tag. All tags are read in one query; if a tag has more than
`limit` values in the range, the tags that query cut short are read again in further queries,
together where that is faster, so each tag gets up to `limit` values. Reads below the limit
take a single query.

The default is 100,000 rows per tag. When tags reach the limit, a warning names some of them and
says how many there are, since later values in the range are not read. A repeated read that comes
from the [cache](caching.md) logs it again. In a search that also reads data, the default is
[10,000](searching.md#limits).

## Value types

The definition of a tag in IP.21 decides the type of its values in RAW, INT and SNAPSHOT
reads, so it does not depend on the values a read happens to return:

| Definition | Values |
|------------|--------|
| `IP_AnalogDef` | Numbers (`float`, or `int` when the server sends a JSON integer) |
| `IP_TextDef` | `str`, also when all characters are digits: `"01"` stays `"01"` |
| `IP_DiscreteDef` | `str`, also when the server sends a number: `2` becomes `"2"` |
| Any other | Decided from the values, see below |

Values are stripped, as IP.21 pads them (`"    52.8"`). Some are missing: `None` in JSON, where
the record is left out unless `include` adds a status, and `NaN` in a DataFrame.

| Value | Analog | Text and discrete, RAW and INT | Text and discrete, SNAPSHOT |
|-------|--------|--------------------------------|-----------------------------|
| null | missing | missing | missing |
| blank, `"nan"`, a run of `?` | missing | kept as text | missing |
| a run of `>` or `<` | RAW and INT: missing; SNAPSHOT: kept as text | kept as text | kept as text |

IP.21 sends a run of `?` for a value it cannot format, such as a bad or unavailable one, and a
run of `>` or `<` for an analog value it cannot show. If an analog tag returns any other text, its
values in that read are text, also the numbers; missing values stay missing. A warning is logged
when at least 90% of the values are numbers.

- The definitions are read with one extra request for all tags of a read that are not known yet.
  They are remembered until the process ends by all its clients that use the same server,
  datasource, credentials and [settings](caching.md#share-a-cache-across-clients), also without a
  cache. `clear_cache()`, or `invalidate_cache()`
  without arguments, forgets them. Call one of them if a tag was deleted and made again with
  another definition
- If the server rejects that request, or its reply has no definition field, a warning is logged,
  the types of the unknown tags are decided from the values, and the result is not cached. The
  request is sent again after 10 minutes. Until then, one such error, also a single HTTP 500, can
  change the types for all these clients: a text tag with the value `"1"` returns `1.0`.
  `clear_cache()` makes the next read ask again. A result is also not cached when the server returns no
  definition for one of its tags.
  A connection failure, a timeout, or HTTP 429, 502, 503 or 504 after the retries raises an
  exception, as for the data
- AVG, MIN, MAX and RNG values are numbers for every tag; no definitions are read
- Status and description values are never converted. A whole-number status stays one next to a
  missing status of the same tag, in a DataFrame as well

**Any other definition.** Blank text, `"nan"` (any case), nulls and a run of `?` are missing. A tag
whose other values are all plain decimals gets `float` values. Any other tag gets its values as
stripped `str` (`""` kept); values the server sends as JSON numbers keep their type. A plain
decimal is an optional sign and digits with an optional fraction (`52.8`, `-3`, `.5`), with at
most 15 significant digits, which a float holds exactly. An exponent (`1E5`), `inf`, a thousands
separator, a leading zero before another digit (`007`) or more significant digits (a 20-digit
batch ID) keeps the tag as text. When at least 90% of a text tag's values were plain decimals, a
warning names the tag.
