# Upgrading

## From 0.6 to 0.7

Most programs need no change. This page lists calls that worked in 0.6 and need another form in 0.7,
and results that look different. The full list is in the [changelog](changelog.md).

### Dates

`start` and `end` are ISO 8601 text, a `datetime`, a pandas `Timestamp`, a `date` or a numpy
`datetime64`. Anything else raises `ValueError`, as a date such as `"03.04.2025"` could be read with
day and month swapped.

| Before | Now |
|--------|-----|
| `start="31.01.2025 08:00"`, `start="2025/01/31"` | `start="2025-01-31 08:00:00"` |
| `start="2025-01-31 08:00 UTC"` | `start="2025-01-31T08:00:00Z"` |
| A number, which was read as nanoseconds since 1970 | For seconds, `start=pd.Timestamp(1738310400, unit="s", tz="UTC")` |
| `end="2100-01-01"` | Leave out `end` to read up to now |

- Years outside 1936 to 2035 raise `ValueError`
- With `server_timezone`, a `start` or `end` with a zone raises `ValueError` in the hour that is
  repeated when clocks go back. Start before that hour, or end after it. See
  [Time zones](time-zones.md)
- An aggregate read with an `interval` longer than its range raises `ValueError`. Leave out
  `interval` to get one value for the range

### Creating a client

- `verify_ssl` is `True` or `False`; anything else raises `TypeError`. For a certificate file, create
  the [HTTP client yourself](connecting.md#your-own-http-client)
- `auth` is a tuple of two strings or an `httpx.Auth` object. A list raises `TypeError`: use
  `tuple(...)`
- `base_url` starts with `http://` or `https://`. In a password in the URL, `/`, `?` and `#` must be
  percent-encoded; `auth` needs no encoding
- A client cannot be copied with `copy.copy()` or `copy.deepcopy()`. Create a new one
- Connecting takes at most 10 seconds of the `timeout`. Pass an `httpx.Timeout` for another limit

### Searches

Without `start`, `search()` reads no data. `interval`, and any other `read_type` or `output` than the
default, had no effect there and now raise `ValueError`: leave them out, or give `start` to read the
data as well.

### Replies and errors

- A reply that is not what IP.21 sends raises `AspenSqlError` or `AspenBrowseError`. Some of them were
  read as "no data", so a program that treats an empty result as normal can now get an error. Both
  are subclasses of `AspenError`, see [Errors](errors.md#errors)
- `configure_logging()` raises `ValueError` for an unknown level

### Log messages

The texts of some warnings changed, so check filters that look for them:

- Tags without data and tags that reach the row limit are named in one warning for each read, not in
  one for each tag
- Warnings hold no process values, no text of the server and no URL. The details are logged at
  `DEBUG`
