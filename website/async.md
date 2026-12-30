# Async programs

aspy21 is synchronous. In asyncio code, run a call in a worker thread, so the event loop
is not blocked while IP.21 answers:

```python
import asyncio

from aspy21 import AspenClient, OutputFormat


async def main():
    with AspenClient(
        base_url="https://aspen.example.com/ProcessData/AtProcessDataREST.dll",
        auth=("user", "password"),
        datasource="IP21",
    ) as client:
        df = await asyncio.to_thread(
            client.read,
            ["TEMP_201"],
            start="2025-06-20 08:00:00",
            end="2025-06-20 09:00:00",
            output=OutputFormat.DATAFRAME,
        )
    print(df)


asyncio.run(main())
```

One client can serve several threads, so calls like this can run at the same time (for
example with `asyncio.gather`); do not change `base_url`, `datasource` or
`server_timezone` while they do. Equal calls that run at the same time are each sent to the
server, also with a cache. Cancelling the await, for example by a timeout, does not
stop the call: it runs on in its thread, and leaving the `with` block closes the client
under it. The client's [`timeout`](connecting.md#connection-settings) ends a call to a server that
stops answering, but it does not limit the time of the whole call.
