"""Tests that JSON output is exact for every kind of index, value and frame shape.

Generated frames are compared with a plain reference implementation; the cases that matter
most also have their expected output written out.
"""

from __future__ import annotations

import random
from decimal import Decimal

import httpx
import numpy as np
import pandas as pd
import pytest

from aspy21 import AspenClient, OutputFormat, ReaderType
from aspy21.readers import formatter
from aspy21.readers.formatter import JsonFormatter
from aspy21.readers.response_parser import StatusKey


def reference_records(
    frames: list[pd.DataFrame],
    tags: list[str],
    descriptions: dict[str, str],
    include_status: bool,
    with_description: bool,
) -> list[dict]:
    """Build the JSON records one value at a time.

    This defines the expected output of JsonFormatter.format_frames: it is simple rather than
    fast. An intended change of behaviour must be made here as well.
    """

    def is_present(value: object) -> bool:
        return pd.api.types.is_scalar(value) and not pd.isna(value)  # type: ignore[arg-type]

    def python_value(value: object) -> object:
        return value.item() if isinstance(value, np.generic) else value

    tag_position = {tag: position for position, tag in enumerate(tags)}
    keyed: list[tuple[tuple, dict]] = []
    for frame in frames:
        occurrences = frame.groupby(level=0).cumcount().tolist()
        for tag in tags:
            if tag not in frame.columns:
                continue
            has_status = include_status and StatusKey(tag) in frame.columns
            statuses = frame[StatusKey(tag)].tolist() if has_status else [None] * len(frame)
            for time, occurrence, value, status in zip(
                frame.index, occurrences, frame[tag].tolist(), statuses, strict=True
            ):
                if not is_present(value) and not is_present(status):
                    continue
                record: dict[str, object] = {
                    "timestamp": time.isoformat() if hasattr(time, "isoformat") else str(time),
                    "tag": tag,
                    "value": python_value(value) if is_present(value) else None,
                }
                if with_description:
                    record["description"] = descriptions.get(tag, "")
                if is_present(status):
                    record["status"] = python_value(status)
                keyed.append(((time, occurrence, tag_position[tag]), record))
    keyed.sort(key=lambda item: item[0])
    return [record for _, record in keyed]


def exact(records: list[dict]) -> list:
    """Records with key order and value types visible: 1 == 1.0 == True hides differences."""
    return [[(key, type(value), repr(value)) for key, value in r.items()] for r in records]


def assert_matches_reference(
    frames: list[pd.DataFrame],
    tags: list[str],
    descriptions: dict[str, str] | None = None,
    include_status: bool = False,
    with_description: bool = False,
) -> list[dict]:
    descriptions = descriptions or {}
    result = JsonFormatter(include_status, with_description).format_frames(
        frames, tags, descriptions
    )
    expected = reference_records(frames, tags, descriptions, include_status, with_description)
    assert exact(result) == exact(expected)
    return result


OBJECT_VALUES = [
    1, 0, -3, 2.5, float("inf"), float("nan"), True, False, "a", "", None, pd.NA, pd.NaT,
    np.int64(4), np.float64(1.5), np.float64("nan"), np.bool_(True), np.str_("q"),
    Decimal("1.1"), Decimal("NaN"), pd.Timestamp("2025-01-01"), [1],
]  # fmt: skip

INDEX_KINDS = ["naive", "berlin", "nanoseconds", "nat", "text", "integer", "units", "zones"]


def random_column(rng: random.Random, rows: int) -> pd.Series:
    choices, dtype = rng.choice(
        [
            (OBJECT_VALUES, object),
            ([1.0, 2.5, np.nan], "float64"),
            ([0, 1, 2], "int64"),
            ([1, 2, None], "Int64"),
            (["x", "7", None], "string"),
            ([True, False], "bool"),
        ]
    )
    return pd.Series([rng.choice(choices) for _ in range(rows)], dtype=dtype)


def random_index(rng: random.Random, rows: int, kind: str) -> pd.Index:
    """An index with duplicates, often unsorted."""
    if kind == "text":
        return pd.Index([rng.choice("abcd") for _ in range(rows)], name="time")
    if kind == "integer":
        return pd.Index([rng.randrange(5) for _ in range(rows)], name="time")

    # UTC times around both clock changes in Berlin, with and without fractional seconds
    base = pd.Timestamp(rng.choice(["2025-10-25T23:30:00", "2025-03-30T00:30:00"]))
    steps = [0, 1, 1_000, 500_000, 60_000_000, 1_800_000_000, 3_600_000_000]
    times = [base + pd.Timedelta(rng.choice(steps) * rng.randrange(3), "us") for _ in range(rows)]
    if kind == "nanoseconds":
        times = [time + pd.Timedelta(rng.randrange(3), "ns") for time in times]
    if kind == "nat":
        times = [pd.NaT if rng.random() < 0.3 else time for time in times]
    index = pd.DatetimeIndex(times, name="time")
    if rng.random() < 0.3:
        index = index.sort_values()
    if kind == "units":
        return index.as_unit(rng.choice(["us", "ns"]))
    if kind == "berlin":
        return index.tz_localize("UTC").tz_convert("Europe/Berlin")
    if kind == "zones":
        zone = rng.choice(["Europe/Berlin", "America/New_York"])
        return index.tz_localize("UTC").tz_convert(zone)
    return index


@pytest.mark.parametrize("kind", INDEX_KINDS)
@pytest.mark.parametrize("wide", [False, True], ids=["frame_per_tag", "one_frame"])
def test_generated_frames_match_reference(kind, wide):
    rng = random.Random(f"{kind}-{wide}")
    produced = 0
    for _ in range(40):
        tags = [f"T{i}" for i in range(rng.randrange(1, 5))]
        groups = [tags] if wide else [[tag] for tag in tags]
        frames = []
        for group in groups:
            rows = rng.choice([1, 1, 3, 12])
            columns = {}
            for tag in group:
                columns[tag] = random_column(rng, rows)
                if rng.random() < 0.5:
                    columns[StatusKey(tag)] = random_column(rng, rows)
            frames.append(pd.DataFrame(columns).set_axis(random_index(rng, rows, kind), axis=0))
        if kind not in ("text", "integer") and rng.random() < 0.2:
            frames.append(frames[0].iloc[:0])

        requested = [*rng.sample(tags, len(tags)), "ABSENT"]
        produced += len(
            assert_matches_reference(
                frames,
                requested,
                {tag: f"About {tag}" for tag in tags if rng.random() < 0.5},
                include_status=rng.random() < 0.6,
                with_description=rng.random() < 0.5,
            )
        )
    assert produced > 100


def one_tag(times: pd.Index | list[str], values: list, tag: str = "A") -> pd.DataFrame:
    index = times if isinstance(times, pd.Index) else pd.DatetimeIndex(times)
    return pd.DataFrame({tag: pd.Series(values, index=index)})


class TestStableOrder:
    """Records equal in time, occurrence and tag keep the order they are built in."""

    TIMES = ("2025-01-01 08:00", "2025-01-01 09:00")

    def test_same_tag_in_two_frames(self):
        frames = [one_tag(list(self.TIMES), [1, 2]), one_tag(list(self.TIMES), [3, 4])]
        assert [r["value"] for r in assert_matches_reference(frames, ["A"])] == [1, 3, 2, 4]
        assert [r["value"] for r in assert_matches_reference(frames[::-1], ["A"])] == [3, 1, 4, 2]

    def test_repeated_tag_in_request(self):
        frames = [one_tag(list(self.TIMES), [1, 2]), one_tag(list(self.TIMES), [3, 4], "B")]
        records = assert_matches_reference(frames, ["A", "B", "A"])
        # A takes its last position in the request
        assert [r["value"] for r in records] == [3, 1, 1, 4, 2, 2]

    def test_duplicates_in_two_frames_of_the_same_tag(self):
        times = ["2025-01-01 08:00"] * 2
        frames = [one_tag(times, [1, 2]), one_tag(times, [3, 4])]
        assert [r["value"] for r in assert_matches_reference(frames, ["A"])] == [1, 3, 2, 4]


class TestTimestampText:
    def stamps(self, index: pd.Index) -> list[str]:
        records = assert_matches_reference([one_tag(index, list(range(len(index))))], ["A"])
        return [record["timestamp"] for record in records]

    def test_precision_is_chosen_per_value(self):
        index = pd.to_datetime(
            ["2025-01-01T08:00:00", "2025-01-01T08:00:00.5", "2025-01-01T08:00:00.500001"],
            format="ISO8601",
        )
        assert self.stamps(index) == [
            "2025-01-01T08:00:00",
            "2025-01-01T08:00:00.500000",
            "2025-01-01T08:00:00.500001",
        ]

    def test_nanoseconds_kept(self):
        index = pd.DatetimeIndex(["2025-01-01T08:00:00", "2025-01-01T08:00:00.000000001"])
        assert self.stamps(index) == ["2025-01-01T08:00:00", "2025-01-01T08:00:00.000000001"]

    def test_repeated_hour_keeps_offset_and_order(self):
        index = pd.date_range("2025-10-25T23:30", periods=4, freq="30min", tz="UTC")
        assert self.stamps(index.tz_convert("Europe/Berlin")) == [
            "2025-10-26T01:30:00+02:00",
            "2025-10-26T02:00:00+02:00",
            "2025-10-26T02:30:00+02:00",
            "2025-10-26T02:00:00+01:00",
        ]

    def test_skipped_hour(self):
        index = pd.date_range("2025-03-30T00:30", periods=2, freq="30min", tz="UTC")
        assert self.stamps(index.tz_convert("Europe/Berlin")) == [
            "2025-03-30T01:30:00+01:00",
            "2025-03-30T03:00:00+02:00",
        ]

    def test_year_outside_the_range_of_datetime(self):
        index = pd.DatetimeIndex(np.array(["12000-01-01", "2025-01-01"], dtype="M8[s]"))
        assert self.stamps(index) == ["2025-01-01T00:00:00", "12000-01-01T00:00:00"]

    def test_index_without_isoformat(self):
        assert self.stamps(pd.Index([10, 9])) == ["9", "10"]


def test_missing_value_and_status_records():
    index = pd.DatetimeIndex(["2025-01-01"] * 4)
    data = {"A": [1, None, 3, None], StatusKey("A"): [0, 8, None, None]}
    df = pd.DataFrame(data, index=index, dtype=object)

    records = assert_matches_reference([df], ["A"], {}, include_status=True, with_description=True)

    start = [("timestamp", "2025-01-01T00:00:00"), ("tag", "A")]
    assert [list(record.items()) for record in records] == [
        [*start, ("value", 1), ("description", ""), ("status", 0)],
        [*start, ("value", None), ("description", ""), ("status", 8)],
        [*start, ("value", 3), ("description", "")],
    ]
    assert [r["value"] for r in assert_matches_reference([df], ["A"])] == [1, 3]


def test_no_records():
    assert assert_matches_reference([one_tag(["2025-01-01"], [None])], ["A"]) == []
    assert assert_matches_reference([pd.DataFrame()], ["A"]) == []


@pytest.fixture
def integer_sorts(monkeypatch) -> list[bool]:
    """For each sort of records: whether it ran on integers (fast) or on tuples (slow)."""
    used: list[bool] = []
    integer_times = formatter._integer_times

    def spy(indexes: list[pd.Index]) -> np.ndarray | None:
        times = integer_times(indexes)
        used.append(times is not None)
        return times

    monkeypatch.setattr(formatter, "_integer_times", spy)
    return used


class TestSortPath:
    """Both sorts give the same order, so only these tests notice a needlessly slow one."""

    @pytest.mark.parametrize("timezone", [None, "Europe/Berlin"])
    def test_history_read_sorts_integers(self, integer_sorts, respx_mock, timezone):
        # Fractions in one tag only, and a tag with a duplicate time
        times = {
            "A": ["2025-01-01T08:00:00Z", "2025-01-01T09:00:00Z"],
            "B": ["2025-01-01T08:00:00.123Z", "2025-01-01T08:30:00.5Z"],
            "C": ["2025-01-01T08:00:00.000Z", "2025-01-01T08:00:00.000Z"],
        }
        data = [{"ts": ts, "name": tag, "value": "   1.5"} for tag in times for ts in times[tag]]
        respx_mock.post("https://aspen.local/ProcessData/SQL").mock(
            return_value=httpx.Response(200, json=data)
        )
        with AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            server_timezone=timezone,
        ) as client:
            records = client.read(
                tags=list(times),
                start="2025-01-01 08:00:00",
                end="2025-01-01 10:00:00",
                read_type=ReaderType.RAW,
                output=OutputFormat.JSON,
            )
        assert [record["tag"] for record in records] == ["A", "C", "C", "B", "B", "A"]
        assert integer_sorts == [True]

    def test_nanoseconds_sort_integers(self, integer_sorts):
        times = pd.DatetimeIndex(["2025-01-01T08:00:00.000000002", "2025-01-01T08:00:00.000000001"])
        assert_matches_reference([one_tag(times, [1, 2])], ["A"])
        assert integer_sorts == [True]

    @pytest.mark.parametrize(
        ("first", "second"),
        [
            pytest.param(
                pd.DatetimeIndex(["2025-01-01 12:00"], tz="Europe/Berlin"),
                pd.DatetimeIndex(["2025-01-01 05:00"], tz="America/New_York"),
                id="mixed_zones",
            ),
            pytest.param(
                pd.DatetimeIndex(["2025-01-01 12:00"]).as_unit("us"),
                pd.DatetimeIndex(["2025-01-01 11:00"]).as_unit("ns"),
                id="mixed_units",
            ),
            pytest.param(pd.Index(["b"]), pd.Index(["a"]), id="text"),
        ],
    )
    def test_indexes_without_common_integers_sort_tuples(self, integer_sorts, first, second):
        records = assert_matches_reference(
            [one_tag(first, [1]), one_tag(second, [2], "B")], ["A", "B"]
        )
        assert [record["value"] for record in records] == [2, 1]  # by time, not frame order
        assert integer_sorts == [False]

    def test_nat_sorts_tuples(self, integer_sorts):
        times = pd.DatetimeIndex(["2025-01-02", None, "2025-01-01"])
        assert_matches_reference([one_tag(times, [1, 2, 3])], ["A"])
        assert integer_sorts == [False]
