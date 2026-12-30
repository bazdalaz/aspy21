import pytest

from aspy21.models import ReaderType
from aspy21.query_builder import SqlHistoryQueryBuilder, SqlSnapshotQueryBuilder


def test_build_snapshot_sql_query_multiple_tags():
    builder = SqlSnapshotQueryBuilder()
    xml = builder.build(
        tags=["VALVE_1.PV", "PRESS_1.PV"],
        datasource="IP21",
        with_description=False,
    )

    assert '<SQL g="aspy21_snapshot"' in xml
    assert 't="SQLplus"' in xml
    assert 'ds="IP21"' in xml
    assert 'm="2"' in xml
    expected_query = (
        "Select name, name->ip_input_value from all_records "
        "where name in ('VALVE_1.PV', 'PRESS_1.PV')"
    )
    assert expected_query in xml


def test_build_snapshot_sql_query_with_description_single_tag():
    builder = SqlSnapshotQueryBuilder()
    xml = builder.build(
        tags=["REACTOR_1.PHASE"],
        datasource="PLANT",
        with_description=True,
        include_status=True,
    )

    expected_query = (
        "Select name, name->ip_description, name->ip_input_value, name->ip_input_quality "
        "from all_records where name in ('REACTOR_1.PHASE')"
    )
    assert expected_query in xml
    assert 'ds="PLANT"' in xml
    assert 'm="1"' in xml


def test_build_snapshot_sql_query_requires_tag():
    builder = SqlSnapshotQueryBuilder()
    with pytest.raises(ValueError):
        builder.build(tags=[], datasource="IP21")


INJECTION_TAG = "T1' or name like '%"


def _cdata_sql(xml: str) -> str:
    import xml.etree.ElementTree as ET

    return ET.fromstring(xml).text or ""


def test_history_query_escapes_quotes_in_tags():
    from aspy21.models import ReaderType
    from aspy21.query_builder import SqlHistoryQueryBuilder

    builder = SqlHistoryQueryBuilder()
    single = builder.build([INJECTION_TAG], "2025-01-01", "2025-01-02", "IP21", ReaderType.RAW)
    multi = builder.build([INJECTION_TAG, "T2"], "2025-01-01", "2025-01-02", "IP21", ReaderType.RAW)

    assert "name='T1'' or name like ''%'" in _cdata_sql(single)
    assert "name in ('T1'' or name like ''%', 'T2')" in _cdata_sql(multi)


def test_snapshot_query_escapes_quotes_in_tags():
    xml = SqlSnapshotQueryBuilder().build(tags=[INJECTION_TAG], datasource="IP21")

    assert "where name in ('T1'' or name like ''%')" in _cdata_sql(xml)


def test_search_query_escapes_quotes_in_patterns():
    from aspy21.query_builder import SqlSearchQueryBuilder

    xml = SqlSearchQueryBuilder().build(
        datasource="IP21", description="x' or '1'='1", tag_pattern="T'*"
    )
    sql = _cdata_sql(xml)

    assert "d like '%x'' or ''1''=''1%'" in sql
    assert "name like 'T''%'" in sql


def test_aggregates_query_escapes_quotes():
    import xml.etree.ElementTree as ET

    from aspy21.models import ReaderType
    from aspy21.query_builder import SqlAggregatesQueryBuilder

    builder = SqlAggregatesQueryBuilder()
    xml = builder.build(
        tags=[INJECTION_TAG],
        start="2025-01-01",
        end="2025-01-02",
        datasource="IP21",
        read_type=ReaderType.AVG,
        interval=60,
    )
    sql = ET.fromstring(xml).text or ""

    assert "name = 'T1'' or name like ''%'" in sql

    # Timestamps are parsed, so an injection attempt is rejected before building SQL
    with pytest.raises(ValueError):
        builder.build(
            tags=["T1"],
            start="2025-01-01' or '1'='1",
            end="2025-01-02",
            datasource="IP21",
            read_type=ReaderType.AVG,
            interval=60,
        )


@pytest.mark.parametrize("datasource", ['IP21" x="1', "A<B&C"])
def test_datasource_is_escaped_in_xml_attribute(datasource):
    import xml.etree.ElementTree as ET

    from aspy21.models import ReaderType
    from aspy21.query_builder import SqlHistoryQueryBuilder, SqlSearchQueryBuilder

    xmls = [
        SqlSnapshotQueryBuilder().build(tags=["T1"], datasource=datasource),
        SqlHistoryQueryBuilder().build(
            ["T1"], "2025-01-01", "2025-01-02", datasource, ReaderType.RAW
        ),
        SqlSearchQueryBuilder().build(datasource=datasource, description="temp"),
    ]
    for xml in xmls:
        root = ET.fromstring(xml)
        assert root.get("ds") == datasource
        assert "x" not in root.attrib


def test_cdata_terminator_is_rejected():
    from aspy21.models import ReaderType
    from aspy21.query_builder import SqlHistoryQueryBuilder

    with pytest.raises(ValueError, match=r"\]\]>"):
        SqlSnapshotQueryBuilder().build(tags=["T1]]><x/>"], datasource="IP21")
    with pytest.raises(ValueError, match=r"\]\]>"):
        SqlHistoryQueryBuilder().build(
            ["T1]]>"], "2025-01-01", "2025-01-02", "IP21", ReaderType.RAW
        )


def test_aggregates_query_converts_timestamps_to_ip21_format():
    """IP.21 rejects ISO timestamps such as 2026-10-21T13:35:59.747433."""
    from aspy21.models import ReaderType
    from aspy21.query_builder import SqlAggregatesQueryBuilder

    xml = SqlAggregatesQueryBuilder().build(
        tags=["T1"],
        start="2026-10-21T13:35:59.747433",
        end="2026-10-21 14:35:59",
        datasource="IP21",
        read_type=ReaderType.AVG,
    )

    assert "BETWEEN '21-Oct-26 13:35:59' AND '21-Oct-26 14:35:59'" in _cdata_sql(xml)


def test_timestamp_of_every_month():
    from aspy21.query_builder import sql_timestamp

    names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    assert [sql_timestamp(f"2025-{month:02d}-09 08:07:06") for month in range(1, 13)] == [
        f"09-{name}-25 08:07:06" for name in names
    ]


@pytest.mark.parametrize("loc", ["de_DE.UTF-8", "fr_FR.UTF-8", "pl_PL.UTF-8"])
def test_timestamp_month_names_do_not_depend_on_locale(loc):
    import locale

    from aspy21.query_builder import sql_timestamp

    try:
        old = locale.setlocale(locale.LC_TIME)
        locale.setlocale(locale.LC_TIME, loc)
    except locale.Error:
        pytest.skip(f"locale {loc} not available")
    try:
        assert sql_timestamp("2025-10-01 08:00:00") == "01-Oct-25 08:00:00"
        assert sql_timestamp("2025-05-31 23:59:59.9") == "31-May-25 23:59:59"
    finally:
        locale.setlocale(locale.LC_TIME, old)


@pytest.mark.parametrize(
    ("read_type", "request_value"), [(ReaderType.RAW, "request=4"), (ReaderType.INT, "request=1")]
)
def test_history_query_attributes(read_type, request_value):
    xml = SqlHistoryQueryBuilder().build(["T1"], "2025-01-01", "2025-01-02", "IP21", read_type)

    assert 'to="30"' in xml  # previously "30   "
    assert request_value in _cdata_sql(xml)


def test_history_query_rejects_other_read_types():
    with pytest.raises(ValueError, match="RAW and INT"):
        SqlHistoryQueryBuilder().build(["T1"], "2025-01-01", "2025-01-02", "IP21", ReaderType.AVG)


def _search_sql(description: str, tag_pattern: str = "*") -> str:
    from aspy21.query_builder import SqlSearchQueryBuilder

    xml = SqlSearchQueryBuilder().build(
        datasource="IP21", description=description, tag_pattern=tag_pattern
    )
    return _cdata_sql(xml)


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("pump", "%pump%"),  # no wildcards: substring
        ("*pump", "%pump"),  # wildcards: used as written (ends with)
        ("pump*", "pump%"),  # starts with
        ("?AI*", "_AI%"),
        ("FIC_101", "%FIC!_101%"),  # literal _ and % are escaped
        ("50%", "%50!%%"),
        ("?_*", "_!_%"),
        ("a!_b", "%a!!!_b%"),  # and so is the escape character next to them
        ("Stop!", "%Stop!%"),  # but not alone: the query has no ESCAPE
    ],
)
def test_like_pattern(pattern, expected):
    from aspy21.query_builder import like_pattern

    assert like_pattern(pattern) == expected


def test_search_query_uses_same_rule_for_tag_and_description():
    sql = _search_sql("pump*", "FIC_101")

    assert sql.endswith(
        "where (d like 'pump%' or d like ' %pump%') and name like '%FIC!_101%' escape '!'"
    )


@pytest.mark.parametrize(
    ("description", "tag_pattern", "where"),
    [
        ("pump", "*", "d like '%pump%'"),
        ("pump*", "?AI*", "(d like 'pump%' or d like ' %pump%') and name like '_AI%'"),
        ("Stop!", "FIC101", "d like '%Stop!%' and name like '%FIC101%'"),
        ("it's \\ [a-z]", "*", "d like '%it''s \\ [a-z]%'"),
    ],
)
def test_search_query_without_literal_wildcards_is_unchanged(description, tag_pattern, where):
    from aspy21.query_builder import SqlSearchQueryBuilder

    xml = SqlSearchQueryBuilder().build(
        datasource="IP21", description=description, tag_pattern=tag_pattern, max_results=7
    )

    assert xml == (
        '<SQL g="aspy21_search" t="SQLplus" ds="IP21" '
        'dso="CHARINT=N;CHARFLOAT=N;CHARTIME=N;CONVERTERRORS=N" '
        'm="7" to="30" response="Original" s="1"><![CDATA['
        "Select name width 256, name->ip_description d "
        f"from all_records where {where}]]></SQL>"
    )


def test_search_query_omits_name_filter_for_star():
    assert "name like" not in _search_sql("pump")


@pytest.mark.parametrize("tag_pattern", ["***", ""])
def test_search_query_omits_name_filter_for_a_pattern_that_matches_all(tag_pattern):
    assert _search_sql("pump", tag_pattern) == _search_sql("pump")


@pytest.mark.parametrize(
    ("pattern", "value", "matches"),
    [
        ("FIC_101", "XFIC_101.PV", True),  # substring
        ("FIC_101", "FICX101", False),  # _ is literal
        ("50%", "Valve 50% open", True),
        ("50%", "Valve 500 open", False),  # % is literal
        ("pump*", "Pump motor", True),
        ("pump*", "Main pump", False),  # anchored when wildcards are given
        ("*pump", "Main pump", True),
        ("?AI_1*", "XAI_101", True),
        ("?AI_1*", "AI_101", False),  # ? is exactly one character
        ("A.B", "AXB", False),  # regex characters are literal
        ("[AB]", "x[AB]y", True),
        ("[AB]", "A", False),
        ("*", "", True),
        ("", "anything", True),
        ("***", "", True),
        ("a**b***", "AxxBx", True),
        ("a**b***", "xAxxB", False),
        ("a*?*b", "AB", False),  # ? still needs its character
        ("a*?*b", "AxB", True),
    ],
)
def test_pattern_matcher(pattern, value, matches):
    from aspy21.query_builder import pattern_matcher

    assert pattern_matcher(pattern)(value) is matches


def test_pattern_matcher_case():
    from aspy21.query_builder import pattern_matcher

    assert pattern_matcher("fic*")("FIC101")
    assert not pattern_matcher("fic*", case_sensitive=True)("FIC101")
    assert pattern_matcher("FIC*", case_sensitive=True)("FIC101")


def test_pattern_matcher_is_fast_on_many_stars():
    import time

    from aspy21.query_builder import pattern_matcher

    started = time.perf_counter()
    assert not pattern_matcher("*a" * 14 + "b")("a" * 28)
    assert time.perf_counter() - started < 0.1


def test_pattern_matcher_is_fast_on_a_long_run_of_stars():
    import time

    from aspy21.query_builder import pattern_matcher

    matches = pattern_matcher("T" + "*" * 10_000 + "x")
    started = time.perf_counter()
    assert not any(matches(f"T{i}") for i in range(1000))
    assert time.perf_counter() - started < 0.1


def test_pattern_matcher_treats_none_as_empty():
    from aspy21.query_builder import pattern_matcher

    assert pattern_matcher("*")(None)
    assert not pattern_matcher("FIC*")(None)
    assert not pattern_matcher("FIC*", case_sensitive=True)(None)
