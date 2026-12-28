"""Tests for value types: numeric tags come back as numbers, text tags as stripped text.

IP.21 sends values as padded text, e.g. "    52.8" for a numeric tag (verified live for
RAW, INT and snapshot reads). A phase tag (IP_TEXTMAP) sends real text.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
import numpy as np
import pandas as pd
import pytest
import respx

from aspy21 import AspenClient, IncludeFields, OutputFormat, ReaderType
from aspy21.readers.formatter import numeric_tag_values
from aspy21.readers.response_parser import StatusKey

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SQL_URL = f"{BASE_URL}/SQL"
RANGE: dict[str, Any] = {"start": "2025-01-01 00:00:00", "end": "2025-01-01 01:00:00"}


def history(name: str, values: list, statuses: list | None = None) -> list[dict]:
    """History records for one tag, one minute apart."""
    records = []
    for i, value in enumerate(values):
        record = {"ts": f"2025-01-01T00:{i:02d}:00Z", "name": name, "value": value}
        if statuses is not None:
            record["status"] = statuses[i]
        records.append(record)
    return records


def read(records: object, tags: list[str], output: OutputFormat, **kwargs: Any) -> Any:
    with respx.mock:
        respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=records))
        with AspenClient(BASE_URL, datasource="IP21") as client:
            kwargs.setdefault("read_type", ReaderType.RAW)
            return client.read(tags, **RANGE, output=output, **kwargs)


def read_df(records: object, tags: list[str], **kwargs: Any) -> pd.DataFrame:
    return read(records, tags, OutputFormat.DATAFRAME, **kwargs)


def read_json(records: object, tags: list[str], **kwargs: Any) -> list[dict]:
    return read(records, tags, OutputFormat.JSON, **kwargs)


def json_values(records: list[dict], tag: str) -> list:
    return [record["value"] for record in records if record["tag"] == tag]


class TestColumnConversion:
    """numeric_tag_values() on frames, as the readers build them."""

    @staticmethod
    def frame(**columns: list) -> pd.DataFrame:
        length = len(next(iter(columns.values())))
        index = pd.date_range("2025-01-01", periods=length, freq="min", name="time")
        return pd.DataFrame(columns, index=index)

    def test_numeric_tag_becomes_float(self):
        values = ["    52.8", "  1", "-3", "+0.5", "0", "-0.25", ".5", "5.", "0.0"]
        (out,) = numeric_tag_values([self.frame(A=values)], ["A"])

        assert out["A"].dtype == np.float64
        assert out["A"].tolist() == [52.8, 1.0, -3.0, 0.5, 0.0, -0.25, 0.5, 5.0, 0.0]

    def test_text_tag_is_stripped(self):
        (out,) = numeric_tag_values([self.frame(A=["  HEATING ", "COOLING  "])], ["A"])

        assert out["A"].tolist() == ["HEATING", "COOLING"]

    def test_mixed_tag_stays_text(self):
        (out,) = numeric_tag_values([self.frame(A=["   1.5", " RUNNING ", "  2"])], ["A"])

        assert out["A"].tolist() == ["1.5", "RUNNING", "2"]

    def test_empty_and_null_values_in_numeric_tag_are_nan(self):
        (out,) = numeric_tag_values([self.frame(A=["  52.8", "", "   ", None])], ["A"])

        assert out["A"].dtype == np.float64
        assert out["A"].iloc[0] == 52.8
        assert bool(out["A"].iloc[1:].isna().all())

    @pytest.mark.parametrize(
        "other",
        ["007", "-01", "00.5", "1E5", "1e5", "inf", "-Infinity", "1,234", "1 234", "0x1A", "1_000"],
    )
    def test_not_plain_decimal_keeps_tag_text(self, other):
        """Digit codes, exponents, inf and separators keep the whole tag as text."""
        (out,) = numeric_tag_values([self.frame(A=["  12", f"  {other} "])], ["A"])

        assert out["A"].tolist() == ["12", other]

    @pytest.mark.parametrize("nan", ["nan", "NaN", "  NAN  "])
    def test_nan_text_is_missing(self, nan):
        (out,) = numeric_tag_values([self.frame(A=["  52.8", nan])], ["A"])

        assert out["A"].dtype == np.float64
        assert out["A"].iloc[0] == 52.8
        assert bool(out["A"].isna().iloc[1])

    @pytest.mark.parametrize("marker", ["????????", "  ?  ", "??"])
    def test_question_mark_run_is_missing(self, marker, caplog):
        """IP.21 sends a run of "?" for a value it cannot format (bad or unavailable)."""
        values = [f"  {i}.5" for i in range(20)] + [marker, "   1"]
        (out,) = numeric_tag_values([self.frame(A=values)], ["A"])

        assert out["A"].dtype == np.float64
        assert out["A"].isna().tolist() == [False] * 20 + [True, False]
        assert not [r for r in caplog.records if r.levelname == "WARNING"]

    @pytest.mark.parametrize("other", ["12?", "? ?", "?1", "?.?"])
    def test_question_marks_with_other_characters_keep_tag_text(self, other):
        (out,) = numeric_tag_values([self.frame(A=["  12", f"  {other} "])], ["A"])

        assert out["A"].tolist() == ["12", other]

    def test_question_mark_run_in_text_tag_stays_text(self):
        (out,) = numeric_tag_values([self.frame(A=[" HEATING ", " ???? "])], ["A"])

        assert out["A"].tolist() == ["HEATING", "????"]

    def test_mostly_numeric_text_tag_warns(self, caplog):
        values = [f"  {i}.5" for i in range(9)] + ["  BAD  "]
        (out,) = numeric_tag_values([self.frame(A=values, B=["X", "Y"] * 5)], ["A", "B"])

        assert out["A"].tolist()[-1] == "BAD"
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert warnings[0].startswith("A: ") and "9 of 10" in warnings[0]
        assert "BAD" not in warnings[0]

    def test_text_tag_below_threshold_does_not_warn(self, caplog):
        values = [f"  {i}.5" for i in range(8)] + ["  BAD  ", " OTHER "]
        numeric_tag_values([self.frame(A=values)], ["A"])

        assert not [r for r in caplog.records if r.levelname == "WARNING"]

    @staticmethod
    def best_time(work, repeat: int = 3) -> float:
        """Best of a few runs of work(), to damp noise from other processes."""
        times = []
        for _ in range(repeat):
            started = time.perf_counter()
            work()
            times.append(time.perf_counter() - started)
        return min(times)

    # Regression guards against cost that grows quadratically with the tag count: the same
    # work at 200 and at 2000 tags. Linear cost gives a ratio near 10 (about 13 measured,
    # pandas overhead), quadratic about 100; 30 leaves room for noise. A ratio, not an
    # absolute limit, so that a slow machine does not fail and a fast one does not hide a
    # regression.
    MAX_RATIO = 30

    @staticmethod
    def wide_snapshot(count: int) -> tuple[pd.DataFrame, list[str]]:
        tags = [f"TAG{i}.PV" for i in range(count)]
        texts = [f"TXT{i}" for i in range(count // 20)]
        values = {tag: [f"   {i}.5"] for i, tag in enumerate(tags)}
        values.update({text: [" RUN "] for text in texts})
        source = pd.DataFrame(values, index=pd.DatetimeIndex(["2025-01-01"], name="time"))
        return source, [*tags, *texts]

    def test_wide_snapshot_frame_scales_linearly(self):
        """Tags in one snapshot frame: columns are assigned once, not once per tag."""
        small, small_tags = self.wide_snapshot(200)
        large, large_tags = self.wide_snapshot(2000)

        (out,) = numeric_tag_values([large], large_tags)
        assert list(out.columns) == list(large.columns)
        assert out["TAG1999.PV"].tolist() == [1999.5]
        assert out["TXT0"].tolist() == ["RUN"]

        small_time = self.best_time(lambda: numeric_tag_values([small], small_tags))
        large_time = self.best_time(lambda: numeric_tag_values([large], large_tags))
        assert large_time < self.MAX_RATIO * small_time

    def one_tag_frames(self, count: int) -> tuple[list[pd.DataFrame], list[str]]:
        tags = [f"TAG{i}.PV" for i in range(count)]
        texts = [f"TXT{i}" for i in range(count // 20)]
        frames = [self.frame(**{tag: [f"  {i}.5", "  1", ""]}) for i, tag in enumerate(tags)]
        frames += [self.frame(**{text: [" RUN ", " HOLD "]}) for text in texts]
        return frames, [*tags, *texts]

    def test_many_one_tag_frames_scale_linearly(self):
        """One-tag frames (history and aggregate reads): no scan of every frame per tag."""
        small, small_tags = self.one_tag_frames(200)
        large, large_tags = self.one_tag_frames(2000)

        out = numeric_tag_values(large, large_tags)
        assert out[1999]["TAG1999.PV"].tolist()[:2] == [1999.5, 1.0]
        assert out[-1]["TXT99"].tolist() == ["RUN", "HOLD"]

        small_time = self.best_time(lambda: numeric_tag_values(small, small_tags))
        large_time = self.best_time(lambda: numeric_tag_values(large, large_tags))
        assert large_time < self.MAX_RATIO * small_time

    @pytest.mark.parametrize(
        "value",
        [
            "1234567890123456",  # 16 digits
            "12345678901234567890",  # a batch ID
            "-1234567890.123456",
            "0.0001234567890123456",
            "1000000000000000000001",
        ],
    )
    def test_more_than_15_significant_digits_keeps_tag_text(self, value):
        (out,) = numeric_tag_values([self.frame(A=["  12", f"  {value} "])], ["A"])

        assert out["A"].tolist() == ["12", value]

    @pytest.mark.parametrize(
        ("value", "number"),
        [
            ("123456789012345", 123456789012345.0),  # 15 digits
            ("-12345678.9012345", -12345678.9012345),
            ("0.000123456789012345", 0.000123456789012345),  # leading zeros don't count
            ("12.500000000000000000", 12.5),  # trailing zeros of a fraction don't count
            ("100000000000000", 1e14),
        ],
    )
    def test_up_to_15_significant_digits_converts(self, value, number):
        (out,) = numeric_tag_values([self.frame(A=["  12", f"  {value} "])], ["A"])

        assert out["A"].tolist() == [12.0, number]

    def test_long_digit_code_tag_keeps_every_digit(self, caplog):
        """Batch IDs: all values too long, so the tag is text and nothing warns."""
        ids = ["  20261220000000000123 ", "  20261220000000000124 "]
        (out,) = numeric_tag_values([self.frame(A=ids)], ["A"])

        assert out["A"].tolist() == ["20261220000000000123", "20261220000000000124"]
        assert not [r for r in caplog.records if r.levelname == "WARNING"]

    def test_only_empty_values_give_float_nan(self):
        (out,) = numeric_tag_values([self.frame(A=["", None])], ["A"])

        assert out["A"].dtype == np.float64
        assert bool(out["A"].isna().all())

    def test_empty_value_in_text_tag_stays_empty_string(self):
        (out,) = numeric_tag_values([self.frame(A=[" RUN ", "  "])], ["A"])

        assert out["A"].tolist() == ["RUN", ""]

    def test_numeric_dtype_untouched(self):
        source = self.frame(A=[1, 2])
        (out,) = numeric_tag_values([source], ["A"])

        assert out["A"].dtype == np.int64

    def test_other_columns_untouched(self):
        source = self.frame(A=[" 1.5"], A_description=[" 12 "])
        source[StatusKey("A")] = [" 0 "]
        (out,) = numeric_tag_values([source], ["A"])

        assert out[StatusKey("A")].tolist() == [" 0 "]
        assert out["A_description"].tolist() == [" 12 "]

    def test_decided_per_tag_across_frames(self):
        """A tag in two frames is text if any of its values is text."""
        first = self.frame(A=["  1.5"])
        second = self.frame(A=["  RUN"])
        out = numeric_tag_values([first, second], ["A"])

        assert [frame["A"].tolist() for frame in out] == [["1.5"], ["RUN"]]

    def test_input_frames_not_modified(self):
        source = self.frame(A=["  1.5"])
        numeric_tag_values([source], ["A"])

        assert source["A"].tolist() == ["  1.5"]


@pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.INT])
def test_numeric_tag_history(read_type):
    records = history("FIC101.PV", ["    52.8", "    53.1"])
    kwargs = {"read_type": read_type, "interval": 60} if read_type is ReaderType.INT else {}

    df = read_df(records, ["FIC101.PV"], **kwargs)
    data = read_json(records, ["FIC101.PV"], **kwargs)

    assert df["FIC101.PV"].dtype == np.float64
    assert df["FIC101.PV"].tolist() == [52.8, 53.1]
    assert json_values(data, "FIC101.PV") == [52.8, 53.1]
    assert all(type(value) is float for value in json_values(data, "FIC101.PV"))


def test_text_tag_history():
    records = history("VALVE1.PHASE", ["  HEATING     ", "COOLING   "])

    df = read_df(records, ["VALVE1.PHASE"])
    data = read_json(records, ["VALVE1.PHASE"])

    assert df["VALVE1.PHASE"].tolist() == ["HEATING", "COOLING"]
    assert json_values(data, "VALVE1.PHASE") == ["HEATING", "COOLING"]


def test_mixed_tag_history_stays_text():
    records = history("MIX", ["   1.5", "  STOPPED "])

    df = read_df(records, ["MIX"])
    data = read_json(records, ["MIX"])

    assert df["MIX"].tolist() == ["1.5", "STOPPED"]
    assert json_values(data, "MIX") == ["1.5", "STOPPED"]


def test_empty_and_null_values():
    """In a numeric tag "" counts as null: NaN in a DataFrame, no JSON record."""
    records = history("NUM", ["  52.8", "", None, "  53"]) + [
        {"ts": "2025-01-01T00:00:00Z", "name": "TXT", "value": " RUN "},
        {"ts": "2025-01-01T00:01:00Z", "name": "TXT", "value": ""},
        {"ts": "2025-01-01T00:02:00Z", "name": "TXT", "value": None},
    ]

    df = read_df(records, ["NUM", "TXT"])
    data = read_json(records, ["NUM", "TXT"])

    assert df["NUM"].dtype == np.float64
    assert df["NUM"].iloc[[0, 3]].tolist() == [52.8, 53.0]
    assert bool(df["NUM"].iloc[[1, 2]].isna().all())
    assert json_values(data, "NUM") == [52.8, 53.0]
    # In a text tag "" keeps its record; null still gives none
    assert json_values(data, "TXT") == ["RUN", ""]


def test_multi_tag_numeric_and_text_columns_agree_with_json():
    records = history("FIC101.PV", ["    52.8", "    53.1", "   54"]) + history(
        "VALVE1.PHASE", ["  HEATING  ", "  HOLD  "]
    )
    tags = ["FIC101.PV", "VALVE1.PHASE"]

    df = read_df(records, tags)
    data = read_json(records, tags)

    assert df["FIC101.PV"].dtype == np.float64
    assert not pd.api.types.is_numeric_dtype(df["VALVE1.PHASE"])
    for tag in tags:
        assert json_values(data, tag) == df[tag].dropna().tolist()


def test_status_untouched():
    records = history("NUM", ["  52.8", "  53"], statuses=[0, 192])

    df = read_df(records, ["NUM"], include=IncludeFields.STATUS)
    data = read_json(records, ["NUM"], include=IncludeFields.STATUS)

    assert df["NUM_status"].tolist() == [0, 192]
    assert [record["status"] for record in data] == [0, 192]
    assert [record["value"] for record in data] == [52.8, 53.0]


def test_question_mark_run_with_status():
    """With status requested, a missing value with a status keeps its point in both formats."""
    records = history("FIC101.PV", ["  52.8", "????????", "  53"], statuses=[0, 192, 0])

    df = read_df(records, ["FIC101.PV"], include=IncludeFields.STATUS)
    data = read_json(records, ["FIC101.PV"], include=IncludeFields.STATUS)

    assert len(df) == 3
    assert df["FIC101.PV"].isna().tolist() == [False, True, False]
    assert df["FIC101.PV_status"].tolist() == [0, 192, 0]
    assert [(record["value"], record["status"]) for record in data] == [
        (52.8, 0),
        (None, 192),
        (53.0, 0),
    ]


def test_missing_value_without_status_has_no_record():
    """No record for a missing value when status is not requested or the point has none."""
    records = history("FIC101.PV", ["  52.8", "????????", "  53"], statuses=[0, 192, 0])
    assert json_values(read_json(records, ["FIC101.PV"]), "FIC101.PV") == [52.8, 53.0]

    records = history("FIC101.PV", ["  52.8", "????????", "  53"], statuses=[0, None, 0])
    data = read_json(records, ["FIC101.PV"], include=IncludeFields.STATUS)
    assert [(record["value"], record["status"]) for record in data] == [(52.8, 0), (53.0, 0)]


@pytest.mark.usefixtures("definitions_known")
def test_question_mark_run_is_not_a_warning(caplog):
    values = [f"  {i}.5" for i in range(30)] + ["????????"]
    data = read_json(history("FIC101.PV", values), ["FIC101.PV"])

    assert len(data) == 30
    assert all(isinstance(record["value"], float) for record in data)
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_description_untouched():
    records = [
        {**record, "name->ip_description": "  12  "} for record in history("NUM", ["  52.8"])
    ]

    df = read_df(records, ["NUM"], include=IncludeFields.DESCRIPTION)
    data = read_json(records, ["NUM"], include=IncludeFields.DESCRIPTION)

    assert df["NUM_description"].tolist() == ["  12  "]
    assert data[0]["description"] == "  12  "
    assert data[0]["value"] == 52.8


def test_json_integers_stay_int():
    data = read_json(history("COUNT", [1, 2]), ["COUNT"])

    assert [(value, type(value)) for value in json_values(data, "COUNT")] == [(1, int), (2, int)]


def test_snapshot(monkeypatch):
    frozen = pd.Timestamp("2025-06-20 09:00:00")
    monkeypatch.setattr("aspy21.readers.snapshot_reader.current_time", lambda tz: frozen)
    records = [
        {"name": "FIC101.PV", "name->ip_input_value": "    52.8", "name->ip_input_quality": 0},
        {"name": "VALVE1.PHASE", "name->ip_input_value": " HOLD  ", "name->ip_input_quality": 0},
    ]
    tags = ["FIC101.PV", "VALVE1.PHASE"]

    with respx.mock:
        respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=records))
        with AspenClient(BASE_URL, datasource="IP21") as client:
            df = client.read(tags, output=OutputFormat.DATAFRAME, include=IncludeFields.STATUS)
            data = client.read(tags, output=OutputFormat.JSON)

    assert df["FIC101.PV"].dtype == np.float64
    assert df["FIC101.PV"].tolist() == [52.8]
    assert df["VALVE1.PHASE"].tolist() == ["HOLD"]
    assert df["FIC101.PV_status"].tolist() == [0]
    assert [record["value"] for record in data] == [52.8, "HOLD"]


@pytest.mark.parametrize("output", [OutputFormat.DATAFRAME, OutputFormat.JSON])
def test_aggregates(output):
    cols = [{"i": 0, "n": "ts"}, {"i": 1, "n": "name"}, {"i": 2, "n": "avg"}]
    rows = [
        {"fld": [{"i": 0, "v": f"2025-01-01T00:0{i}:00Z"}, {"i": 1, "v": "A"}, {"i": 2, "v": v}]}
        for i, v in enumerate(["   52.8", "  53.2"])
    ]
    response = {"data": [{"cols": cols, "rows": rows}]}

    result = read(response, ["A"], output, read_type=ReaderType.AVG, interval=60)

    if output is OutputFormat.DATAFRAME:
        assert result["A"].dtype == np.float64
        assert result["A"].tolist() == [52.8, 53.2]
    else:
        assert json_values(result, "A") == [52.8, 53.2]


@pytest.mark.usefixtures("definitions_known")
def test_cache_stores_converted_values():
    records = history("NUM", ["  52.8"])
    with respx.mock:
        route = respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=records))
        with AspenClient(BASE_URL, datasource="IP21", cache=True) as client:
            first = client.read(["NUM"], **RANGE, read_type=ReaderType.RAW)
            second = client.read(["NUM"], **RANGE, read_type=ReaderType.RAW)

    assert route.call_count == 1
    assert (
        first
        == second
        == [
            {"timestamp": second[0]["timestamp"], "tag": "NUM", "value": 52.8},
        ]
    )
