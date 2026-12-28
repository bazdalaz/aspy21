"""Tests for argument handling: repeated and string tags, enum values, settings, Browse bodies."""

import json

import httpx
import pandas as pd
import pytest
import respx

from aspy21 import AspenBrowseError, AspenClient, IncludeFields, OutputFormat, ReaderType

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SQL_URL = f"{BASE_URL}/SQL"
BROWSE_URL = f"{BASE_URL}/Browse"
START, END = "2025-01-01 00:00:00", "2025-01-01 01:00:00"


@pytest.fixture
def client():
    with AspenClient(BASE_URL, datasource="IP21") as aspen:
        yield aspen


def history_rows(*names):
    return [{"ts": "2025-01-01T00:00:00Z", "name": name, "value": 1.5} for name in names]


def snapshot_rows(*names):
    return [
        {"name": name, "name->ip_input_value": value, "name->ip_input_quality": "Good"}
        for value, name in enumerate(names, start=1)
    ]


class TestRepeatedTags:
    @respx.mock
    def test_repeated_tag_gives_one_record_per_value(self, client):
        route = respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=history_rows("T1")))

        data = client.read(["T1", "T1"], start=START, end=END, read_type=ReaderType.RAW)

        assert data == [{"timestamp": "2025-01-01T00:00:00", "tag": "T1", "value": 1.5}]
        assert route.calls.last.request.content.decode().count("'T1'") == 1

    @respx.mock
    def test_repeated_tag_gives_one_column(self, client):
        respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=history_rows("T1")))

        df = client.read(
            ["T1", "T1"],
            start=START,
            end=END,
            read_type=ReaderType.RAW,
            output=OutputFormat.DATAFRAME,
        )

        assert list(df.columns) == ["T1"]

    @respx.mock
    def test_names_differing_in_case_are_one_tag_first_spelling_wins(self, client):
        respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=history_rows("TAG1")))

        df = client.read(
            ["TAG1", "tag1"],
            start=START,
            end=END,
            read_type=ReaderType.RAW,
            output=OutputFormat.DATAFRAME,
        )

        assert list(df.columns) == ["TAG1"]
        assert df["TAG1"].tolist() == [1.5]

    @respx.mock
    def test_snapshot_keeps_first_spelling(self, client):
        respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=snapshot_rows("TAG1")))

        df = client.read(["tag1", "TAG1"], output=OutputFormat.DATAFRAME)

        assert list(df.columns) == ["tag1"]
        assert df["tag1"].tolist() == [1]

    @respx.mock
    def test_order_of_first_occurrence_is_kept(self, client):
        respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=snapshot_rows("A", "B")))

        df = client.read(["B", "A", "b"], output=OutputFormat.DATAFRAME)

        assert list(df.columns) == ["B", "A"]

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_repeats_share_the_cache_entry(self):
        route = respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=history_rows("T1")))

        with AspenClient(BASE_URL, datasource="IP21", cache=True) as aspen:
            first = aspen.read(["T1"], start=START, end=END, read_type=ReaderType.RAW)
            second = aspen.read(["T1", "t1"], start=START, end=END, read_type=ReaderType.RAW)

        assert first == second
        assert route.call_count == 1


class TestStringTags:
    @respx.mock
    @pytest.mark.parametrize("tags", ["TAG1", ""])
    def test_read_rejects_string(self, client, tags):
        route = respx.post(SQL_URL)

        with pytest.raises(ValueError, match="list of tag names, not a string"):
            client.read(tags, start=START, end=END)  # type: ignore[arg-type]

        assert not route.called

    def test_invalidate_cache_rejects_string(self):
        with (
            AspenClient(BASE_URL, datasource="IP21", cache=True) as aspen,
            pytest.raises(ValueError, match="list of tag names, not a string"),
        ):
            aspen.invalidate_cache(tags="TAG1")  # type: ignore[arg-type]

    @pytest.mark.parametrize("tags", [[None], ["TAG1", None], [""], [5], 5])
    @pytest.mark.parametrize("cache", [True, False])
    def test_invalidate_cache_checks_tags_like_read(self, tags, cache):
        with AspenClient(BASE_URL, datasource="IP21", cache=cache) as aspen:
            with pytest.raises(ValueError, match="tags must be") as invalidated:
                aspen.invalidate_cache(tags=tags)
            with pytest.raises(ValueError, match="tags must be") as read:
                aspen.read(tags)
        assert str(invalidated.value) == str(read.value)

    @pytest.mark.parametrize("tags", [[], (), {"TAG1"}, pd.Index(["TAG1"]), iter(["TAG1"])])
    def test_invalidate_cache_accepts_other_collections(self, tags):
        with AspenClient(BASE_URL, datasource="IP21", cache=True) as aspen:
            assert aspen.invalidate_cache(tags=tags) == 0

    def test_invalidate_cache_rejects_string_without_cache(self, client):
        with pytest.raises(ValueError, match="list of tag names, not a string"):
            client.invalidate_cache(tags="TAG1")  # type: ignore[arg-type]


class TestPlainStringEnumValues:
    @respx.mock
    def test_read_accepts_enum_values_as_strings(self, client):
        respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=history_rows("T1")))

        as_strings = client.read(
            ["T1"],
            start=START,
            end=END,
            read_type="RAW",  # type: ignore[arg-type]
            include="STATUS",  # type: ignore[arg-type]
            output="DATAFRAME",  # type: ignore[arg-type]
        )
        as_enums = client.read(
            ["T1"],
            start=START,
            end=END,
            read_type=ReaderType.RAW,
            include=IncludeFields.STATUS,
            output=OutputFormat.DATAFRAME,
        )

        assert isinstance(as_strings, pd.DataFrame)
        pd.testing.assert_frame_equal(as_strings, as_enums)

    @respx.mock
    @pytest.mark.parametrize(
        ("argument", "value"),
        [("read_type", "raw"), ("read_type", "FOO"), ("include", "X"), ("output", "CSV")],
    )
    def test_read_rejects_unknown_values(self, client, argument, value):
        route = respx.post(SQL_URL)

        with pytest.raises(ValueError, match=f"'{value}' is not a valid"):
            client.read(["T1"], start=START, end=END, **{argument: value})

        assert not route.called

    @respx.mock
    def test_search_accepts_include_as_string(self, client):
        respx.get(BROWSE_URL).mock(
            return_value=httpx.Response(200, json={"data": {"tags": [{"t": "T1", "n": "Temp"}]}})
        )

        result = client.search("T*", include="DESCRIPTION")  # type: ignore[call-overload]

        assert result == [{"name": "T1", "description": "Temp"}]

    @respx.mock
    @pytest.mark.parametrize(
        ("argument", "value"),
        [("include", "description"), ("output", "CSV"), ("read_type", "raw")],
    )
    def test_search_rejects_unknown_values(self, client, argument, value):
        route = respx.get(BROWSE_URL)

        with pytest.raises(ValueError, match=f"'{value}' is not a valid"):
            client.search("T*", **{argument: value})

        assert not route.called


class TestBrowseResponses:
    @respx.mock
    @pytest.mark.parametrize(
        "body",
        [None, "text", [1], {"data": None}, {"data": {"tags": ["T1"]}}, {"data": {"tags": [None]}}],
    )
    def test_unexpected_body_raises_browse_error(self, client, body):
        respx.get(BROWSE_URL).mock(
            return_value=httpx.Response(
                200, content=json.dumps(body), headers={"Content-Type": "application/json"}
            )
        )

        with pytest.raises(AspenBrowseError, match="Unexpected Browse response"):
            client.search("T*")

    @respx.mock
    @pytest.mark.parametrize("entry", [{"t": "T1", "m": "real"}, {"t": "T1", "n": None, "m": "r"}])
    def test_missing_description_is_empty_not_map_type(self, client, entry):
        respx.get(BROWSE_URL).mock(
            return_value=httpx.Response(200, json={"data": {"tags": [entry]}})
        )
        # Browse sends no description: it is fetched through SQL, which has none here
        respx.post(SQL_URL).mock(return_value=httpx.Response(200, content=b""))

        result = client.search("T*", include=IncludeFields.DESCRIPTION)

        assert result == [{"name": "T1", "description": ""}]


class TestSnapshotColumnOrder:
    @respx.mock
    def test_columns_follow_requested_order(self, client):
        respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=snapshot_rows("A", "B")))

        df = client.read(["B", "A"], output=OutputFormat.DATAFRAME)

        assert list(df.columns) == ["B", "A"]
        assert df.iloc[0].tolist() == [2, 1]

    @respx.mock
    def test_columns_follow_requested_order_with_status(self, client):
        respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=snapshot_rows("A", "B")))

        df = client.read(["B", "A"], include=IncludeFields.STATUS, output=OutputFormat.DATAFRAME)

        assert list(df.columns) == ["B", "B_status", "A", "A_status"]


class TestChangingSettings:
    """base_url, datasource, server_timezone and retries apply to reads, searches and cache keys."""

    @respx.mock
    def test_base_url(self, client):
        other = "https://other.local/ProcessData/AtProcessDataREST.dll"
        old_sql = respx.post(SQL_URL)
        sql = respx.post(f"{other}/SQL").mock(
            return_value=httpx.Response(200, json=history_rows("T1"))
        )
        browse = respx.get(f"{other}/Browse").mock(
            return_value=httpx.Response(200, json={"data": {"tags": [{"t": "T1"}]}})
        )

        client.base_url = f"{other}/"

        assert client.base_url == other
        client.read(["T1"], start=START, end=END, read_type=ReaderType.RAW)
        assert client.search("T*") == ["T1"]
        assert sql.called
        assert browse.called
        assert not old_sql.called

    @respx.mock
    def test_datasource(self, client):
        sql = respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=history_rows("T1")))
        browse = respx.get(BROWSE_URL).mock(
            return_value=httpx.Response(200, json={"data": {"tags": [{"t": "T1"}]}})
        )

        client.datasource = "IP21B"

        client.read(["T1"], start=START, end=END, read_type=ReaderType.RAW)
        client.search("T*")
        assert 'ds="IP21B"' in sql.calls.last.request.content.decode()
        assert browse.calls.last.request.url.params["dataSource"] == "IP21B"

    def test_datasource_none_is_empty(self, client):
        client.datasource = None

        assert client.datasource == ""
        assert all(reader.datasource == "" for reader in client._readers)

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    def test_server_timezone(self, client):
        sql = respx.post(SQL_URL).mock(return_value=httpx.Response(200, json=history_rows("T1")))

        client.server_timezone = "Europe/Berlin"

        df = client.read(
            ["T1"],
            start="2025-01-01T00:00:00Z",
            end="2025-01-01T01:00:00Z",
            read_type=ReaderType.RAW,
            output=OutputFormat.DATAFRAME,
        )
        # Query in Berlin time (UTC+1), result localized to Berlin
        assert "01-Jan-25 01:00:00" in sql.calls.last.request.content.decode()
        assert str(df.index.tz) == "Europe/Berlin"
        assert all(reader.server_timezone == "Europe/Berlin" for reader in client._readers)

    @respx.mock
    @pytest.mark.parametrize("retries", [0, 1])
    def test_retries(self, client, retries):
        sql = respx.post(SQL_URL).mock(return_value=httpx.Response(503))
        browse = respx.get(BROWSE_URL).mock(return_value=httpx.Response(503))

        client.retries = retries

        with pytest.raises(httpx.HTTPStatusError):
            client.read(["T1"], start=START, end=END, read_type=ReaderType.RAW)
        with pytest.raises(httpx.HTTPStatusError):
            client.search("T*")
        assert sql.call_count == retries + 1
        assert browse.call_count == retries + 1

    @pytest.mark.usefixtures("definitions_known")
    @respx.mock
    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("base_url", "https://other.local/ProcessData/AtProcessDataREST.dll"),
            ("datasource", "IP21B"),
            ("server_timezone", "Europe/Berlin"),
        ],
    )
    def test_cache_key_follows_change(self, name, value):
        route = respx.route(method="POST", path__regex=r"/SQL$").mock(
            return_value=httpx.Response(200, json=history_rows("T1"))
        )
        respx.get(url__regex=r"/Browse").mock(
            return_value=httpx.Response(200, json={"data": {"tags": [{"t": "T1"}]}})
        )

        with AspenClient(BASE_URL, datasource="IP21", cache=True) as aspen:
            aspen.read(["T1"], start=START, end=END, read_type=ReaderType.RAW)
            aspen.search("T*")
            setattr(aspen, name, value)
            aspen.read(["T1"], start=START, end=END, read_type=ReaderType.RAW)
            aspen.search("T*")

        # The second read is not served from the first read's cache entry
        assert route.call_count == 2
        # Neither is the second search, except after a time zone change: search results
        # do not depend on it
        assert respx.calls.call_count == (3 if name == "server_timezone" else 4)

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("base_url", "https://other.local/ProcessData/AtProcessDataREST.dll"),
            ("datasource", "IP21B"),
        ],
    )
    def test_cache_identity_follows_change(self, client, name, value):
        before = client._client_cache_identity()

        setattr(client, name, value)

        identity = client._client_cache_identity()
        assert identity[name] == value
        assert identity["credentials"] == before["credentials"]

    def test_base_url_with_credentials_rejected(self, client):
        before = client.base_url

        with pytest.raises(ValueError, match="must not contain credentials") as excinfo:
            client.base_url = "https://user:s3cret@other.local/x.dll"

        assert "s3cret" not in str(excinfo.value)
        assert client.base_url == before
        assert all(reader.base_url == before for reader in client._readers)

    @pytest.mark.parametrize(
        "new_url",
        [
            "https://hostb.local/ProcessData/AtProcessDataREST.dll",
            "http://aspen.local/ProcessData/AtProcessDataREST.dll",
            "https://aspen.local:8443/ProcessData/AtProcessDataREST.dll",
        ],
    )
    @pytest.mark.parametrize("provided_client", [False, True])
    def test_url_credentials_do_not_move_to_another_origin(self, new_url, provided_client):
        url = "https://user:s3cret@aspen.local/ProcessData/AtProcessDataREST.dll"
        with httpx.Client() as http:
            aspen = AspenClient(
                url, datasource="IP21", http_client=http if provided_client else None
            )
            before = aspen.base_url
            identity = aspen._client_cache_identity()

            with pytest.raises(ValueError, match="create a new client") as excinfo:
                aspen.base_url = new_url

            assert "s3cret" not in str(excinfo.value)
            assert aspen.base_url == before
            assert all(reader.base_url == before for reader in aspen._readers)
            assert aspen._client_cache_identity() == identity
            aspen.close()

    @respx.mock
    @pytest.mark.parametrize(
        "new_url",
        [
            "https://aspen.local/Other/AtProcessDataREST.dll",
            "https://ASPEN.local:443/Other/AtProcessDataREST.dll",
        ],
    )
    def test_url_credentials_allow_same_origin_path_change(self, new_url):
        route = respx.post(url__regex=r"/Other/AtProcessDataREST\.dll/SQL$").mock(
            return_value=httpx.Response(200, json=history_rows("T1"))
        )
        url = "https://user:s3cret@aspen.local/ProcessData/AtProcessDataREST.dll"
        with AspenClient(url, datasource="IP21") as aspen:
            aspen.base_url = new_url
            aspen.read(["T1"], start=START, end=END, read_type=ReaderType.RAW)

        assert route.called
        assert route.calls.last.request.headers["Authorization"].startswith("Basic ")

    def test_explicit_auth_may_move_to_another_origin(self):
        """auth= given by the caller is their choice; the URL change is allowed."""
        with AspenClient(BASE_URL, datasource="IP21", auth=("user", "pass")) as aspen:
            aspen.base_url = "https://hostb.local/x.dll"

            assert aspen.base_url == "https://hostb.local/x.dll"

    @pytest.mark.parametrize(
        ("name", "value"), [("server_timezone", "Not/AZone"), ("retries", -1), ("retries", True)]
    )
    def test_invalid_value_raises_and_keeps_old_one(self, client, name, value):
        before = getattr(client, name)

        with pytest.raises(ValueError):
            setattr(client, name, value)

        assert getattr(client, name) == before
        assert all(getattr(reader, name) == before for reader in client._readers)

    @pytest.mark.parametrize(
        ("name", "value"), [("timeout", 5.0), ("verify_ssl", False), ("auth", ("u", "p"))]
    )
    def test_http_settings_stay_plain_attributes(self, client, name, value):
        setattr(client, name, value)

        assert getattr(client, name) == value
