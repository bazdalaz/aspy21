# Connecting

A client needs the address of the REST API and the name of the data source. All parameters are
in the [API reference](api.md#aspy21.AspenClient).

`base_url` must start with `http://` or `https://` and a host; anything else raises `ValueError`.

## HTTP Basic authentication

```python
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    datasource="IP21"  # Required for reads and searches
) as client:
    # Your code here
    pass
```

Basic authentication sends the password with every request. Over a plain `http://`
base URL it travels in clear text, and the client logs a warning (also for credentials in
`base_url` and for the auth of a provided `http_client`); use `https://` where the server
offers it. `verify_ssl=False` also logs a warning.

The warning is logged when the client is created and when `base_url` is changed. It does not cover
a login in the headers or cookies of an `http_client`, or an `http_client.auth` that is set later.

`auth` is a tuple of two strings, which may be empty, or an `httpx.Auth` object; anything else
raises `TypeError`.

## No authentication

For public or internal endpoints:

```python
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    datasource="IP21"  # Required for reads and searches
) as client:
    # Your code here
    pass
```

## Connection settings

```python
with AspenClient(
    base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
    auth=("user", "password"),
    timeout=60.0,           # Longest wait for each step of a request (seconds)
    verify_ssl=True,        # SSL certificate verification
    datasource="IP21"       # Required for reads and searches
) as client:
    # Your code here
    pass
```

The `timeout` applies to each step of a request: connecting, sending, and each wait for the next
part of the reply. It does not limit the time of the whole request: a large reply that keeps
arriving can take longer. The size of a reply is not limited either; ask for less with a shorter
time range, fewer tags or a `limit`.

Each attempt to connect takes at most 10 seconds of the `timeout`, so a server that cannot be
reached is noticed early, also with a long timeout for slow queries. For other limits pass an
`httpx.Timeout`, such as `httpx.Timeout(300.0, connect=30.0)`; it is used as given.

`verify_ssl` must be `True` or `False`; anything else raises `TypeError`. For a server with a
company certificate, see the next section.

The [time zone](time-zones.md) of the server, [retries](errors.md#retries) and the
[cache](caching.md) are described on their own pages.

### Your own HTTP client

Pass an `httpx.Client` as `http_client` for settings such as a proxy or a client certificate.
`auth`, `timeout` and `verify_ssl` are not applied to it: set them on the `httpx.Client`. Closing
the `AspenClient` does not close it. With a cache, see also what
[clients share](caching.md#share-a-cache-across-clients).

For example, to trust the certificate file of a company:

```python
import ssl

context = ssl.create_default_context(cafile="company-ca.pem")
with (
    httpx.Client(verify=context, auth=("user", "password"), timeout=60.0) as http,
    AspenClient(
        base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
        datasource="IP21",
        http_client=http,
    ) as client,
):
    # Your code here
    pass
```

### A token in a header

Remove the line break at the end of a token that is read from a file. httpx refuses a header with
one, and the text of its error, `Illegal header value`, shows the token:

```python
token = Path("token.txt").read_text().strip()
http = httpx.Client(headers={"Authorization": f"Bearer {token}"})
```

### Credentials in the URL

Credentials in `base_url` (`https://user:password@server/...`) are removed from the URL, so they
are not logged. They are used when `auth` is not given, or by an `http_client` without auth of its
own.

Special characters in them must be percent-encoded, for example with
`urllib.parse.quote(password, safe="")`: a URL with an unencoded `/`, `?` or `#` in the password
raises `ValueError`. Passing them as `auth` needs no encoding. If the path of the URL contains
an `@`, write it as `%40`.

## Changing settings later

`base_url`, `datasource`, `server_timezone` and `retries` can be changed after creation
(`client.datasource = "IP21B"`); the new value applies to reads, searches and cache keys.
A new `base_url` must not contain credentials, and when the credentials came from
`base_url` it must stay on the same server (scheme, host and port); otherwise
`ValueError`.
`timeout`, `verify_ssl` and `auth` are applied when the HTTP client is created, so
changing them later has no effect; create a new client instead. A client cannot be copied with
`copy.copy()` or `copy.deepcopy()`: they raise `TypeError`.
