# Errors, retries and logging

## Errors

IP.21 reports most errors with HTTP 200 and the error in the response body. These are
raised as `AspenError`:

- `AspenSqlError` - the SQL endpoint rejected a query (reads, search by description) or
  returned a response that could not be read
- `AspenBrowseError` - the Browse endpoint (search by tag name) reported an error or
  returned a response that could not be read

`AspenError` is a subclass of `ValueError`. Invalid arguments, such as an empty tag list
or a client without `datasource`, raise a plain `ValueError`. An `auth`, `verify_ssl` or `cache`
of the wrong type raises `TypeError` when the client is created.

```python
from aspy21 import AspenClient, AspenError, OutputFormat
import httpx

try:
    with AspenClient(
        base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
        auth=("user", "password"),
        datasource="IP21"
    ) as client:
        df = client.read(
            ["TEMP_201"],
            start="2025-06-20 08:00:00",
            end="2025-06-20 09:00:00",
            output=OutputFormat.DATAFRAME,
        )
except AspenError as e:
    print(f"IP.21 reported an error: {e}")  # Returned by the server with HTTP 200
except ValueError as e:
    print(f"Invalid request: {e}")  # e.g. no datasource
except httpx.HTTPStatusError as e:
    print(f"HTTP error: {e.response.status_code}")
except httpx.RequestError as e:
    print(f"Connection error: {e}")
```

## Unreadable history

When IP.21 cannot read the history of one tag, it rejects the whole RAW, INT or aggregate read
with `Cannot read disk history` and does not say which tag it is. `read()` raises
`AspenSqlError` and returns no data for the other tags either. To get the tags that work, read
them one by one and collect the failures:

```python
from aspy21 import AspenClient, AspenSqlError

data = {}
failed = {}
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21"
) as client:
    for tag in ["TEMP_201", "PRESS_201.PV", "FLOW_201"]:
        try:
            data[tag] = client.read(
                [tag],
                start="2025-06-20 08:00:00",
                end="2025-06-20 09:00:00",
            )
        except AspenSqlError as e:
            failed[tag] = str(e)

for tag, error in failed.items():
    print(f"{tag}: {error}")
```

This sends at least one request per tag, and one more for the
[definition](reading.md#value-types) of a tag that is not known yet, so use it to find the tags that fail, then read the
others together.

## Retries

Requests that fail for a reason likely to pass are repeated, up to `retries` times
(default: 2, so at most 3 attempts):

- **Retried**: connection errors (refused, reset, dropped), connect timeouts, and HTTP 429,
  502, 503 and 504
- **Not retried**: read timeouts (a query slow enough to time out usually times out again,
  and repeating it adds load on the historian), other HTTP errors such as 401 or 500, and
  SQL errors (`AspenSqlError`)

Between attempts the client waits 0.5s, then 1s, 2s and so on up to 8s. If the server sends
a `Retry-After` header (in seconds), that wait is used instead, up to 30s. Each retry is
logged as a warning. When all attempts fail, the error from the last one is raised.
A server that does not answer at all is reported after about 32 seconds with the default
settings: three attempts to connect of at most 10 seconds each, and the waits between them.

```python
# More attempts for an unreliable network. A server that does not answer at all is then
# reported after about 75 seconds
client = AspenClient(base_url=..., datasource="IP21", retries=5)

# Fail fast, no retries
client = AspenClient(base_url=..., datasource="IP21", retries=0)
```

Retries apply to every request, including those sent through a custom `http_client`.

## Logging

aspy21 logs through the standard `logging` module under the `aspy21` logger. To print its
messages with a timestamped format:

```python
from aspy21 import configure_logging

configure_logging("INFO")  # DEBUG, INFO, WARNING (default), ERROR or CRITICAL
configure_logging()        # level from the ASPEN_LOG_LEVEL environment variable
```

The level can also be a number such as `logging.INFO`. An unknown level raises `ValueError`; in
`ASPEN_LOG_LEVEL`, it is replaced by `WARNING` and a warning is logged. An empty variable counts
as not set.

What the messages hold:

| Level | Content |
|-------|---------|
| `DEBUG` | Every request with its full SQL query, the tag names and the start of each response, including returned values |
| `INFO` | The server's URL, search patterns and numbers of results |
| `WARNING` | Names of tags |

Don't leave `DEBUG` on where logs are shared or kept for long. Warnings name tags, but hold no values, no text of
the server and no URL: a warning about a failed request gives the HTTP status or the type of the
error, and its text is logged at `DEBUG`. Each message is one line: line breaks and other control
characters in a tag name or pattern are escaped, and long ones are cut, except at `DEBUG`.

httpx logs the full URL of every request at `INFO` under its own `httpx` logger, with the search
pattern and the default parameters of an `http_client`, such as an API key. This happens when the
application sets the root logger to `INFO`, for example with `logging.basicConfig()`. To turn it off:

```python
import logging

logging.getLogger("httpx").setLevel(logging.WARNING)
```

The texts of errors can hold more than the warnings, so look at them before you share them:

- `AspenError`: text of the server, such as its error message or the start of its reply
- `httpx.HTTPStatusError`: the URL without its query. The full URL is in `e.request.url`
- `ValueError` for an argument: the value that was given

`configure_logging()` adds a handler for the `aspy21` logger, unless that logger already
has one or the root logger has one (the application has configured logging, for example
with `logging.basicConfig()`): then messages go to the root handlers and only the level is
set. Messages always reach the root logger, so log files and error trackers keep receiving
them. If the application configures root logging after calling `configure_logging()`,
messages are printed twice; applications that configure logging themselves can set the
level of the `aspy21` logger instead:

```python
import logging

logging.getLogger("aspy21").setLevel(logging.INFO)
```
