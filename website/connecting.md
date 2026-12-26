# Connecting

A client needs the address of the REST API and the name of the data source. All parameters are
in the [API reference](api.md#aspy21.AspenClient).

## HTTP Basic authentication

```python
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21"  # Required for historical reads
) as client:
    # Your code here
    pass
```

Basic authentication sends the password with every request. Over a plain `http://`
base URL it travels in clear text, and the client logs a warning (also for credentials in
`base_url` and for the auth of a provided `http_client`); use `https://` where the server
offers it. `verify_ssl=False` also logs a warning.

## No authentication

For public or internal endpoints:

```python
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    datasource="IP21"  # Required for historical reads
) as client:
    # Your code here
    pass
```

## Connection settings

```python
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    timeout=60.0,           # Request timeout (seconds)
    verify_ssl=True,        # SSL certificate verification
    datasource="IP21"       # Required for reads and searches
) as client:
    # Your code here
    pass
```

The [time zone](time-zones.md) of the server, [retries](errors.md#retries) and the
[cache](caching.md) are described on their own pages.

### Your own HTTP client

Pass an `httpx.Client` as `http_client` for settings such as a proxy or a client certificate.
`auth`, `timeout` and `verify_ssl` are not applied to it: set them on the `httpx.Client`. Closing
the `AspenClient` does not close it.

### Credentials in the URL

Credentials in `base_url` (`https://user:password@server/...`) are removed from the URL, so they
are not logged. They are used when `auth` is not given, or by an `http_client` without auth of its
own.

## Changing settings later

`base_url`, `datasource`, `server_timezone` and `retries` can be changed after creation
(`client.datasource = "IP21B"`); the new value applies to reads, searches and cache keys.
A new `base_url` must not contain credentials, and when the credentials came from
`base_url` it must stay on the same server (scheme, host and port); otherwise
`ValueError`.
`timeout`, `verify_ssl` and `auth` are applied when the HTTP client is created, so
changing them later has no effect; create a new client instead.
