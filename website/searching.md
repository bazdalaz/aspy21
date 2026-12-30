# Searching for tags

`search()` finds tags by name pattern, by description, or by both. With `start` it also reads the
data of the tags it finds. Its parameters, return value and exceptions are in the
[API reference](api.md#aspy21.AspenClient.search). The client needs a `datasource`.

```python
# Search-only: Get tag names (default)
tag_names = client.search("TEMP*")
# Returns: ["TEMP_101", "TEMP_102", ...]

# Search-only: Get tags with descriptions
tags = client.search("TEMP*", include=IncludeFields.DESCRIPTION)
# Returns: [{"name": "TEMP_101", "description": "Reactor temp"}, ...]

# Hybrid mode: Search and read data in one call
df = client.search(
    "TEMP*",
    start="2025-01-01 00:00:00",
    end="2025-01-01 01:00:00",
    output=OutputFormat.DATAFRAME
)
# Returns: DataFrame with data for all TEMP* tags

# Search by description (SQL endpoint)
tags = client.search(description="reactor", include=IncludeFields.DESCRIPTION)

# Combine pattern and description
tags = client.search("AI_1*", description="pressure", include=IncludeFields.DESCRIPTION)
```

## Two modes

**Search only** (no `start`) finds the tags that match and returns:

- A list of tag names (`list[str]`) with `include=IncludeFields.NONE` (the default) or `STATUS`
- A list of dictionaries with `name` and `description` with `IncludeFields.DESCRIPTION` or `ALL`

**Hybrid mode** (with `start`) finds the tags and reads their data in one call. It returns what
[`read()`](reading.md#output-formats) returns: a list of dictionaries with `timestamp`, `tag`,
`value` and optional fields, or a pandas DataFrame with `output=OutputFormat.DATAFRAME`.

Type checkers and editors infer the exact type from `start`, `include` and `output`.

## Search and read in one call

```python
# Search for tags and read their data in one call
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21"
) as client:
    # Find all reactor temperature tags and get hourly averages
    df = client.search(
        tag="REACTOR_*_TEMP",
        start="2025-01-15 00:00:00",
        end="2025-01-16 00:00:00",
        interval=3600,
        read_type=ReaderType.AVG,
        output=OutputFormat.DATAFRAME
    )
    print(f"Found and read data for {len(df.columns)} tags")
    print(df)
```

`end` defaults to the current time. `interval`, `read_type`, `include` and `output` work as in
[`read()`](reading.md), except that `read_type=ReaderType.SNAPSHOT` raises `ValueError`: for
current values, pass the tags of a search without `start` to `read()`. With a
[cache](caching.md#what-is-cached), the tags found are remembered for an hour, so a new tag can
appear later. Without `start`, giving
`end`, `max_tags`, `interval`, or another `read_type` or `output` than the default raises
`ValueError`.

## Patterns

These rules hold for `tag` and `description`:

- `*` - Matches any number of characters
- `?` - Matches exactly one character
- Every other character is literal, including `%` and `_`
- A pattern without `*` or `?` matches as a substring: `"FIC_101"` finds `XFIC_101.PV`.
  A pattern with wildcards is used as written: `"pump*"` means starts with `pump`
- Blanks at the start of a description do not matter: `"pump*"` finds `" Pump 1"`. The result has
  the description as the server sent it
- Descriptions are compared case-insensitively by the client (whether the server's SQL
  `LIKE` ignores case depends on the server). Tag names are compared case-insensitively
  unless `case_sensitive=True`; IP.21 stores tag names upper case, so a lower-case pattern
  with `case_sensitive=True` finds nothing there

## Exact matches

- For a pattern without wildcards, tags whose name equals the pattern come first, so
  `search("FIC101", limit=1)` returns `FIC101` when it exists. Such a search asks the
  server for at least 10,000 tags even when `limit` is small, and the server cuts its
  answer at the larger of 10,000 and `limit` (or `max_tags`) before the exact match is
  moved first: with more matches than that, the exact tag can be missing. It stays a single
  request, but the server prepares up to 10,000 names for it. With many tags, a pattern with
  a wildcard, such as `"FIC101*"`, and a small `limit` is cheaper
- The substring rule holds in hybrid mode too: `search("FIC101", start=...)` reads every
  tag containing `FIC101`. To read one known tag, use `read()`, or pass `max_tags=1` (the
  exact match comes first)

## Limits

- Results are filtered on the client after the server applies `limit`, so a search can
  return fewer than `limit` tags even when more match
- On description searches the server's SQL `LIKE` filters first: if the server compares
  case, a pattern in another case than the stored text finds nothing
- In hybrid mode `limit` is the number of rows read per tag (default 10,000, while `read()`
  defaults to 100,000) and no longer caps the tags read: pass `max_tags` for that (default:
  up to 10,000 tags). A tag whose name holds `]]>` cannot be read: it is left out with a warning
  and does not count as one of them
- The limit of 10,000 tags under [Exact matches](#exact-matches) also applies when the server
  matches more than the pattern and the client filters: a tag-name pattern with `?` (the Browse
  endpoint only knows `*`, so `?` is sent as `*`), a description pattern that does not start with
  `*` (it can also match after blanks), and a tag pattern with letters and
  `case_sensitive=True` (the server may ignore case). The client keeps the right names, but only
  among the first 10,000 (or `limit`, if larger) the server returned
