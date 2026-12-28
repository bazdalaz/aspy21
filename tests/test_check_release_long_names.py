"""The "longnames" section of the release check, against a server that cuts names."""

import importlib.util
import logging
import sys
from pathlib import Path

import httpx
import pytest
import respx

from .test_long_tag_names import CUT, LONG, OTHER, Server

SCRIPT = Path(__file__).parent.parent / "scripts" / "check_release.py"
BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"


@pytest.fixture(scope="module")
def cr():
    spec = importlib.util.spec_from_file_location("check_release_long_names", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    path = sys.path[:]
    spec.loader.exec_module(module)
    yield module
    sys.path[:] = path
    sys.modules.pop(spec.name, None)


@pytest.fixture(autouse=True)
def restore_logging():
    logger = logging.getLogger("aspy21")
    saved = (logger.handlers[:], logger.level, logger.propagate)
    yield
    logger.handlers, level, logger.propagate = saved
    logger.setLevel(level)


@pytest.fixture
def run(cr, monkeypatch, capsys):
    settings = {
        "ASPEN_BASE_URL": BASE_URL,
        "ASPEN_USERNAME": "someuser",
        "ASPEN_PASSWORD": "s3cret-pw",
        "ASPEN_DATASOURCE": "PLANTDS",
        "ASPEN_TEST_TAGS": "short.pv",
        "ASPEN_SERVER_TIMEZONE": "Europe/Berlin",
        "ASPEN_VERIFY_SSL": "True",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    # The settings come from the environment, never from the .env of the project
    monkeypatch.setattr("live_checks.load_dotenv", lambda path: None)

    def start(server) -> tuple[int, str]:
        with respx.mock:
            respx.route(host="aspen.local").mock(side_effect=server)
            arguments = ["--section", "longnames", "--log-level", "DEBUG"]
            code = cr.main(arguments)
        out = capsys.readouterr().out
        out = out[out.index("[longnames]") :]
        for text in ("REACTOR", "reactor", "31337", "s3cret-pw", "PLANTDS", "aspen.local"):
            assert text not in out
        return code, out

    return start


@pytest.fixture
def server() -> Server:
    fake = Server()
    fake.add("SHORT.PV", 31337.5)
    fake.add(CUT, 31337.5)
    fake.add(LONG, 31337.5, 31337.6)
    fake.add(OTHER, 31337.5)
    return fake


def test_long_names_are_read(run, server):
    server.unreadable = {LONG}

    code, out = run(server)

    assert code == 0, out
    assert "names longer than 24 characters: 2 of 4" in out
    assert "2 tags read, 2 sent with a value, 0 missing" in out
    assert "1 unreadable and 0 empty before the one read" in out
    assert "[PASS] RAW: the values are in the result: 1 rows sent" in out
    assert "[PASS] AVG: the values are in the result: 1 rows sent" in out


def test_tags_without_a_current_value_are_no_failure(run, server):
    server.values[LONG][0] = None

    code, out = run(server)

    assert code == 0, out
    assert "2 tags read, 1 sent with a value, 0 missing" in out

    server.values[OTHER][0] = None

    code, out = run(server)

    assert code == 0, out
    assert "[SKIP] SNAPSHOT of long names: no current value of 2 tags" in out


def test_skipped_without_a_long_name(run, server):
    del server.values[LONG], server.values[OTHER]

    code, out = run(server)

    assert code == 1
    assert "[SKIP] reads of a long name: Browse found none" in out
    assert "FAILED: nothing was checked" in out


def test_skipped_when_no_history_is_readable(run, server):
    server.unreadable = {LONG}
    server.values[OTHER] = []
    # The snapshot still shows a current value of the tag without history
    server.rows = lambda name, query, rows=server.rows: (
        [{"name": OTHER, "name->ip_input_value": 31337.5}]
        if name == OTHER and 'g="aspy21_snapshot"' in query
        else rows(name, query)
    )

    code, out = run(server)

    assert code == 0, out
    assert "2 tags tried: 1 with unreadable history, 1 without values" in out
    assert "[PASS] SNAPSHOT" in out


def test_cut_names_are_found(cr, run, server, monkeypatch):
    """Without the width the rows match no tag, as before the fix: the section must fail."""
    monkeypatch.setattr(cr.query_builder, "name_column", lambda tags: "name")

    code, out = run(server)

    assert code == 1
    assert "[FAIL] SNAPSHOT" in out
    assert "[FAIL] RAW: the values are in the result: 2 rows sent" in out
    assert "[FAIL] AVG: the values are in the result: 2 rows sent" in out


@pytest.mark.parametrize("kind", ["history", "aggregates"])
def test_a_rejected_width_is_not_taken_for_unreadable_history(run, server, kind):
    def reject_width(request: httpx.Request) -> httpx.Response:
        query = request.content.decode()
        if f'g="aspy21_{kind}"' in query and "name width" in query:
            return httpx.Response(200, json=[{"AtPD_ErrorCode": 1, "AtPD_ErrorString": LONG}])
        return server(request)

    code, out = run(reject_width)

    assert code == 1
    read = "RAW" if kind == "history" else "AVG"
    assert f"[FAIL] {read}: the server accepts the width of the name" in out


def test_errors_name_nothing(run, server):
    def denied(request: httpx.Request) -> httpx.Response:
        if 'g="aspy21_snapshot"' in request.content.decode():
            error = {"AtPD_ErrorCode": 1, "AtPD_ErrorString": f"{LONG} at aspen.local denied"}
            return httpx.Response(200, json=[error])
        return server(request)

    code, out = run(denied)

    assert code == 1
    assert "[FAIL] longnames stopped: AspenSqlError" in out
