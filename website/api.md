# API reference

Everything here can be imported from `aspy21`.

## Client

::: aspy21.AspenClient

## Enums

::: aspy21.ReaderType

::: aspy21.IncludeFields

::: aspy21.OutputFormat

## Cache

::: aspy21.CacheConfig

::: aspy21.AspenCache

## Errors

Invalid arguments raise a plain `ValueError`. HTTP errors and connection failures raise the
exceptions of [httpx](https://www.python-httpx.org/exceptions/). See
[Errors, retries and logging](errors.md).

::: aspy21.AspenError

::: aspy21.AspenSqlError

::: aspy21.AspenBrowseError

## Logging

::: aspy21.configure_logging
