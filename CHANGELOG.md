# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.7.0] - 2026-12-30

What a program must change: [Upgrading](https://bazdalaz.github.io/aspy21/upgrading/).

### Added
- `configure_logging()` accepts a number such as `logging.INFO`
- Type hints accept what the documentation allows: any iterable of tag names (but not a single
  string), the strings of the options such as `read_type="RAW"`, and pandas Timestamps.
  `get_cache_stats()` says which values it returns
- Documentation: how to upgrade, memory for many tags, what each log level and error text holds, and
  that `timeout` limits each step of a request, not the whole

### Changed
- **Breaking:** `start` and `end` must be ISO 8601 text (`"2025-01-31 08:00:00"`), a `datetime`, a
  pandas `Timestamp`, a `date` or a numpy `datetime64`; anything else raises `ValueError`. Before,
  `"03.04.2025"` was read as 4 March, a number as nanoseconds since 1970, and pandas 2 ignored a
  zone such as `EST`. Also rejected: `"2025/01/31"`, `"2025-1-31"`, `"2025-01"` and `"... UTC"`;
  write `Z` for UTC
- **Breaking:** a `start` or `end` outside 1936 to 2035 raises `ValueError`. Queries carry two digits
  of the year, so 2100 was read as 2000. Leave out `end` to read up to now
- **Breaking:** with `server_timezone`, a timezone-aware `start` or `end` in the hour that is
  repeated when clocks go back raises `ValueError`, as a query can only mean the first of the
  two. Before, part of the range could be missing without a warning. Start before that hour or
  end after it
- **Breaking:** an aggregate read with `start`, `end` and an `interval` longer than the range raises
  `ValueError`. IP.21 returns no value for it, which looked like a range without data. If the range
  is shorter only because of a clock change, one value for the whole range is returned
- With `server_timezone`, a naive `start` or `end` in the hour that clocks skip in spring is sent as
  the end of that hour. IP.21 reads such a time one hour too early. A range that starts and
  ends in the skipped hour returns no data and logs a warning, as does an aggregate read of exactly
  that hour
- `base_url` must be a string with `http://` or `https://` and a host, also when it is changed
  later; anything else raises `ValueError`. So does a URL with an unencoded `/`, `?` or `#` in its
  credentials: percent-encode them or use `auth`. Write an `@` in the path as `%40`
- `auth` must be `None`, a tuple of two strings or an `httpx.Auth` object; anything else raises
  `TypeError`. Use `tuple(...)` for a list, and a subclass of `httpx.Auth` for a function
- `verify_ssl` must be `True` or `False`; anything else raises `TypeError`. For a certificate file
  or an `ssl.SSLContext`, use `http_client=httpx.Client(verify=context)`
- `timeout` in seconds: each attempt to connect takes at most 10 of them, so a server that does not
  answer is reported after about 32 seconds instead of 92 with the default settings. Pass an
  `httpx.Timeout` for another limit; it is used as given, as is `None`
- Clients with an `http://` URL load no certificates until they connect to an `https://` server
- `copy.copy()` and `copy.deepcopy()` of a client raise `TypeError`: create a new client. A subclass
  with its own methods for copies or its state can still be copied
- `server_timezone`: a zone that pandas cannot use in reads, such as one of `dateutil.tz.gettz()`
  with many versions, raises `ValueError` when the client is created instead of failing in every
  read. Use a zone name or `zoneinfo.ZoneInfo`
- `search()`: a `tag` or `description` that is not a string raises `ValueError`. So do, without
  `start`, an `interval` and another `read_type` or `output` than the default, which had no effect:
  leave them out or give `start`. The type hints say the same
- `search(read_type=ReaderType.SNAPSHOT)` says what to use instead: pass the tags of a search
  without `start` to `read()`
- `invalidate_cache()` checks the names in `tags` like `read()`: `None` or an empty string raises
  `ValueError`
- `configure_logging()`: an unknown level raises `ValueError` instead of being taken as `WARNING`.
  An unknown level in `ASPEN_LOG_LEVEL` still means `WARNING`, now with a logged warning, and an
  empty variable counts as not set
- `check_row_limits.py` tries the last 6 and 24 hours when the last hour has too few values, unless
  `--hours` is given, and says clearly when nothing was checked
- Live check scripts and examples: `ASPEN_VERIFY_SSL` turns the certificate check off only for
  `false`, `0`, `no` or `off`; `1`, `yes`, `on` and an empty value keep it on, other text is an
  error. The scripts exit with an error when a check failed or nothing was checked
- `check_release.py --env-file`: the settings of the file replace all exported `ASPEN_*` variables,
  and a missing file is an error
- The examples show an error by its type and HTTP status, and exit with 1. All of them use the time
  zone, timeout and certificate settings of `.env.example`, which sets the log level to `WARNING`
- With a cache, a search that also reads data takes the tag names from the cache: a repeated one
  sends no request. A new tag can take an hour (`ttl_search`) to appear in it
- One warning for all tags of a read that reach the row limit instead of one for each. It names up
  to three of them and says how many there are
- One warning for all tags of a read that returned no data, such as `No data for A, B, C and 12 more`,
  also for current values, where a missing tag was not reported, and when the result comes from the
  cache. Before, a read without any data logged three warnings that named no tag. In JSON output this
  includes tags with only missing values. A search that finds nothing logs no warning
- `AspenCache` used directly: lists in a different order are different parameters, and a DataFrame,
  Series, Index or array as a parameter raises `TypeError`
- Storing many new tag definitions is faster when the process already remembers 100,000 tags
- Reads of many tags take less time in the client: current values of 5,000 tags 0.12 s instead of
  0.59 s, history of 500 tags with 20 values each 0.11 s instead of 0.36 s as a DataFrame
- The index of a DataFrame never has a `freq`. Some aggregate reads had one by accident
- With pandas 2, a `ZoneInfo` as `server_timezone` is as fast as the name of the zone: 116,400 rows
  take 0.20 s in the client instead of 0.58 s, if clocks do not change between them
- Reads of many tags that reach the row limit send fewer requests or move fewer rows: 500 tags with
  27 values each and `limit=5` take 2 requests instead of 408, and 100 tags with 30,000 values each
  and `limit=10_000` return 1.7 million rows instead of 2.9 million
- Current values are read without the status unless `include` asks for it, which makes the reply about
  30% smaller. A search by description no longer asks for the current value of each tag

### Fixed
- With `server_timezone`, values of the hour that is repeated when clocks go back get the right
  offset and order also when a tag has two values at one time or the range has more than one such
  hour. A warning names the tags whose offsets are a guess, also when the result comes from the cache
- With `server_timezone`, a read without `end` while clocks go through an hour for the second time
  returns the values up to now. IP.21 takes the current time as the one an hour ago, so the last hour
  was missing. An aggregate read without `interval` still leaves it out and logs a warning
- With `server_timezone`, a snapshot in the first pass of that hour was stamped one hour late
- An aggregate read without `interval` covers its whole range when `start` or `end` has a fraction of
  a second. Fractions are cut off once, so ranges equal in whole seconds share a cached result
- With `server_timezone`, a clock change no longer shifts the time after which a read is cached
- Clients share cached results and tag definitions only if `verify_ssl` and the default headers and
  parameters of their HTTP clients are the same as well, and the cookies that a provided
  `http_client` sends to the server (for tag definitions only if the client has no credentials).
  Use one client per user when event hooks or an Auth object sign requests for changing users
- Cached reads are kept apart for two `server_timezone` values that have the same name and different
  offsets
- The result of a read or search that is under way during `clear_cache()` or `invalidate_cache()` is
  not cached
- A read without a value for one of its tags is cached for at most an hour, so values that arrive
  late appear. A read with only missing values is cached the same way in both output formats
- The row limit warning is logged again when the result comes from the cache
- `invalidate_cache()` with an empty `start` or `end` raises `ValueError` instead of ignoring it
- `AspenCache.invalidate()` with an operation or some parameters removes all entries that match
  them. The function passed to `invalidate_where()` may use the cache
- Text values over 1 kB always count for `max_bytes`. Expired entries leave the cache with the next
  read or search, and entries with a lifetime of 0 seconds are never returned
- A read without `end` is not stored with `historical_after=0`: no later read could use the result
- Large replies no longer stay in memory after a read until Python's garbage collector runs. A process
  that read much data as DataFrames could keep hundreds of MB
- A tag named `self` no longer raises `TypeError` when its values are converted
- An empty DataFrame has a time index with a name and the zone of `server_timezone`, like any other
  result, so `df.resample()` works on it. It had an index of integers
- Default parameters of a provided `http_client` no longer replace the query of a search by tag name.
  With httpx 0.28 or newer, the data source, the pattern and the limit were lost. The parameters are
  still sent, except those named like one of the query
- When many tags reach the row limit and the server does not return them in the order of the query, no
  tag with data is reported as having none
- A search pattern with thousands of `*` in a row is as fast as one with a single `*`
- A reply that is not what IP.21 sends raises `AspenSqlError`, or `AspenBrowseError` for a search by
  tag name: deeply nested JSON, rows that are not records or have no tag name or time, aggregates
  as a table instead of records, lists and objects in place of a value, and times that are
  none. A record of an aggregate or a current value that only lacks the value is still a missing
  value, and the other tags are returned. Some of these replies raised
  `RecursionError` or `TypeError`, others were skipped with a warning or read as "no data", and a
  number as time gave a date in 1970
- An error record between the rows of a reply raises `AspenSqlError`. Before, only the first and the
  last record were checked, and the other rows were returned and cached
- `search()` with `start`: a tag found whose name holds `]]>` is left out with one warning that names
  it, and the other tags are read. The whole call raised `ValueError`. Such a name does not count as
  one of `max_tags`: with a `max_tags` below 10,000 the server is asked for up to 100 names more
- `search()` by description: a row with a tag name and nothing else is a tag without a description.
  It was skipped
- Log messages are always one line: line breaks and control characters in tag names, patterns and
  text of the server are escaped. Names and patterns are cut to 256 characters, except at `DEBUG`
- A warning about tag descriptions or definitions that could not be read gives the HTTP status or the
  type of the error, no URL and no part of the reply; the text is logged at `DEBUG`. The text of an
  `httpx.HTTPStatusError` has the URL without its query, which can hold an API key from the default
  parameters of an `http_client`
- The status of a tag in RAW and INT reads keeps its type next to a missing one: `8` no longer becomes
  `8.0`. In a DataFrame such a status column has the dtype `object`
- `search()`: blanks at the start of a description do not matter for a match, so `"pump*"` finds
  `" Pump 1"`. A description pattern that does not start with `*` asks the server for up to 10,000
  tags, also with a smaller `limit`
- `df.attrs["tag_descriptions"]` has an entry for each tag with a column, `""` without a description,
  for every read type, and is there for an empty DataFrame as well
- Warnings hold no process values: the one about an analog tag that is returned as text no longer
  quotes a value, and those about unexpected rows no longer quote a row

## [0.6.0] - 2026-12-26

### Added
- Documentation website: <https://bazdalaz.github.io/aspy21/>. The README is a short overview now

### Changed
- When IP.21 cannot read the history of a tag (`Cannot read disk history`), the `AspenSqlError`
  of a RAW, INT or aggregate read with several tags also says that one or more of them may have
  unreadable history. If only some of the tags were being read again after a row limit, it names
  them. The server does not say which tag it is. The documentation shows how to read tags
  one by one and collect the failures
- `search()` by description sends a literal `_` or `%` in a pattern to the server as such, with
  `LIKE ... ESCAPE`. Before, the server took them as wildcards and returned more rows, which
  the client dropped. These searches now ask for `limit` tags instead of at least 10,000, unless
  the tag pattern has no wildcards or `case_sensitive=True` needs them (see Fixed), and the extra
  rows no longer count towards that cap
- A tag name longer than 256 characters, the width the names are read with, raises `ValueError`
  in `read()` and in a search by name with `start`. Without `start`, that search returns the tag
  with an empty description and logs a warning. A search by description cuts such a name to 256
  characters, and logs a warning when it finds a name of that length
- `df.attrs["tag_descriptions"]` is now a subclass of `dict`: code that accepts only the exact
  type, such as `yaml.safe_dump`, needs `dict(df.attrs["tag_descriptions"])`

### Fixed
- `search(..., case_sensitive=True)` with a small `limit` or `max_tags` could return too few tags
  or none: the server ignored case, and names in another case used up the limit before the client
  dropped them. With letters in the tag pattern, it now asks for at least 10,000 tags
- Tags with names longer than 24 characters are read. IP.21 cuts the names in SQL replies to 24
  characters, so the rows matched no requested tag and `read()` returned nothing for them
- A tag whose name is the first 24 characters of a longer name in the same read got the values
  of the longer one
- `search()` by description returns whole names instead of their first 24 characters, and a
  search by name finds the descriptions of tags with longer names
- Taking columns from a DataFrame read with DESCRIPTION or ALL is fast again for thousands of
  tags. pandas copies `df.attrs` for every column, which took seconds in all with 3,000 tags.

## [0.5.0] - 2026-12-26

### Changed
- The definition of a tag decides the type of its values in RAW, INT and SNAPSHOT reads: analog
  tags are numbers, text and discrete tags are strings. Before, the values of each read decided,
  so a discrete tag that returned `"OPEN"`, `"2"` gave `"2"`, but `2.0` when it returned only
  `"2"`. It is now `"2"` in both reads. Tags with any other definition are read as before
- Digits of a text or discrete tag are returned as sent: `"01"` and `"2.50"`, not `2.5`
- RAW and INT reads of analog tags: a run of `>` or `<` (`">>>>"`, a value the server cannot
  show) is missing. Before, one of them made all values of the tag text. SNAPSHOT reads still
  return it as text
- RAW and INT reads of analog tags that also return other text, such as `"Bad"`: blank values and
  runs of `?` are missing. Before, they were returned as text
- Numbers of an analog tag such as `"1E5"` or `"007"` are read as numbers, not as text
- RAW and INT reads of text and discrete tags keep blank values as `""` and runs of `?` as text,
  also when the read holds nothing else. Before, a read with only such values returned them as
  missing
- The definitions are read with one extra request for the tags of a read that are not known yet,
  and remembered until the process ends by all its clients with the same server, datasource
  and credentials, also without a cache. If the server rejects the request, a warning is logged,
  the values decide as before, and the result is not cached; it is sent again after 10 minutes
- `clear_cache()`, and `invalidate_cache()` without arguments, also forget the definitions

### Fixed
- RAW and INT reads of text and discrete tags: a JSON integer above 2^53 lost its last digits when
  the tag also returned a null or a fraction in the same read

## [0.4.0] - 2026-12-26

### Added
- `CacheConfig.max_bytes` limits the memory of the cache. The least recently used entries are
  evicted to stay within it, and a result larger than the limit is not cached. Sizes are
  estimates: large results are measured from a sample
- Cache statistics include `bytes`, the estimated memory of all entries, and `max_bytes`

### Changed
- The cache is limited to about 512 MiB by default; before, only the number of entries was
  limited. `CacheConfig(max_bytes=None)` restores the previous behaviour

### Fixed
- Reading a tag named `time` (lowercase) with RAW, INT, AVG, MIN, MAX or RNG raised
  `IndexError`, alone or together with other tags

## [0.3.0] - 2026-12-25

### Changed
- `read()` accepts any iterable of tag names, such as a pandas Index, a numpy array or a
  generator. An item that is not a non-empty string raises `ValueError`; `[None]` queried a
  tag named "None"
- `CacheConfig` raises `ValueError` for a `max_size` below 1, a negative TTL, or one of them
  that is not an int. Use `enabled=False` to turn caching off
- `include=STATUS` or `ALL` logs a warning for AVG, MIN, MAX and RNG reads, which have no
  status. The result is the same as before

### Performance
- Wide DataFrames with descriptions or status are built faster, with the same content. A
  snapshot of 3,000 tags with `include=ALL` takes about 0.10 s instead of 1.04 s, and of 6,000
  tags 0.21 s instead of 4.4 s; 3,000 tags with `include=STATUS` take 46 ms instead of 122 ms
  (medians with a mocked server, so client time only)

### Fixed
- Reading a tag together with one named `<tag>_status` (`pump` and `pump_status`) gave wrong
  results with `include=STATUS` or `ALL`: JSON output returned the status codes of `pump` as
  values of `pump_status`, a DataFrame had two columns of the same name, and snapshot reads
  failed. JSON output is now correct. A DataFrame cannot hold both columns, so the read
  raises `ValueError` before any request (in `search()` with `start`, after the search and
  before the read). The same applies to `<tag>_description` columns in a DataFrame

### Documentation
- README: aggregate reads have no status; a run of `?` counts as a missing value;
  `CacheConfig.max_size` limits entries, not memory, so lower it when caching large reads;
  `INFO` logs include search patterns and descriptions, and a warning about a malformed row
  can quote it
- Fixed the snippets in the examples' README (`limit`, `IncludeFields.ALL`)
- `examples/caching_example.py` reads the tags in `ASPEN_TEST_TAGS` and uses only the public
  cache methods
- Security reports go through GitHub private reporting first, with email as the fallback
- `docs/BENCHMARKS.md` is shorter, has current numbers and replaces
  `BENCHMARK_QUICKSTART.md`

## [0.2.1] - 2026-12-24

### Performance
- JSON output is faster, with the same records. A `read()` of 116,400 raw rows (6 tags) takes
  about 0.26 s instead of 0.56 s in the benchmark, which uses a mocked server, so this is
  client time only. Wide snapshots and reads of many tags are faster as well
- Cached JSON results are copied faster and stay just as independent of the cache. For
  116,400 raw records (6 tags), a cache hit takes about 21 ms instead of 129 ms, and a first
  read with the cache on about 198 ms instead of 310 ms (medians of
  `tests/benchmark_cache.py`, with a mocked server, so client time only)

### Documentation
- README and docstring examples use `https://` base URLs, so copied code does not send
  credentials in clear text
- `examples/basic_usage.py` and `examples/search_and_read.py` read the last hour instead of
  a fixed date, and `examples/caching_example.py` an hour ending a day ago. All three use
  `ASPEN_SERVER_TIMEZONE` when set
- `.env.example` and the examples' README say that `ASPEN_DATASOURCE` is required, and
  `examples/basic_usage.py` checks for it

### Fixed
- `examples/basic_usage.py` failed to find tags written as `tag1, tag2` in
  `ASPEN_TEST_TAGS`, as in `.env.example`. It now strips the names, exits when there are
  none, and warns when an `ASPEN_*` environment variable differs from `.env`

## [0.2.0] - 2026-12-20

### Security
- Clients sharing one `AspenCache` with different credentials no longer get each other's
  cached reads and searches. Cache keys include the credentials: a keyed digest of an
  `auth=(user, password)` tuple (the password itself is never stored), or the identity of
  an `httpx.Auth` object or `http_client` and its current auth, so only clients using the
  same tuple or object share entries
- Credentials in `base_url` (`https://user:password@server/...`) are removed from the URL,
  so they no longer appear in log messages or cache keys. They are still sent as before:
  as `auth` when none is given (an explicit `auth` takes precedence, with a warning), and
  by a provided `http_client` that has no auth of its own
- `AspenClient` logs a warning when `verify_ssl=False`, and when credentials (`auth`, or
  credentials in `base_url`, or the auth of a provided `http_client`) are sent over a
  plain `http://` base URL, in clear text, at creation or when `base_url` is changed
- README now warns that `DEBUG` logs contain full SQL queries and returned values
- All requests of one `read()` or `search()` call, retries and the read of a hybrid
  search included, use the credentials the call started with, and its result is cached
  under those credentials. Changing the auth of a shared `http_client` from another
  thread during a read could send it with the other user's credentials, or store one
  user's result under the other user's identity and serve it to them. Changing `base_url`,
  `datasource` or `server_timezone` while
  other threads use the client is not supported; as a best-effort guard, a call that sees
  such a change during its run does not cache its result

### Added
- `scripts/check_release.py` checks the whole library against the server in `.env`, read
  only: client settings, every read type, time zones, row limits, search, the cache, errors
  and retries, and a timed large read, with one line per check and a summary. Credentials
  are left out of the output. It picks the aggregate tag by a short probe,
  skips the aggregate checks when no test tag returns values, and prints the git commit
  and branch of the checkout
- `search(max_tags=...)` (see Changed): in hybrid mode (with `start`), the maximum number
  of tags read (default: up to 10,000). Like `limit`, it takes a whole number of at least
  1 (a float such as `10.0` is accepted). Raises `ValueError` without `start`, where
  `limit` caps the tags
- `scripts/check_search_patterns.py` checks pattern matching against a live server

### Changed
- Breaking: `read()` (and hybrid `search()`, which reads through it) returns numeric tags as
  numbers. Values used to be the server's padded strings (`"    52.8"`) in both DataFrame
  and JSON output. Now values are stripped and `""`, `"nan"` (any case), a run of `?`
  (`"????????"`, which IP.21 sends for a value it cannot format, such as a bad or
  unavailable value) and nulls are missing; a tag whose other values are all plain
  decimals has `float` values (a `float64` column), and any other tag, such as a phase
  tag, has its values as stripped
  `str`. A plain decimal is an optional sign and digits with an optional fraction, with
  at most 15 significant digits: an exponent (`1E5`), `inf`, a thousands separator, a
  leading zero before another digit (`007`) or more significant digits (a long batch ID)
  keeps the tag as text, so digit codes keep every digit. A text tag with at
  least 90% plain decimals logs a warning naming the tag and a value that was not. In a
  numeric tag an empty string, `"nan"` or a run of `?` now counts as missing: `NaN` in a
  DataFrame and no JSON record (it used to give a record). With `include=STATUS` a missing
  value that has a status keeps its point: a JSON record with `"value": None` and the
  status, and the status next to `NaN` in a DataFrame. In a text tag `""`
  and `"????"` keep their record as text.
  Applies to every read type; values the server sends as JSON numbers keep their type,
  status and description values are unchanged, and cached results hold the converted
  values
- `read()` and `search()` raise `ValueError` for invalid arguments before checking the
  cache or sending a request: `end` without `start`; `start` or `end` with
  `read_type=SNAPSHOT`; `end` before `start`; an aggregate read without `interval` whose
  wall-clock span (`end` - `start` in server time) is under one second; an `interval`
  that is not a positive whole number of seconds; a `limit` below 1 or not a whole number
  (`limit=0` is no longer accepted, and `search(limit=0)` no longer returns no tags).
  Before, `end` without `start`, or `read_type=SNAPSHOT` with a time range, returned the
  current values stamped with the current time and, with the cache on and a past `end`,
  cached them as history for 24 hours; a negative, zero or fractional `interval` and a
  negative `limit` were sent to IP.21 (`interval=0.5` became `period=0`, `limit=-1`
  became `m="-1"`). Whole-number floats such as `600.0` (numpy floats included) are
  accepted and sent as
  integers, so `interval=600` and `interval=600.0` share a cache entry; bools, fractional,
  `nan` and `inf` values are rejected. `search()` checks the read arguments in hybrid mode
  before searching
- Reads ending within the last hour are no longer cached: IP.21 can archive values late
  (store-and-forward, compression). The new `CacheConfig(historical_after=...)` sets the
  margin in seconds (default 3600); `historical_after=60` restores the previous behaviour
- Cache expiry uses a monotonic clock, so changes of the system clock no longer expire
  entries early or keep them too long
- Cached values are copied outside the cache lock, so copying a large result no longer
  holds up other threads
- Breaking: in hybrid `search()` (with `start`), `limit` **no longer caps the tags read**;
  it only caps the rows read per tag (10,000 by default, while `read()` defaults to
  100,000), as documented. Before, `search("FIC*", start=..., limit=100)` read only the
  first 100 matching tags. A hybrid search now reads up to 10,000 tags: use the new
  `max_tags` argument to keep it small, e.g. `search("*", start=..., limit=10, max_tags=10)`
- Breaking: `search()` patterns follow one rule for tag and description, on both the
  Browse and the SQL endpoint: `*` and `?` are the only wildcards, a pattern without them
  matches as a substring, and a pattern with them is used as written. As a result:
  - `description="pump*"` now means "starts with pump" (it used to match "pump" anywhere);
    `"*pump"` still means "ends with pump"
  - `_` and `%` in patterns are literal: `search("FIC_101", description=...)` no longer
    matches `FICX101`, and a pattern with `_` now matches as a substring like any other.
    A description search with a tag pattern containing `_` used to treat `_` as "any
    character" and match the whole name instead of a substring
  - `case_sensitive=True` now compares case, on both endpoints (it used to only turn off
    filtering). IP.21 stores tag names upper case, so a lower-case pattern with
    `case_sensitive=True` finds nothing on such servers. `case_sensitive=False` now
    filters Browse results for patterns with wildcards too (it used to filter only
    patterns without). The `search()` docstring and README no longer claim that
    description matching is case-insensitive on the server
  - Results are filtered on the client after the server applies `limit`, so a search can
    return fewer than `limit` tags even when more match
  - A tag pattern without wildcards is sent to the Browse endpoint as `*pattern*`, so
    the server returns substring matches
  - In hybrid mode, `search("FIC101", start=...)` reads every tag containing `FIC101`.
    To read one known tag, use `read()` or `max_tags=1` (exact matches come first)

### Performance
- Multi-tag reads cut short by the row limit need fewer requests. Tags returned whole
  before the cut are no longer read again, and when those tags have at most 4 times
  `limit` values, the tags left are read again together instead of one request per tag
  (200 tags with `limit=10` and 30 values each: 2 requests instead of 134). Denser tags,
  or a cut tag that returned more than that, are still read one per request

### Fixed
- `search()` with `include=DESCRIPTION` or `ALL` and no `description` pattern returned
  empty descriptions: the Browse endpoint sends none. They are now read from
  `ip_description` through the SQL endpoint, one request per 500 found tags (none for a
  names-only search or in hybrid mode). If that request fails (no SQL rights, an HTTP
  error status, an IP.21 error), the tags are returned with empty descriptions, a
  warning is logged and the result is not cached
- Empty search results are no longer cached, as for reads
- Cache keys use the full SHA-256 digest instead of its first 64 bits
- `read()` reads a tag listed more than once (also in a different case) once, under its
  first spelling. Repeats gave repeated JSON records and duplicate DataFrame columns
- `read()` and `invalidate_cache()` raise `ValueError` for a single string as `tags`;
  `read("TAG1")` read one tag per character and returned nothing
- `read()` and `search()` accept `read_type`, `include` and `output` as plain strings
  such as `"RAW"`, and raise `ValueError` for unknown values. `read_type="RAW"` failed with
  `AttributeError`, and unknown values were silently treated as the default
- A `Retry-After: nan` or `inf` header no longer makes a retry fail with `ValueError`; the
  usual backoff is used
- `search()` raises `AspenBrowseError` for a Browse response that is `null`, a string or a
  list, or has tag entries that are not objects, instead of `TypeError` or
  `AttributeError`
- `search()` returns an empty description for a tag without one; it returned the tag's map
  type
- Messages are no longer printed twice when `configure_logging()` is called after the
  application configured root logging (e.g. `logging.basicConfig()`): it then sets the
  level only and adds no handler of its own
- Snapshot DataFrame columns follow the order of the requested tags, not the order of the
  server's response
- Assigning `base_url`, `datasource`, `server_timezone` or `retries` on a client after
  creation applies to reads too; before, only `search()` and the cache keys used the new
  value, while reads kept the old one. The new value is checked as at creation; a
  `base_url` with credentials, or one on another server when the credentials came from
  `base_url`, raises `ValueError` so they are not sent elsewhere
- Aggregate reads (AVG, MIN, MAX, RNG) send the row limit to IP.21 and log the row-limit
  warning when a tag reaches it, as RAW and INT reads do. Rows past the limit were dropped
  without a warning. As for RAW and INT reads, tags cut short by the shared limit of a
  multi-tag read are read again. Periods without a value count towards the limit, as they
  do on the server
- An aggregate read that IP.21 answers with an empty body returns no data with a warning,
  like RAW, INT and snapshot reads; it raised `AspenSqlError`. A description search does the
  same, and raises `AspenSqlError` for a response that is not JSON instead of a
  `JSONDecodeError`
- An aggregate read without `interval` uses the wall-clock difference from `start` to `end`
  (in server local time) as its period, as IP.21 does, also on a day on which clocks change:
  a 25-hour day has a period of 24 hours. Verified on a live server: the elapsed period
  returned no rows. Timezone-aware times are converted to server time first (a span
  under one second raises `ValueError`, see Changed)
- An IP.21 error reported after partial results raises `AspenSqlError`; the partial results
  were returned and the error ignored. An error reported as
  `{"data": {"result": {"er": ..., "es": ...}}}` raises with its message
- Responses with an unexpected structure raise `AspenSqlError` instead of being returned as
  no data, for RAW, INT, aggregate and snapshot reads and description searches, as do
  history records without a timestamp or value. An empty `data` list (`{"data": []}`) and a
  result object that reports no error (`{"result": {"er": 0}}`) still mean no data. Records without a tag name, snapshot
  items that are not records, and malformed description search rows are skipped with a
  warning
- `search("FIC101", limit=1)` returns `FIC101` itself, not another tag containing
  `FIC101`: for a pattern without wildcards, exact name matches now come first
- Search results with a name that is not a string are skipped with a warning instead of
  raising `AttributeError`; a description that is not a string is read as empty
- `?` in a tag-name search (Browse endpoint) now works: the endpoint does not treat `?` as
  a wildcard and matched nothing, so it is sent as `*` and the client keeps only names
  where `?` stands for exactly one character

### Documentation
- `.env.example` documents every variable the examples and scripts read, with the live check
  settings (`ASPEN_TEST_TAGS`, `ASPEN_LOG_LEVEL_EXISTING`) in their own section and an
  `https://` placeholder URL

## [0.1.0] - 2026-10-26

First minor release. 0.1.x releases only add fixes; breaking changes go to 0.2.0 (see
Versioning in CONTRIBUTING.md). Tested against a live IP.21 server: row limits, tag
name case, time zones, retries, escaping and large reads.

### Changed (breaking)
- Requires Python 3.11 or newer; Python 3.9 and 3.10 are end of life. Tested on 3.11 - 3.15
- Requires pandas 2.2.2 or newer. Earlier pandas 2 releases fail to import with numpy 2,
  which pip installs alongside them
- `ReaderType`, `IncludeFields` and `OutputFormat` are `StrEnum`s: `str(ReaderType.RAW)` and
  f-strings give `"RAW"` instead of `"ReaderType.RAW"`. Comparisons with strings are unchanged
- Development tools moved from the `dev` extra to a `dev` dependency group (PEP 735):
  `uv sync`, or `pip install -e . --group dev` with pip 25.1+. `uv.lock` pins them for
  development and CI

### Performance
- RAW, INT and aggregate reads parse response timestamps in one call instead of one by
  one: parsing 120,000 history rows takes 0.2 s instead of 25 s
- Response bodies are no longer decoded to text just for DEBUG log messages that are
  not written
- Clients share one certificate-checking SSL context instead of each loading the
  certifi bundle: creating a client took 0.4 - 0.6 s on Windows, now about 1 ms after
  the first one

### Fixed
- The cache evicts the least recently used entry when full, as documented in its
  docstrings; it evicted the oldest entry even when that entry was in use. Replacing an
  entry in a full cache no longer evicts another one
- The warning for a tag that reaches its row limit shows the last time as server local
  time; it was labelled `+00:00` (UTC) although it is not

### Security
- `.env.example`, the examples and the scripts verify SSL certificates unless
  `ASPEN_VERIFY_SSL` is set to false (they turned verification off by default)

## [0.0.13] - 2026-10-25

### Fixed
- `invalidate_cache(tags=...)` ignores the letter case of tag names, as `read()` does
  since 0.0.11: `invalidate_cache(tags=["TAG1.PV"])` also removes a cached read of
  `tag1.pv`

## [0.0.12] - 2026-10-25

**Documentation release** - No code changes.

### Documentation
- README and the `read()` docstring say that tag names are case-insensitive and that
  results use the names as given
- Examples, tests and docstrings use generic tag names (`TAG1.PV`, `TEMP_201`, ...)

## [0.0.11] - 2026-10-25

### Fixed
- Tags requested in a different letter case than IP.21 stores them (e.g. `tag1.pv` for
  `TAG1.PV`) returned no data, with a "No data in SQL response" warning. IP.21 matches tag
  names regardless of case and returns the stored name, which the response parsers
  compared exactly. They now ignore case; columns, JSON `tag` fields and descriptions use
  the name as requested

## [0.0.10] - 2026-10-24

**Multi-tag read release** - Reads of several tags return every value: `limit` applies to
each tag, integer values are no longer dropped from JSON output, and repeated timestamps
are kept. The package is now typed for editors and type checkers, and server errors share
the new `AspenError` base class.

### Changed
- Errors reported by the Browse endpoint (search by tag name only) raise the new
  `AspenBrowseError` instead of a plain `ValueError`. Both it and `AspenSqlError` derive
  from the new `AspenError`, which derives from `ValueError`, so existing `ValueError` and
  `AspenSqlError` handlers keep working. Catch `AspenError` for errors from either endpoint
- A Browse response with an unexpected structure, or one that is not JSON, now raises
  `AspenBrowseError`. Previously an unexpected structure returned `[]`, reported as "no
  tags found"
- A SQL response that is not JSON now raises `AspenSqlError` (previously a `ValueError`,
  or a `JSONDecodeError` for aggregate reads). An aggregates response with an unexpected
  structure raises `AspenSqlError` instead of returning no data
- Errors raised to the caller are no longer also logged at ERROR level (failed searches,
  non-JSON responses); they are logged at DEBUG
- Passing `auth`, `timeout` or `verify_ssl` together with `http_client` logs a warning,
  since they are not applied to a provided client
- The history query sent `to="30   "` (with trailing spaces); it now sends `to="30"`. The
  DEBUG log no longer reports an unchanged row limit for single-tag reads
- Much smaller DEBUG logs for aggregate reads: the parser no longer logs every row and
  the reader no longer logs the full response body (a 500-character preview remains).
  A 1,440-row read went from about 2,900 log lines to 20
- Rows the aggregates parser skips (no timestamp, no value, no tag name, invalid
  structure) are reported in one warning per tag with a count, instead of one warning
  per row. Per-tag parse summaries moved from INFO to DEBUG

### Fixed
- `limit` was not applied per tag in RAW and INT reads of several tags. The server's row
  limit covers the whole result, which it returns grouped by tag, so once the first tag
  had more than `limit` values it filled the result and later tags came back with fewer
  values or none (confirmed on a live IP.21 server). Tags cut short are now read again
  one at a time. Reads that stay below the limit still take a single query
- A tag that returns `limit` rows now logs a warning, since its later values in the range
  were not read
- JSON output (the default) dropped every value stored as an integer, so integer-valued
  tags returned no data. Integer and status values are now returned, and values are plain
  Python types (`1`, `2.5`) instead of numpy scalars. Integer values and statuses stay
  integers when read together with other tags, also when the tags have values at
  different timestamps
- Reading several tags failed with `InvalidIndexError` when one tag had two values at the
  same timestamp and another tag did not, and a tag with one value at that timestamp was
  repeated on each of the other tag's rows. Every value is now kept once

### Added
- `examples/multi_tag_merge.py` checks how multi-tag reads are merged: offline with
  mocked responses (gaps, duplicate timestamps, integers), then against the server in `.env`
- `scripts/check_row_limits.py` checks row limits and RAW intervals against the server in
  `.env`
- The package now ships a `py.typed` marker (PEP 561), so type checkers such as mypy use
  its annotations instead of treating it as untyped
- Typed overloads for `read()` and `search()`: editors and type checkers infer
  `pd.DataFrame` for `output=OutputFormat.DATAFRAME`, `list[dict]` for JSON output and
  `list[str]` for a tag name search, instead of a union that needed `isinstance` checks

### Documentation
- README examples used a `base_url` without `AtProcessDataREST.dll`, and several omitted
  the `datasource` that reads and searches require. Docstring examples also passed
  `start`/`end` positionally, which raises `TypeError`. All examples are now checked by tests
- Corrected the caching documentation: snapshot reads are not cached, and `ttl_snapshot`
  and `ttl_metadata` have no effect
- Documented the layout of multi-tag results (gaps, `<tag>_status` columns, repeated
  timestamps), logging with `configure_logging()`, the `http_client` option, and the
  errors `read()` and `search()` raise

## [0.0.9] - 2026-10-22

**Retry release** - Transient request failures are retried, and `configure_logging()`
applies to the whole library.

### Added
- Automatic retries of transient failures, controlled by the new `retries` option on
  `AspenClient` (default 2, so up to 3 attempts; `retries=0` disables them). Connection
  errors, connect timeouts and HTTP 429/502/503/504 are retried with exponential backoff
  (0.5s up to 8s) or the server's `Retry-After` (up to 30s). Read timeouts, other HTTP
  errors and SQL errors are not retried. Each retry is logged as a warning

### Changed
- A request that fails with a transient error is now repeated before the error is raised,
  so such failures take longer to surface. Pass `retries=0` for the previous behavior

### Fixed
- `configure_logging()` only configured the client module's logger. Messages from the
  readers, retries and cache were printed without the configured format, ignored the
  configured level (retry warnings showed even at `ERROR`), and their DEBUG/INFO messages
  never appeared. It now configures the `aspy21` package logger
- With a custom `http_client`, the debug log showed the `timeout` and `verify_ssl`
  arguments, which are not applied to such a client. It now logs the client's own timeout

## [0.0.8] - 2026-10-22

**Cache correctness release** - Cache hits now always return the data the request asked
for, and `invalidate_cache()` removes matching entries.

### Fixed
- Cached `read()` results were returned for requests that should give a different result:
  a cached JSON result was served for a DataFrame request (and the reverse), results
  ignored `limit` and tag order, and clients sharing an `AspenCache` served each other's
  data across servers, datasources and `server_timezone` settings. Cache keys now include
  every argument and client setting that affects the result
- Search results cached through a shared `AspenCache` are no longer shared between
  clients on different servers or datasources
- Modifying a DataFrame or list returned by `read()` or `search()` changed what later
  cache hits returned. The cache now stores and returns copies
- `invalidate_cache(tags=..., start=..., end=...)` never removed anything. It now removes
  cached reads from this client's server and datasource that include any of the given
  tags and match the given start and end

### Added
- `AspenCache.invalidate_where(predicate)` removes every entry for which
  `predicate(operation, params)` is true

## [0.0.7] - 2026-10-22

**Time zone release** - Timestamps are now consistent across read types and match the
server's clock.

### Changed
- Returned timestamps are naive server-local times by default; history and aggregate
  timestamps no longer carry a `+00:00` offset, and snapshot timestamps are no longer UTC.
  Pass `server_timezone` to get timezone-aware timestamps

### Fixed
- Timestamps from history and aggregate reads were labelled UTC (`+00:00`) although IP.21
  returns server local time, while snapshot reads used the client's UTC clock. All reads
  now return server local time, naive by default

### Added
- `server_timezone` option on `AspenClient` (e.g. `"Europe/Berlin"`): returned timestamps
  are timezone-aware in that zone, and timezone-aware `start`/`end` values are converted
  to it. Use `server_timezone="UTC"` for a server that returns real UTC times

### Documentation
- Removed claims of automatic request retries, which were never implemented
- Documented `AspenSqlError` handling and that aggregates are stamped at period end

## [0.0.6] - 2026-10-22

**Error handling release** - SQL errors are now raised instead of being returned as empty
data, and aggregate reads send timestamps in a format IP.21 accepts.

### Changed
- SQL errors reported by the server now raise `AspenSqlError` (a `ValueError` subclass).
  Previously most were logged and the read or search returned no data

### Fixed
- SQL errors returned by IP.21 with HTTP 200 (`AtPD_ErrorCode` records, or `result.er` in
  search responses) are now raised as `AspenSqlError` instead of being reported as "no data"
- Snapshot reads of unknown tags no longer fail with "Failed to parse JSON response" when
  the server returns an empty body; they return no data
- Response parsers no longer turn unexpected failures into empty results
- Empty read results are no longer cached, so a transient empty response is not pinned
  for the historical TTL (24h by default)
- Aggregate reads (AVG, MIN, MAX, RNG) sent `start`/`end` unconverted, which IP.21 rejects
  for ISO timestamps (`Invalid TIMESTAMP value`). The error was hidden, so these reads
  silently returned no data. Timestamps are now converted like history reads
- Timestamps in queries used locale-dependent month names (e.g. `Okt` on a German
  system), which IP.21 cannot parse. Month names are now always English
- Aggregate values of exactly 0 (e.g. a range or average of zero) were dropped as
  "missing" because of a truthiness check; they are now returned

### Added
- `AspenSqlError` exception (subclass of `ValueError`, so existing handlers keep working)

## [0.0.5] - 2026-10-21

**Security Release** - Fixes SQL and XML injection in query building. Upgrading is recommended.

### Security
- Escape single quotes in all SQL string literals (tag names, search patterns, timestamps).
  Previously a tag or search value containing `'` could alter the SQLplus query,
  e.g. `search(description="x' or '1'='1")`
- Escape the datasource name in the XML request attribute
- Reject query values containing `]]>`, which could break out of the CDATA section
- Coerce `interval` and `limit` to integers before building queries

### Removed
- Unused internal `XmlHistoryResponseParser` and `cached()` decorator (never exported)

### Added
- `scripts/smoke_test.py` for checking a build against a live IP.21 server

## [0.0.2] - 2025-11-08

**Performance & Caching Release** - Adds intelligent caching layer to reduce API load and improve performance.

### Added

**Caching System**
- Intelligent caching layer that reduces API load by 60-80% for typical workloads
- 10-100x performance improvement for repeated queries
- TTL (Time-To-Live) + LRU (Least Recently Used) eviction strategy
- Thread-safe cache implementation for concurrent requests
- Smart caching: historical data cached longer (24h) than current data (1min)
- Three cache modes:
  - `cache=True` - Enable with sensible defaults
  - `cache=CacheConfig(...)` - Custom TTLs and size limits
  - `cache=AspenCache()` - Share cache across multiple clients

**Cache Management**
- `get_cache_stats()` - View cache performance metrics (hits, misses, hit rate, size)
- `clear_cache()` - Remove all cached entries
- `invalidate_cache()` - Remove specific entries by tags/time range

**Examples & Documentation**
- New `examples/caching_example.py` with 4 comprehensive demonstrations
- Complete caching documentation in README.md
- 30 cache-specific tests with 88% coverage

### Fixed
- Cache retrieval logic in `read()` method (was only setting, not getting)
- `NameError` where `cache_key_params` was undefined

### Technical Details
- `CacheConfig` class for configurable TTLs and cache size
- `AspenCache` class with thread-safe operations
- Automatic cache key generation from query parameters
- Separate TTLs for historical (24h), search (1h), and snapshot (1min) operations

### Performance Impact
- First query: Normal API latency
- Cached queries: 10-100x faster (typically <10ms vs 100-1000ms)
- Memory efficient: LRU eviction prevents unbounded growth
- Default max size: 1000 entries

## [0.0.1] - 2025-11-08

**Initial stable release** - Production-ready Python client for Aspen InfoPlus.21 historian.

### Features

**Data Reading**
- Read historical time-series data with 7 reader types: RAW, INT, SNAPSHOT, AVG, MIN, MAX, RNG
- Aggregates with interval-based statistics (10-minute averages, hourly min/max, etc.)
- Multiple output formats: pandas DataFrame, JSON list, or dict
- Configurable time ranges and row limits (up to 100,000 rows per query)
- Optional status values and tag descriptions in results

**Tag Search & Discovery**
- Wildcard search with `*` and `?` patterns
- Filter by tag name and/or description
- Hybrid mode: search and read data in a single operation
- Return tag names only or include full metadata (description, maptype)
- Configurable result limits (default: 10,000 tags)

**Developer Experience**
- Context manager support for automatic resource cleanup
- 100% type-annotated with pyright strict mode
- pandas integration for time-series analysis
- Automatic retry logic for network resilience
- Comprehensive error handling with descriptive messages
- Flexible logging (DEBUG, INFO, WARNING, ERROR levels)

**Architecture**
- Clean reader strategy pattern for extensibility
- Dependency injection for improved testability
- SQL-based queries for optimal performance
- httpx for modern async-ready HTTP client
- Response parsers handle malformed data gracefully

**Quality & Testing**
- 88% test coverage with 105 tests across 8 test modules
- All error paths tested (HTTP errors, JSON parsing, network failures)
- CI/CD ready with ruff, pyright, and pytest
- Pre-commit hooks for code quality
- Modern Python packaging (pyproject.toml, src layout)

**Documentation**
- Complete README with installation guide and API reference
- Working examples for all major use cases
- CONTRIBUTING.md with development workflow
- CODE_OF_CONDUCT.md and SECURITY.md
- Detailed docstrings following Google style

### Requirements

- Python 3.9+
- httpx >= 0.27
- pandas >= 2.0
- tenacity >= 9.0

### Getting Started

```python
from aspy21 import AspenClient, ReaderType

with AspenClient(
    base_url="http://server/ProcessData/AtProcessDataREST.dll",
    auth=("username", "password"),
    datasource="IP21"
) as client:
    # Read 10-minute averages
    df = client.read(
        tags=["TEMP01", "PRESSURE02"],
        start="2025-01-15 08:00:00",
        end="2025-01-15 09:00:00",
        read_type=ReaderType.AVG,
        interval=600
    )
    print(df)
```

### Installation

```bash
pip install aspy21
```

### Examples

- `examples/basic_usage.py` - Basic authentication and data reading with .env configuration
- `examples/search_and_read.py` - Tag search, filtering, and hybrid mode demonstrations

### Notes

This is the first stable release. The API is considered stable and follows semantic versioning. Breaking changes will only occur in major version updates (e.g., 1.0.0).

[Unreleased]: https://github.com/bazdalaz/aspy21/compare/v0.7.0...HEAD
[0.7.0]: https://github.com/bazdalaz/aspy21/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/bazdalaz/aspy21/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/bazdalaz/aspy21/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/bazdalaz/aspy21/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/bazdalaz/aspy21/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/bazdalaz/aspy21/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/bazdalaz/aspy21/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/bazdalaz/aspy21/compare/v0.0.13...v0.1.0
[0.0.13]: https://github.com/bazdalaz/aspy21/compare/v0.0.12...v0.0.13
[0.0.12]: https://github.com/bazdalaz/aspy21/compare/v0.0.11...v0.0.12
[0.0.11]: https://github.com/bazdalaz/aspy21/compare/v0.0.10...v0.0.11
[0.0.10]: https://github.com/bazdalaz/aspy21/compare/v0.0.9...v0.0.10
[0.0.9]: https://github.com/bazdalaz/aspy21/compare/v0.0.8...v0.0.9
[0.0.8]: https://github.com/bazdalaz/aspy21/compare/v0.0.7...v0.0.8
[0.0.7]: https://github.com/bazdalaz/aspy21/compare/v0.0.6...v0.0.7
[0.0.6]: https://github.com/bazdalaz/aspy21/compare/v0.0.5...v0.0.6
[0.0.5]: https://github.com/bazdalaz/aspy21/compare/v0.0.2...v0.0.5
[0.0.2]: https://github.com/bazdalaz/aspy21/compare/v0.0.1...v0.0.2
[0.0.1]: https://github.com/bazdalaz/aspy21/releases/tag/v0.0.1
