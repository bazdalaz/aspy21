# Time zones

IP.21 interprets query timestamps in the server's local time and returns server local
times (the REST API labels them `Z`, but they are not UTC). aspy21 therefore works in
server local time:

- **Default (`server_timezone=None`)**: returned timestamps are naive server-local times.
  Naive `start`/`end` values are sent as they are; timezone-aware values are converted
  to this machine's local zone first.
- **`server_timezone="Europe/Berlin"`**: returned timestamps are timezone-aware in that
  zone, and timezone-aware `start`/`end` values are converted to it.
  A `zoneinfo.ZoneInfo` or `datetime.timezone` object works as well. A zone that pandas cannot
  use in reads, such as one of `dateutil.tz.gettz()` with many versions, raises `ValueError`
  when the client is created.
- For a server that really returns UTC, use `server_timezone="UTC"`.

Set `server_timezone` if you can, above all when this machine is in another zone than the server or
when the data includes a [clock change](#clock-changes).

```python
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21",
    server_timezone="Europe/Berlin",
) as client:
    data = client.read(["TEMP_201"], start="2025-06-20T06:00:00Z", end="2025-06-20T07:00:00Z")
    # Queries 08:00-09:00 server time; timestamps come back as "...+02:00"
```

[Aggregate values](reading.md#aggregates) are stamped at the end of their period.

## Which times are accepted

`start` and `end` of `read()`, `search()` and `invalidate_cache()` can be:

- ISO 8601 text with a whole date: `"2025-01-31"`, `"2025-01-31 08:00"`, `"2025-01-31T08:00:00"`,
  `"2025-01-31T07:00:00Z"`, `"2025-01-31T08:00:00+01:00"`
- a `datetime`, a pandas `Timestamp` or a numpy `datetime64`
- a `date`, which means its midnight

Everything else raises `ValueError` before any request: other text such as `"03.04.2025"` or
`"01/02/2025"`, which could be read day first or month first, names of zones (`"08:00 EST"`), and
numbers. Convert such values yourself:

```python
from datetime import datetime

start = datetime.strptime("03.04.2025 08:00", "%d.%m.%Y %H:%M")
```

- **Fractions of a second** are cut off, as IP.21 takes whole seconds: `08:00:00.9` is `08:00:00`
- **Years** must be 1936 to 2035 in server time. Queries carry two digits of the year, so another
  one would be read as a different century. To read up to now, leave out `end`

## The current time

A read without `end` ends now, and a snapshot is stamped with the current time. Without
`server_timezone`, "now" is the clock of this machine. If it is in another zone than the server, or
its clock is wrong, such a read misses the newest values or asks for a range in the future, and
`start` can be after "now", which raises `ValueError`. A container often runs in UTC. With
`server_timezone`, "now" is converted to the zone of the server.

## Clock changes

IP.21 works with the wall-clock time of the server, which skips an hour in spring and goes through
one twice in autumn. The examples are for `Europe/Berlin`.

### Spring: the skipped hour

On 2026-03-29, clocks go from 02:00 to 03:00. IP.21 reads a time in between one hour too early.

- With `server_timezone`, a naive `start` or `end` in the skipped hour becomes the first time after
  it: 02:30 is sent as 03:00. The end is part of a read, so a RAW or
  INT read from 02:00 to 03:00 returns a value at exactly 03:00, if there is one. A range that also
  ends before 03:00, such as 02:15 to 02:45, did not exist: the read returns no data and logs a
  warning. So does an aggregate read from 02:00 to 03:00, as there is no time to aggregate
- Without it, the time is sent as it is: a read from 01:00 to 02:00 returns nothing, and one from
  02:00 to 02:59 returns the values from 01:00 to 02:00. Use 03:00 instead

### Autumn: the repeated hour

On 2026-10-25, clocks go from 03:00 back to 02:00, so each time from 02:00 to 03:00 occurs twice.
IP.21 takes such a time in a query as the first of the two, and the times that it returns do not say
which one they are.

**Start and end**

- A naive `start` or `end` in the repeated hour means the first pass. To get both passes, let the
  range end after the hour: 02:00 to 03:00 returns both, 02:00 to 02:59:59 only the first. An hourly
  loop with ends such as 02:59:59 misses the second pass
- With `server_timezone`, a timezone-aware `start` or `end` in the repeated hour raises
  `ValueError`, as a query cannot mean the second pass. Start before the hour or end after it, and
  drop the values you do not need
- With `server_timezone`, a read without `end` during the second pass returns the values up to now.
  Only an aggregate read without `interval` leaves out the last hour, and logs a warning. Without
  `server_timezone`, the last hour is missing in every such read

**Returned times**

- With `server_timezone`, the order of the values of a tag tells the two passes apart: the second
  begins where the time steps back (02:50, 02:05), or at two equal times (02:00, 02:00 for hourly
  values). If the range ends in the first pass, all values are in it. If nothing tells, the values in
  that hour get standard time (`+01:00`)
- When that is a guess, a warning names the tags: the times in that hour may be one hour off. This
  happens when a tag has few values there, or when two equal times in a RAW read may as well be two
  values at one time
- Without `server_timezone`, nothing tells the two passes apart: the values of both are sorted into
  one hour, mixed

[Aggregates](reading.md#how-the-period-is-computed) count their periods on the wall clock.

### Loops over days or hours

A loop over naive times does not raise an error because of a clock change. Neither does one over
timezone-aware times, except for a `start` or `end` in the repeated autumn hour. If a clock change
leaves less time on the clock than the `interval` of an aggregate read, such as 23 hours for
`interval=86400`, the read returns one value for the whole range, as on any other day.
