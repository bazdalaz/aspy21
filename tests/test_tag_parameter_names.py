"""Tests for tags named like a parameter of a pandas method, such as self or index."""

import httpx
import pytest

from aspy21 import AspenClient, IncludeFields, OutputFormat, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"

NAMES = ["self", "index", "columns", "data", "other", "level", "axis", "name", "time", "cls"]
RANGE = {"start": "2025-01-01", "end": "2025-01-02"}
VALUES = {
    "text": "RUN",
    "padded number": "  1.5",
    # Kept with every digit until it is known that the tag is not text
    "long integer": 2**60,
}


@pytest.mark.parametrize("value", VALUES.values(), ids=VALUES)
@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.SNAPSHOT, ReaderType.AVG])
@pytest.mark.parametrize("include", IncludeFields)
def test_tag_named_like_a_parameter(value, read_type, include):
    records = [
        {
            "ts": f"2025-01-01T0{hour}:00:00Z",
            "name": tag,
            "value": None if hour == 1 else value,
            "avg": 1.5,
            "status": 0,
            "name->ip_input_value": value,
            "name->ip_input_quality": 0,
            "name->ip_description": f"about {tag}",
        }
        for tag in NAMES
        for hour in (0, 1)
    ]

    def reply(request: httpx.Request) -> httpx.Response:
        if b"aspy21_definitions" in request.content:
            return httpx.Response(200, json=[{"name": t, "DEFINITION": "Other"} for t in NAMES])
        return httpx.Response(200, json=records)

    http_client = httpx.Client(transport=httpx.MockTransport(reply))
    arguments: dict = {} if read_type is ReaderType.SNAPSHOT else RANGE
    with AspenClient(BASE_URL, datasource="IP21", http_client=http_client) as client:
        df = client.read(
            NAMES, read_type=read_type, include=include, output=OutputFormat.DATAFRAME, **arguments
        )
        records = client.read(NAMES, read_type=read_type, include=include, **arguments)

    expected = 1.5 if read_type is ReaderType.AVG or value == "  1.5" else value
    assert [df[tag].iloc[0] for tag in NAMES] == [expected] * len(NAMES)
    assert [r["value"] for r in records if r["value"] is not None][: len(NAMES)] == (
        [expected] * len(NAMES)
    )
