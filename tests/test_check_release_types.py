"""The "types" section of the release check, and how it counts requests."""

import importlib.util
import json
import logging
import re
import sys
from pathlib import Path

import httpx
import pandas as pd
import pytest
import respx

from aspy21 import AspenSqlError

SCRIPT = Path(__file__).parent.parent / "scripts" / "check_release.py"
BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
DEFINITIONS = {"ANALOG": "IP_AnalogDef", "TEXT": "IP_TextDef", "DISC": "IP_DiscreteDef"}


@pytest.fixture(scope="module")
def cr():
    spec = importlib.util.spec_from_file_location("check_release_types", SCRIPT)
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


# --- Pure parts


def test_requests_for_definitions_are_counted_apart(cr):
    sent = [
        {"endpoint": "SQL", "kind": "aspy21_history", "m": "20"},
        {"endpoint": "SQL", "kind": "aspy21_definitions", "m": "2"},
        {"endpoint": "Browse"},
    ]
    assert cr.m_values(cr.data_requests(sent)) == ["20"]
    assert len(cr.lookups(sent)) == 1
    assert cr.request_count(sent) == "2 request(s) and 1 for definitions"
    assert cr.request_count(sent[:1]) == "1 request(s)"


def test_request_log_records_the_kind(cr):
    log = cr.RequestLog()
    body = '<SQL g="aspy21_definitions" m="1"><![CDATA[Select name]]></SQL>'
    log(httpx.Request("POST", f"{BASE_URL}/SQL", content=body))
    assert cr.lookups(log.requests) == log.requests


def test_row_counts_include_rows_with_a_missing_value(cr):
    nan = float("nan")
    df = pd.DataFrame({"A": [1.0, nan, nan], "A_status": [0, 0, nan], "B": [nan, nan, 2.0]})
    assert cr.row_counts(df, ["A", "B", "C"]) == {"A": 2, "B": 1, "C": 0}


def test_definition_kinds(cr):
    records = [
        {"name": "a", "DEFINITION": " ip_analogdef "},
        {"NAME": "b", "definition": "IP_TextDef"},
        {"Name": "c", "Definition": "IP_DiscreteDef"},
        {"name": "d", "DEFINITION": "MyDef"},
        {"name": "e", "DEFINITION": None},
        {"DEFINITION": "IP_TextDef"},
        "row",
    ]
    assert cr.definition_kinds(records) == {
        "A": "analog",
        "B": "text",
        "C": "discrete",
        "D": "other",
        "E": "none",
    }


def test_spread(cr):
    assert cr.spread(list("abcdef"), 3) == ["a", "c", "e"]
    assert cr.spread(["a"], 3) == ["a"]
    assert cr.spread([], 3) == []


@pytest.mark.parametrize(
    ("values", "state"),
    [
        ([1.5, 2], "numbers"),
        ([], "numbers"),
        ([">>>>"], "overflow"),
        (["<<", 1.5], "overflow"),
        (["1.5", "Bad"], "other text"),
        (["1.5", "Bad", ">>>"], "other text"),
        (["1.5"], "wrong type"),
        (["1E5", ">>>"], "wrong type"),
        (["????"], "wrong type"),
        ([""], "wrong type"),
        ([True], "wrong type"),
    ],
)
def test_analog_state(cr, values, state):
    assert cr.analog_state(values) == state


def test_leading_zero_tags(cr):
    records = [
        {"name": "a", "value": "  007 "},
        {"name": "b", "value": "0.7"},
        {"name": "c", "value": "0"},
        {"name": "d", "name->ip_input_value": "-01.5"},
        {"name": "text", "value": "007"},
        {"name": "f", "value": 7},
    ]
    assert cr.leading_zero_tags(records, {"A", "B", "C", "D", "F"}) == {"A", "D"}


TAGS = [f"t{i}" for i in range(40)]


class TestReadableTags:
    def run(self, cr, bad: set[str], limit: int = 40):
        sent = []

        def read(tags):
            sent.append(tags)
            if bad.intersection(tags):
                raise AspenSqlError("Cannot read disk history")

        return cr.readable_tags(TAGS, read, limit), len(sent)

    def test_all_readable(self, cr):
        assert self.run(cr, set()) == ((TAGS, 0, 0), 1)

    def test_only_the_failing_tags_are_dropped(self, cr):
        (good, failed, untested), sent = self.run(cr, {"t3", "t30"})
        assert good == [t for t in TAGS if t not in ("t3", "t30")]
        assert (failed, untested) == (2, 0)
        assert sent <= 25

    def test_stops_at_the_request_limit(self, cr):
        (good, failed, untested), sent = self.run(cr, set(TAGS), limit=10)
        assert sent == 10
        assert good == []
        assert failed + untested == 40

    def test_other_errors_are_raised(self, cr):
        def read(tags):
            raise httpx.ReadTimeout("slow")

        with pytest.raises(httpx.ReadTimeout):
            cr.readable_tags(TAGS, read, 5)


def test_same_result_compares_types(cr):
    assert cr.same_result([{"value": 1}], [{"value": 1}])
    assert not cr.same_result([{"value": 1}], [{"value": 1.0}])
    assert not cr.same_result([{"value": 1}], [])
    df = pd.DataFrame({"A": [1.0, float("nan")]})
    assert cr.same_result(df, df.copy())
    assert not cr.same_result(df, df.astype(object))


# --- The section against a mocked server


class Server:
    def __init__(self) -> None:
        self.values = {
            "ANALOG1.PV": ["  1.5", ">>>>>>", "007"],
            "ANALOG2.PV": ["Bad SECRETVALUE", "<<<<", "2"],
            "TEXT1.PHASE": ["01", "RUN", ""],
            "DISC1.ST": ["2", "2", "2"],
            "OTHER1": ["1", "2", "3"],
        }
        self.reject: httpx.Response | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            tags = [{"t": name} for name in self.values]
            return httpx.Response(200, json={"data": {"tags": tags}})
        query = request.content.decode()
        asked = {name.upper() for name in re.findall(r"'([^']*)'", query.split("where")[-1])}
        names = [name for name in self.values if name in asked]
        if "definition" in query:
            if self.reject is not None:
                return self.reject
            rows = [
                {"name": n.lower(), "DEFINITION": DEFINITIONS.get(re.split(r"\d", n)[0], "MyDef")}
                for n in names
            ]
        elif "all_records" in query:
            rows = [{"name": n, "name->ip_input_value": self.values[n][1]} for n in names]
        else:
            rows = [
                {"ts": f"2025-06-20T08:{i:02d}:00.000000Z", "name": n, "value": value}
                for n in names
                for i, value in enumerate(self.values[n])
            ]
        return httpx.Response(200, content=json.dumps(rows).encode())


@pytest.fixture
def run(cr, monkeypatch, capsys):
    settings = {
        "ASPEN_BASE_URL": BASE_URL,
        "ASPEN_USERNAME": "someuser",
        "ASPEN_PASSWORD": "s3cret-pw",
        "ASPEN_DATASOURCE": "PLANTDS",
        "ASPEN_TEST_TAGS": "analog1.pv",
        "ASPEN_SERVER_TIMEZONE": "Europe/Berlin",
        "ASPEN_VERIFY_SSL": "True",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    # The settings come from the environment, never from the .env of the project
    monkeypatch.setattr("live_checks.load_dotenv", lambda path: None)

    def start(server: Server, *extra: str) -> tuple[int, str]:
        with respx.mock:
            respx.route(host="aspen.local").mock(side_effect=server)
            arguments = ["--section", "types", *extra]
            code = cr.main(arguments)
        out = capsys.readouterr().out
        return code, out[out.index("[types]") :]

    return start


def assert_nothing_named(out: str) -> None:
    for text in (
        *("ANALOG1", "analog1", "TEXT1", "DISC1", "OTHER1"),
        *("SECRETVALUE", "someuser", "s3cret-pw", "PLANTDS", "aspen.local"),
    ):
        assert text not in out


def test_section_passes(run):
    code, out = run(Server(), "--log-level", "DEBUG")

    assert code == 0, out
    assert "2 analog, 1 text, 1 discrete, 1 other" in out
    assert "[INFO] RAW JSON: analog tags with other text: 1" in out
    assert "a run of > or < in the snapshot: 2" in out
    assert "leading zero (007), now a number: 1 of 2" in out
    assert out.count("same result with and without the cache") == 2
    assert_nothing_named(out)


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(
            200,
            json=[{"AtPD_ErrorCode": 1, "AtPD_ErrorString": "ANALOG1.PV at aspen.local denied"}],
        ),
        httpx.Response(500),
    ],
)
def test_rejected_definitions_fail_without_naming_anything(run, reply):
    server = Server()
    server.reject = reply

    code, out = run(server)

    assert code == 1
    assert "[FAIL] the server answers the definition request" in out
    assert out.count("[FAIL]") == 1
    assert_nothing_named(out)
    assert ("HTTP 500" in out) == (reply.status_code == 500)


@pytest.mark.parametrize(
    ("rows", "fields"),
    [
        ([{"name": "analog1.pv", "KIND": "SECRETVALUE"}] * 3, "3 rows with the fields KIND, name"),
        ([{"name": "analog1.pv", "DEFINITION": None}], "1 rows with the fields DEFINITION, name"),
        ([], "0 rows"),
    ],
)
def test_reply_without_definitions_shows_its_fields(run, rows, fields):
    server = Server()
    server.reject = httpx.Response(200, json=rows)

    code, out = run(server)

    assert code == 1
    line = next(line for line in out.splitlines() if "[FAIL]" in line)
    assert "0 with a definition" in line
    assert line.endswith(fields)
    assert_nothing_named(out)


def test_wrong_types_are_found(cr, run, monkeypatch):
    """Without the types, the values decide as they did before: the section must fail."""
    monkeypatch.setattr(
        cr.AspenClient, "_read_tag_types", lambda self, tags, identity, auth: ({}, True)
    )

    code, out = run(Server())

    assert code == 1
    assert "[FAIL] RAW JSON: values of discrete tags are text: 1 tags with values, 1 wrong" in out
    assert "[FAIL] RAW JSON: no analog value is a run of > or <" in out
    assert "[FAIL] definitions of all tags are read in one request: 0 requests" in out


def test_unexpected_errors_name_nothing(cr, run, monkeypatch):
    def failing(*args):
        raise RuntimeError("DISC1.ST at https://aspen.local/x")

    monkeypatch.setattr(cr, "check_read_types", failing)

    code, out = run(Server())

    assert code == 1
    assert "[FAIL] types stopped: RuntimeError" in out
    assert_nothing_named(out)
