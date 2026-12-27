"""Tests for tags named like another tag's status or description column (pump, pump_status)."""

from __future__ import annotations

import json

import httpx
import pandas as pd
import pytest
import respx

from aspy21 import AspenClient, CacheConfig, IncludeFields, OutputFormat, ReaderType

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


class TestDataFrame:
    @respx.mock
    @both_orders
    @pytest.mark.parametrize("read_type", [*HISTORY, ReaderType.SNAPSHOT])
    @pytest.mark.parametrize(
        ("include", "other"),
        [
            (IncludeFields.STATUS, "pump_status"),
            (IncludeFields.ALL, "pump_status"),
            (IncludeFields.DESCRIPTION, "pump_description"),
            (IncludeFields.ALL, "pump_description"),
        ],
    )
    def test_clash_raises_before_any_request(self, client, read_type, include, other, reverse):
        tags = ordered(["pump", other], reverse)
        route = mock_sql(tags, read_type)

        with pytest.raises(ValueError, match=f"'pump'.*'{other}'.*JSON.*separate"):
            client.read(
                tags, include=include, output=OutputFormat.DATAFRAME, **read_args(read_type)
            )

        assert not route.called

    @respx.mock
    @both_orders
    @pytest.mark.parametrize("read_type", AGGREGATES)
    def test_aggregates_clash_on_descriptions_only(self, client, read_type, reverse):
        """Aggregates have no status column, so <tag>_status is an ordinary tag."""
        tags = ordered(["pump", "pump_status"], reverse)
        mock_sql(tags, read_type)

        df = client.read(tags, include="STATUS", output="DATAFRAME", **read_args(read_type))

        assert list(df.columns) == tags
        assert df.iloc[0].to_dict() == {tag: VALUES[tag] for tag in tags}
        with pytest.raises(ValueError, match="'pump_description'"):
            client.read(
                ["pump", "pump_description"],
                include="ALL",
                output="DATAFRAME",
                **read_args(read_type),
            )

    @respx.mock
    @pytest.mark.parametrize(
        ("tags", "include"),
        [
            (["pump", "pump_status"], IncludeFields.NONE),
            (["pump", "pump_status"], IncludeFields.DESCRIPTION),
            (["pump", "pump_description"], IncludeFields.STATUS),
            (["pump_status"], IncludeFields.ALL),
        ],
    )
    def test_no_error_without_a_clash_in_the_requested_fields(self, client, tags, include):
        mock_sql(tags, ReaderType.RAW)

        df = client.read(
            tags, include=include, output=OutputFormat.DATAFRAME, **read_args(ReaderType.RAW)
        )

        assert df.columns.is_unique
        assert [df[tag].tolist() for tag in tags] == [[VALUES[tag]] for tag in tags]

    @respx.mock
    def test_names_are_compared_as_given(self, client):
        records = rows(["pump", "pump_status"], ReaderType.RAW)
        respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=records))

        df = client.read(
            ["pump", "PUMP_STATUS"],
            include="STATUS",
            output="DATAFRAME",
            **read_args(ReaderType.RAW),
        )

        assert list(df.columns) == ["pump", "pump_status", "PUMP_STATUS", "PUMP_STATUS_status"]
        assert df.iloc[0].tolist() == [1.5, 0, 20.5, 8]

    @respx.mock
    def test_clash_raises_before_the_cache_lookup(self, monkeypatch):
        with AspenClient(BASE_URL, datasource="IP21", cache=True) as client:
            assert client._cache is not None

            def no_lookup(*args, **kwargs):
                raise AssertionError("cache was read")

            monkeypatch.setattr(client._cache, "get", no_lookup)
            with pytest.raises(ValueError, match="'pump_status'"):
                client.read(
                    ["pump", "pump_status"],
                    include=IncludeFields.STATUS,
                    output=OutputFormat.DATAFRAME,
                    **read_args(ReaderType.RAW),
                )

    @respx.mock
    def test_column_names_are_plain_text(self, client):
        """The internal status key must not reach the result."""
        for read_type in (ReaderType.RAW, ReaderType.SNAPSHOT):
            mock_sql(["pump"], read_type)
            df = client.read(["pump"], include="ALL", output="DATAFRAME", **read_args(read_type))

            assert list(df.columns) == ["pump", "pump_description", "pump_status"]
            assert all(type(column) is str for column in df.columns)
            assert df.columns.dtype == pd.Index(["pump"]).dtype


class TestHybridSearch:
    def mock_browse(self) -> None:
        body = {"data": {"tags": [{"t": "pump"}, {"t": "pump_status"}]}}
        respx.get(BROWSE_URL).mock(return_value=httpx.Response(200, json=body))

    @respx.mock
    def test_dataframe_clash_raises_after_the_search(self, client):
        self.mock_browse()
        route = mock_sql(["pump", "pump_status"], ReaderType.RAW)

        with pytest.raises(ValueError, match="'pump_status'"):
            client.search(
                "pump*",
                start=START,
                end=END,
                read_type=ReaderType.RAW,
                include=IncludeFields.STATUS,
                output=OutputFormat.DATAFRAME,
            )

        assert not route.called

    @respx.mock
    def test_json_is_correct(self, client):
        self.mock_browse()
        mock_sql(["pump", "pump_status"], ReaderType.RAW)

        data = client.search(
            "pump*", start=START, end=END, read_type=ReaderType.RAW, include=IncludeFields.STATUS
        )

        assert [(r["tag"], r["value"], r["status"]) for r in data] == [
            ("pump", 1.5, 0),
            ("pump_status", 20.5, 8),
        ]


class TestAggregateStatusWarning:
    def warnings(self, caplog) -> list[str]:
        return [r.getMessage() for r in caplog.records if "no status" in r.getMessage()]

    @respx.mock
    @pytest.mark.parametrize("output", list(OutputFormat))
    @pytest.mark.parametrize("read_type", AGGREGATES)
    def test_one_warning_and_the_same_result(self, client, caplog, read_type, output):
        mock_sql(["pump", "pump_status"], read_type)

        def read(include):
            result = client.read(
                ["pump", "pump_status"], include=include, output=output, **read_args(read_type)
            )
            return result.to_dict() if isinstance(result, pd.DataFrame) else result

        plain, described = read(IncludeFields.NONE), read(IncludeFields.DESCRIPTION)
        assert self.warnings(caplog) == []

        assert read(IncludeFields.STATUS) == plain
        assert len(self.warnings(caplog)) == 1
        assert read_type.value in self.warnings(caplog)[0]

        assert read(IncludeFields.ALL) == described
        assert len(self.warnings(caplog)) == 2

    @respx.mock
    @pytest.mark.parametrize("read_type", [*HISTORY, ReaderType.SNAPSHOT])
    def test_no_warning_for_reads_with_a_status(self, client, caplog, read_type):
        mock_sql(["pump"], read_type)
        client.read(["pump"], include=IncludeFields.ALL, **read_args(read_type))
        assert self.warnings(caplog) == []

    @respx.mock
    def test_no_warning_when_the_read_becomes_a_snapshot(self, client, caplog):
        mock_sql(["pump"], ReaderType.SNAPSHOT)
        data = client.read(["pump"], include=IncludeFields.STATUS, read_type=ReaderType.AVG)
        assert data[0]["status"] == 0
        assert self.warnings(caplog) == []


class TestTagsArgument:
    @respx.mock
    @pytest.mark.parametrize(
        "make",
        [tuple, pd.Index, pd.Series, lambda tags: pd.Series(tags).to_numpy(), iter, dict.fromkeys],
        ids=["tuple", "index", "series", "array", "iterator", "dict"],
    )
    @pytest.mark.parametrize("read_type", [ReaderType.RAW, ReaderType.SNAPSHOT, ReaderType.AVG])
    def test_any_iterable_of_names(self, client, make, read_type):
        mock_sql(["pump", "pump_status"], read_type)

        data = client.read(make(["pump", "pump_status"]), **read_args(read_type))

        assert [(record["tag"], record["value"]) for record in data] == [
            ("pump", 1.5),
            ("pump_status", 20.5),
        ]

    @respx.mock
    def test_numpy_text_array_gives_plain_strings(self, client):
        import numpy as np

        mock_sql(["pump"], ReaderType.RAW)
        data = client.read(np.array(["pump"]), **read_args(ReaderType.RAW))
        assert type(data[0]["tag"]) is str
        assert json.loads(json.dumps(data)) == data

    @respx.mock
    @pytest.mark.parametrize("bad", [None, "", 5, float("nan"), b"pump", ["pump"]])
    def test_item_that_is_not_a_name(self, client, bad):
        route = mock_sql(["pump"], ReaderType.RAW)
        with pytest.raises(ValueError, match="tags must be non-empty strings"):
            client.read(["pump", bad], **read_args(ReaderType.RAW))
        assert not route.called

    @respx.mock
    @pytest.mark.parametrize("empty", [[], (), iter([]), pd.Index([])])
    def test_no_tags(self, client, empty):
        with pytest.raises(ValueError, match="At least one tag is required"):
            client.read(empty)

    @respx.mock
    @pytest.mark.parametrize("bad", [None, 5])
    def test_not_iterable(self, client, bad):
        with pytest.raises(ValueError, match="tags must be a list of tag names"):
            client.read(bad)

    def test_single_string_is_rejected(self, client):
        with pytest.raises(ValueError, match="not a string"):
            client.read("pump")


class TestCacheConfigValues:
    TTLS = ("ttl_search", "ttl_metadata", "ttl_historical", "ttl_snapshot", "ttl_aggregates")

    @pytest.mark.parametrize("value", [0, -1, 1.5, 10.0, True, "10", None])
    def test_max_size_must_be_a_positive_integer(self, value):
        with pytest.raises(ValueError, match="max_size must be a positive integer"):
            CacheConfig(max_size=value)

    @pytest.mark.parametrize("name", TTLS)
    @pytest.mark.parametrize("value", [-1, 1.5, 10.0, True, "10", None])
    def test_ttl_must_be_a_non_negative_integer(self, name, value):
        with pytest.raises(ValueError, match=f"{name} must be a non-negative integer"):
            CacheConfig(**{name: value})

    def test_smallest_values_are_accepted(self):
        config = CacheConfig(max_size=1, **dict.fromkeys(self.TTLS, 0))
        assert config.max_size == 1
        assert config.ttl_historical == 0
