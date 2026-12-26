"""The _ and % checks of the "search" section, against a server that follows LIKE."""

import re

import httpx
import pytest
import respx

from .test_check_release import BASE_URL, check_release, env, restore_logging  # noqa: F401
from .test_search_escape import Server

ROWS = [
    ("ZONE_A.PV", "Ratio QX_71 high"),
    ("ZONE_B.PV", "Opening QX%71"),
    ("ZONEXC.PV", "Ratio QXY71 high"),
]


@pytest.fixture
def run(check_release, env, capsys):  # noqa: F811
    def start(rows, answer=None) -> str:
        server = Server(rows)

        def browse(request: httpx.Request) -> httpx.Response:
            tags = [{"t": "TAG_A", "m": "IP_AnalogMap"}]
            return httpx.Response(200, json={"data": {"tags": tags}})

        def sql(request: httpx.Request) -> httpx.Response:
            if b'g="aspy21_search"' not in request.content:
                return httpx.Response(200, json=[])
            return (answer and answer(request)) or server(request)

        with respx.mock(assert_all_called=False) as router:
            router.get(url__startswith=f"{BASE_URL}/Browse").mock(side_effect=browse)
            router.post(f"{BASE_URL}/SQL").mock(side_effect=sql)
            check_release.main(["--env-file", str(env), "--section", "search"])
        out = capsys.readouterr().out
        assert not re.search("ZONE|QX|Ratio|Opening", out)
        return out

    return start


def test_literal_wildcards_are_found(run):
    out = run(ROWS)

    assert "[PASS] _ in the description: finds the tags: 1 tags expected, 1 found" in out
    assert "[PASS] % in the description: finds the tags: 1 tags expected, 1 found" in out
    assert "[PASS] _ in the tag pattern: finds the tags: 2 tags expected, 2 found" in out
    both = "_ or % in the tag pattern and the description"
    assert f"[PASS] {both}: finds the tags: 1 tags expected, 1 found" in out
    assert f"[PASS] {both}: every result matches" in out
    assert "[FAIL] _" not in out and "[FAIL] %" not in out


def test_skipped_when_no_tag_fits(run):
    out = run([("ZONEXC.PV", "Ratio QXY71 high")])

    assert "[SKIP] _ in the description: no such description in the list" in out
    assert "[SKIP] % in the description" in out
    assert "[SKIP] _ or % in the tag pattern and the description: no such tag in the list" in out
    assert "[SKIP] _ in the tag pattern: no such name in the list" in out


def test_server_without_escape_fails(run):
    """Whether the server ignores ESCAPE and finds nothing, or rejects the query."""

    def ignores(request: httpx.Request) -> httpx.Response | None:
        empty = httpx.Response(200, json={"data": [{"rows": []}]})
        return empty if b" escape " in request.content else None

    out = run(ROWS, ignores)
    assert "[FAIL] _ in the description: finds the tags: 1 tags expected, 0 found, 1 miss" in out

    def rejects(request: httpx.Request) -> httpx.Response | None:
        error = {"AtPD_ErrorCode": -1, "AtPD_ErrorString": "Syntax error near ZONE!_% QX!_71"}
        return httpx.Response(200, json=[error]) if b" escape " in request.content else None

    out = run(ROWS, rejects)
    for label in (
        "_ in the description",
        "% in the description",
        "_ or % in the tag pattern and the description",
        "_ in the tag pattern",
    ):
        assert f"[FAIL] {label}: the server accepts the query: AspenSqlError\n" in out
