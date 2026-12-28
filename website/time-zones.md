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
