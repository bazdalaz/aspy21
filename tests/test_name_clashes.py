"""Tests for tags named like another tag's status or description column (pump, pump_status)."""

from __future__ import annotations

import httpx
import pytest
import respx

from aspy21 import AspenClient, IncludeFields, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SQL_URL = f"{BASE_URL}/SQL"
BROWSE_URL = f"{BASE_URL}/Browse"
START, END = "2025-01-01 00:00:00", "2025-01-01 01:00:00"

HISTORY = [ReaderType.RAW, ReaderType.INT]
AGGREGATES = [ReaderType.AVG, ReaderType.MIN, ReaderType.MAX, ReaderType.RNG]
WITH_STATUS = [IncludeFields.STATUS, IncludeFields.ALL]
WITH_DESCRIPTION = [IncludeFields.DESCRIPTION, IncludeFields.ALL]

VALUES = {"pump": 1.5, "pump_status": 20.5, "pump_description": 30.5}
STATUSES = {"pump": 0, "pump_status": 8, "pump_description": 192}

both_orders = pytest.mark.parametrize("reverse", [False, True], ids=["tag_first", "tag_last"])


@pytest.fixture
def client():
    with AspenClient(BASE_URL, datasource="IP21") as aspen:
        yield aspen


def read_args(read_type: ReaderType) -> dict:
    if read_type is ReaderType.SNAPSHOT:
        return {"read_type": read_type}
    return {"start": START, "end": END, "read_type": read_type}


def rows(tags: list[str], read_type: ReaderType) -> list[dict]:
    """The server's records for tags, always with every field."""
    if read_type is ReaderType.SNAPSHOT:
        return [
            {
                "name": tag,
                "name->ip_input_value": VALUES[tag],
                "name->ip_input_quality": STATUSES[tag],
                "name->ip_description": f"about {tag}",
            }
            for tag in tags
        ]
    column = read_type.value.lower() if read_type in AGGREGATES else "value"
    return [
        {
            "ts": "2025-01-01T00:00:00Z",
            "name": tag,
            column: VALUES[tag],
            "status": STATUSES[tag],
            "name->ip_description": f"about {tag}",
        }
        for tag in tags
    ]


def mock_sql(tags: list[str], read_type: ReaderType) -> respx.Route:
    return respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=rows(tags, read_type)))


def ordered(tags: list[str], reverse: bool) -> list[str]:
    return tags[::-1] if reverse else tags


class TestJson:
    @respx.mock
    @both_orders
    @pytest.mark.parametrize("include", list(IncludeFields))
    @pytest.mark.parametrize("read_type", [*HISTORY, ReaderType.SNAPSHOT, *AGGREGATES])
    def test_each_tag_keeps_its_own_fields(self, client, read_type, include, reverse):
        tags = ordered(["pump", "pump_status", "pump_description"], reverse)
        mock_sql(tags, read_type)

        data = client.read(tags, include=include, **read_args(read_type))

        assert [record["tag"] for record in data] == tags
        for record in data:
            tag = record["tag"]
            assert record["value"] == VALUES[tag]
            if include in WITH_STATUS and read_type not in AGGREGATES:
                assert record["status"] == STATUSES[tag]
            else:
                assert "status" not in record
            if include in WITH_DESCRIPTION:
                assert record["description"] == f"about {tag}"
            else:
                assert "description" not in record

    @respx.mock
    @both_orders
    def test_status_of_text_and_number_tags(self, client, reverse):
        """The values of <tag>_status are parsed as values, the status codes are not."""
        tags = ordered(["pump", "pump_status"], reverse)
        records = [
            {"ts": "2025-01-01T00:00:00Z", "name": "pump", "value": " RUN ", "status": " 0 "},
            {"ts": "2025-01-01T00:00:00Z", "name": "pump_status", "value": " 7 ", "status": "x "},
        ]
        respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=records))

        data = client.read(tags, include="STATUS", **read_args(ReaderType.RAW))

        found = {record["tag"]: (record["value"], record["status"]) for record in data}
        assert found == {"pump": ("RUN", " 0 "), "pump_status": (7.0, "x ")}

    @respx.mock
    @pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.SNAPSHOT])
    def test_tag_without_a_status_does_not_take_the_other_tags_value(self, client, read_type):
        records = rows(["pump", "pump_status"], read_type)
        for record in records:
            record.pop("status", None)
            record.pop("name->ip_input_quality", None)
        respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=records))

        data = client.read(["pump", "pump_status"], include="STATUS", **read_args(read_type))

        assert [record["value"] for record in data] == [1.5, 20.5]
        assert not any("status" in record for record in data)
