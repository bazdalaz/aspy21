"""Tests for tag names whose case differs between the request and the response.

IP.21 tag names are case-insensitive: a query for 'ti100.pv' returns rows named 'TI100.PV'.
"""

from __future__ import annotations

import logging

import httpx
import pandas as pd

from aspy21 import AspenClient, IncludeFields, OutputFormat, ReaderType
from aspy21.readers.response_parser import (
    SqlAggregatesResponseParser,
    SqlHistoryResponseParser,
    SqlSnapshotResponseParser,
)

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"


def history_record(ts: str, value: object) -> dict:
    return {"ts": ts, "name": "TI100.PV", "value": value, "name->ip_description": "Time"}


def test_history_matches_tag_case_insensitively(caplog):
    response = [
        history_record("2025-01-01T00:00:00Z", 1),
        history_record("2025-01-01T00:01:00Z", 2),
    ]

    with caplog.at_level(logging.WARNING):
        frames, descriptions = SqlHistoryResponseParser().parse(
            response, ["ti100.pv"], include_status=False, max_rows=0
        )

    assert len(frames) == 1
    # Columns and descriptions use the name as requested
    assert list(frames[0].columns) == ["ti100.pv"]
    assert frames[0]["ti100.pv"].tolist() == [1, 2]
    assert descriptions == {"ti100.pv": "Time"}
    assert "No data" not in caplog.text


def test_history_same_tag_in_two_spellings():
    response = [history_record("2025-01-01T00:00:00Z", 1)]

    frames, _ = SqlHistoryResponseParser().parse(
        response, ["ti100.pv", "TI100.PV"], include_status=False, max_rows=0
    )

    assert [list(frame.columns) for frame in frames] == [["ti100.pv"], ["TI100.PV"]]


def test_snapshot_matches_tag_case_insensitively():
    response = [
        {
            "name": "TI150.PV",
            "name->ip_input_value": 77.1,
            "name->ip_description": "Temperature",
        }
    ]

    df, descriptions = SqlSnapshotResponseParser().parse(
        response,
        ["ti150.pv"],
        include_status=False,
        snapshot_time=pd.Timestamp("2025-01-01 00:00:00"),  # type: ignore[arg-type]
    )

    assert df["ti150.pv"].tolist() == [77.1]
    assert descriptions == {"ti150.pv": "Temperature"}


def test_aggregates_match_tag_case_insensitively():
    response = [
        {"name": "TI150.PV", "ts": "2025-01-01T01:00:00Z", "avg": 77.2, "ip_description": "T"}
    ]

    frames, descriptions = SqlAggregatesResponseParser().parse(
        response, ["ti150.pv"], value_column="avg", max_rows=0
    )

    assert len(frames) == 1
    assert frames[0]["ti150.pv"].tolist() == [77.2]
    assert descriptions == {"ti150.pv": "T"}


def test_read_with_lowercase_tag(mock_api):
    """The production case: every lowercase tag was reported as having no data."""
    mock_api.post(f"{BASE_URL}/SQL").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"ts": "2025-01-01T00:00:00Z", "name": "TI100.PV", "value": 7.18},
                {"ts": "2025-01-01T00:00:00Z", "name": "TI118.PV", "value": 26.4},
            ],
        )
    )

    with AspenClient(BASE_URL, datasource="IP21") as client:
        data = client.read(
            ["ti100.pv", "ti118.pv"],
            start="2025-01-01 00:00:00",
            end="2025-01-01 01:00:00",
            read_type=ReaderType.RAW,
            include=IncludeFields.NONE,
            output=OutputFormat.JSON,
        )

    assert [(r["tag"], r["value"]) for r in data] == [("ti100.pv", 7.18), ("ti118.pv", 26.4)]
