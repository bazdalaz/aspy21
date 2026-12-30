"""The live check scripts against a mock server: exit codes, settings and what they print."""

import ast
import base64
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import datetime
from functools import wraps
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pandas as pd
import pytest
import respx

from .conftest import reply_name

# Not part of the package; conftest.py puts their folder on the path
check_aggregates = import_module("check_aggregates")
check_read_speed = import_module("check_read_speed")
check_release = import_module("check_release")
check_row_limits = import_module("check_row_limits")
check_search_patterns = import_module("check_search_patterns")
live_checks = import_module("live_checks")
measure_server_limits = import_module("measure_server_limits")
smoke_test = import_module("smoke_test")

SCRIPTS = Path(__file__).parent.parent / "scripts"
BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SETTINGS = {
    "ASPEN_BASE_URL": BASE_URL,
    "ASPEN_USERNAME": "svc_user",
    "ASPEN_PASSWORD": "s3cret-pw",
    "ASPEN_DATASOURCE": "FAKEDS",
    "ASPEN_TEST_TAGS": "TAG_A, TAG_B",
    "ASPEN_SERVER_TIMEZONE": "Europe/Berlin",
    "ASPEN_VERIFY_SSL": "True",
}


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    """Made-up settings, and never the .env of the project."""
    for name in [name for name in os.environ if name.startswith("ASPEN_")]:
        monkeypatch.delenv(name)
    for name, value in SETTINGS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(live_checks, "load_dotenv", lambda path: None)
    logger = logging.getLogger("aspy21")
    saved = (logger.handlers[:], logger.level, logger.propagate)
    yield
    logger.handlers, level, logger.propagate = saved
    logger.setLevel(level)


class Server:
    """Answers like a small IP.21 server with two tags; `empty` leaves all data out."""

    def __init__(self) -> None:
        self.empty = False
        self.sql_status = 200
        self.reply = None  # answers every request when set
        self.unknown_datasource: httpx.Response | None = None  # answers Browse for another one
        self.names = ["TAG_A", "TAG_B"]
        self.without_history: set[str] = set()
        self.without_averages: set[str] = set()
        self.averages: Callable[[], httpx.Response] | None = None  # answers reads of averages
        self.others: list[str] = []  # tags that are not in ASPEN_TEST_TAGS
        self.requests: list[httpx.Request] = []

    @property
    def tags(self) -> list[str]:
        return [*self.names, *self.others]

    def browse(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.reply:
            return self.reply()
        if self.unknown_datasource and request.url.params["dataSource"] != "FAKEDS":
            return self.unknown_datasource
        pattern = re.escape(request.url.params["tag"]).replace(r"\*", ".*").replace(r"\?", ".")
        tags = [t for t in self.tags if re.fullmatch(pattern, t, re.IGNORECASE)]
        found = [] if self.empty else [{"t": tag} for tag in tags]
        return httpx.Response(200, json={"data": {"tags": found}})

    def sql(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.reply:
            return self.reply()
        if self.sql_status != 200:
            return httpx.Response(self.sql_status)
        query = request.content.decode()
        lower = query.lower()
        if self.empty:
            return httpx.Response(200, json=[])
        if "= 'O'Brien'" in query:
            return httpx.Response(200, json={"data": [{"r": "E", "er": 1, "es": "Bad query"}]})
        named = [t for t in self.tags if f"'{t.lower()}'" in lower]
        if literal := re.search(r"Select name, '(.*)' q from", query):
            return self.rows({"name": named[0], "q": literal[1].replace("''", "'")})
        if "' or name like" in query and "'' or name like" not in query:
            return self.rows({"name": "OTHER_1"}, {"name": "OTHER_2"})
        if 'response="Original"' in query:  # descriptions by name, or a description search
            words = re.findall(r"ip_description like '%?(.*?)%?'", query)
            found = named or self.tags
            return self.original(found if not words or words[0].lower() == "tank" else [])
        if "from history" in lower:
            minutes = range(0, 60, 10)
            return self.rows(
                *(
                    {"ts": f"2025-06-20T08:{m:02d}:00.000000Z", "name": tag, "value": float(m)}
                    for tag in named
                    if tag not in self.without_history
                    for m in minutes
                )
            )
        if "from aggregates" in lower:
            if self.averages:
                return self.averages()
            return self.rows(
                *(
                    {"ts": "2025-06-20T08:00:00.000000Z", "name": tag, "avg": 1.5}
                    for tag in named
                    if tag not in self.without_averages
                )
            )
        if " like " in lower:  # the tag that is found, not the pattern
            named = named[-1:]
        fields = {"d": "Tank level", "DEFINITION": "IP_AnalogDef", "name->ip_input_value": 1.5}
        return self.rows(*({"name": reply_name(tag, query), **fields} for tag in named))

    @staticmethod
    def rows(*records: dict) -> httpx.Response:
        return httpx.Response(200, json=list(records))

    @staticmethod
    def original(tags: list[str]) -> httpx.Response:
        rows = [{"fld": [{"i": 0, "v": tag}, {"i": 1, "v": "Tank level"}]} for tag in tags]
        cols = [{"i": 0, "n": "name"}, {"i": 1, "n": "d"}]
        return httpx.Response(200, json={"data": [{"r": "D", "cols": cols, "rows": rows}]})


@pytest.fixture
def server():
    server = Server()
    with respx.mock(assert_all_called=False) as router:
        router.post(f"{BASE_URL}/SQL").mock(side_effect=server.sql)
        router.get(url__startswith=f"{BASE_URL}/Browse").mock(side_effect=server.browse)
        yield server


class Forward(httpx.BaseTransport):
    """Stands in for the network behind the failing transport of the retry checks."""

    def __init__(self, server: Server) -> None:
        self.server = server

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        handler = self.server.sql if request.method == "POST" else self.server.browse
        return handler(request)


# --- Exit codes


def test_read_speed_passes_with_values(server, capsys):
    assert check_read_speed.main([]) == 0
    assert "All 5 checks passed" in capsys.readouterr().out


def test_read_speed_fails_when_nothing_came_back(server, capsys):
    server.empty = True
    assert check_read_speed.main([]) == 1
    out = capsys.readouterr().out
    assert "[FAIL] the server returned values" in out
    assert "[PASS]" not in out


def test_search_patterns_pass(server, capsys):
    assert check_search_patterns.main() == 0, capsys.readouterr().out


def test_search_patterns_fail_when_sql_fails(server, capsys):
    server.sql_status = 500
    # search() asks SQL for descriptions as well, and only warns when that fails
    assert check_search_patterns.main() == 1
    assert "[FAIL] SQL returns the tag" in capsys.readouterr().out


def test_search_patterns_fail_when_nothing_came_back(server, capsys):
    server.empty = True
    assert check_search_patterns.main() == 1
    assert "[PASS]" not in capsys.readouterr().out


def test_search_patterns_pass_with_a_long_name(server, monkeypatch, capsys):
    """The server cuts names to 24 characters unless the query sets a width."""
    server.names = ["UNIT_AREA_REACTOR_TEMPERATURE.PV"]
    monkeypatch.setenv("ASPEN_TEST_TAGS", server.names[0])
    assert check_search_patterns.main() == 0, capsys.readouterr().out
    assert "[PASS] LIKE ... ESCAPE finds the tag" in capsys.readouterr().out


@pytest.fixture
def smoke(server, monkeypatch, capsys):
    monkeypatch.setattr(smoke_test, "retry_unreachable", lambda ctx: "not tried")
    monkeypatch.setattr(smoke_test.httpx, "HTTPTransport", lambda verify: Forward(server))

    def run() -> tuple[int, str]:
        return smoke_test.main(), capsys.readouterr().out

    return run


@pytest.mark.parametrize("tag", ["TAG_A", "TAG_B"])
def test_smoke_reads_a_tag_that_has_data(server, smoke, tag):
    server.without_history = server.without_averages = {tag}
    code, out = smoke()
    assert code == 0, out
    assert "[PASS] history read (INT)" in out
    assert "[PASS] aggregate read (AVG, 10 min interval)" in out


def test_smoke_without_averages(server, smoke):
    server.without_averages = {"TAG_A", "TAG_B"}
    code, out = smoke()
    assert code == 0, out
    assert "[SKIP] aggregate read (AVG): no test tag returned AVG values" in out


def test_smoke_fails_when_averages_are_an_error(server, smoke):
    error = [{"AtPD_ErrorCode": 1, "AtPD_ErrorString": "Bad query"}]
    server.averages = lambda: httpx.Response(200, json=error)
    code, out = smoke()
    assert code == 1
    assert "[FAIL] aggregate read (AVG): AspenSqlError" in out


def test_smoke_fails_without_any_history(server, smoke):
    server.without_history = {"TAG_A", "TAG_B"}
    code, out = smoke()
    assert code == 1
    assert "[FAIL] history read (INT): no test tag has data" in out


def test_smoke_passes_against_a_good_server(server, monkeypatch, capsys):
    monkeypatch.setattr(smoke_test, "retry_unreachable", lambda ctx: "not tried")
    monkeypatch.setattr(smoke_test.httpx, "HTTPTransport", lambda verify: Forward(server))
    assert smoke_test.main() == 0, capsys.readouterr().out


def test_smoke_fails_when_nothing_came_back(server, monkeypatch, capsys):
    server.empty = True
    monkeypatch.setattr(smoke_test, "retry_unreachable", lambda ctx: "not tried")
    assert smoke_test.main() == 1
    out = capsys.readouterr().out
    assert "[FAIL] snapshot read" in out
    assert "[FAIL] history read (INT)" in out
    assert "[FAIL] browse search" in out


def test_row_limits_and_aggregates_fail_when_nothing_came_back(server):
    server.empty = True
    assert check_row_limits.main([]) == 1
    assert check_aggregates.main([]) == 1


@pytest.fixture
def row_limit_ranges(server, monkeypatch):
    """Tags with one value per 20 minutes; returns the time ranges read, in hours."""
    ranges: list[float] = []

    def counts(client, tags, span, limit=100_000, interval=None):
        start, end = map(datetime.fromisoformat, span)
        hours = (end - start).total_seconds() / 3600
        if hours not in ranges:
            ranges.append(hours)
        return {tag: min(int(hours * 3), limit) for tag in tags}

    monkeypatch.setattr(check_row_limits, "counts", counts)
    return ranges


@pytest.mark.parametrize(
    ("arguments", "ranges", "code"),
    [
        (["--limit", "2"], [1], 0),
        ([], [1, 6], 0),
        (["--limit", "20"], [1, 6, 24], 0),
        (["--limit", "100"], [1, 6, 24], 1),
        # A range that was asked for is not changed
        (["--hours", "2"], [2], 1),
        (["--hours", "1"], [1], 1),
        (["--hours", "5"], [5], 0),
    ],
)
def test_row_limits_look_for_enough_values(row_limit_ranges, capsys, arguments, ranges, code):
    assert check_row_limits.main(arguments) == code
    assert row_limit_ranges == ranges
    out = capsys.readouterr().out
    assert ("*** NOT CHECKED: 2 tags with more than" in out) == (code == 1)
    assert ("FAILED: nothing was checked" in out) == (code == 1)


def test_a_failed_script_fails_the_release_check(monkeypatch, capsys):
    def failing(command, **kwargs):
        return check_release.subprocess.CompletedProcess(command, 1, stdout="", stderr="")

    monkeypatch.setattr(check_release.subprocess, "run", failing)
    report = check_release.Report()
    check_release.run_existing(report)
    assert report.summary() == 1
    assert "Result: FAIL" in capsys.readouterr().out


@pytest.mark.parametrize(("passed", "failed", "code"), [(1, 0, 0), (1, 1, 1), (0, 0, 1)])
def test_a_run_without_any_check_fails(passed, failed, code, capsys):
    report, release = live_checks.Report(), check_release.Report()
    for r in (report, release):
        r.skip("something", "no data")
        for _ in range(passed):
            r.check("good", True)
        for _ in range(failed):
            r.check("bad", False)
    assert report.finish() == code
    assert release.summary() == code
    out = capsys.readouterr().out
    assert ("nothing was checked" in out) == (passed + failed == 0)


# --- Settings of the scripts that the release check runs


class LoopbackHandler(BaseHTTPRequestHandler):
    """An IP.21 server on this machine that knows no data and records every login."""

    logins: ClassVar[list[tuple[str, str | None]]] = []
    status: ClassVar[int] = 200

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.answer("POST " + body, b"[]")

    def do_GET(self) -> None:
        self.answer("GET", b'{"data": {"tags": []}}')

    def answer(self, request: str, reply: bytes) -> None:
        self.logins.append((request, self.headers["Authorization"]))
        self.send_response(self.status)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def loopback():
    LoopbackHandler.logins.clear()
    LoopbackHandler.status = 200
    server = ThreadingHTTPServer(("127.0.0.1", 0), LoopbackHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port
    server.shutdown()
    server.server_close()


def test_children_use_only_the_given_settings(loopback, tmp_path):
    """With --env-file, the default file is not read."""
    (tmp_path / "scripts").mkdir()
    for name in ("live_checks", "check_release", "measure_server_limits", "check_row_limits"):
        shutil.copy(SCRIPTS / f"{name}.py", tmp_path / "scripts")
    (tmp_path / ".env").write_text(
        "ASPEN_USERNAME=default_user\nASPEN_PASSWORD=default_pw\nASPEN_VERIFY_SSL=False\n"
    )
    other = tmp_path / "other.env"
    other.write_text(
        f"ASPEN_BASE_URL=http://127.0.0.1:{loopback}/ProcessData\n"
        "ASPEN_DATASOURCE=FAKEDS\nASPEN_TEST_TAGS=TAG_A\n"
    )
    # The file wins over the exported settings, and those it does not hold count as empty
    environment = {**os.environ, **SETTINGS, "ASPEN_BASE_URL": "http://127.0.0.1:1/exported"}
    script = tmp_path / "scripts" / "check_release.py"
    command = [sys.executable, str(script), "--env-file", str(other), "--section", "perf"]
    done = subprocess.run(
        [*command, "--run-existing"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert "scripts/check_row_limits.py exits with 0: exit 1" in done.stdout, done.stderr
    # Only the child asks for the status next to the values
    assert any("status" in request for request, _ in LoopbackHandler.logins)
    assert {login for _, login in LoopbackHandler.logins} == {None}


def test_child_environment(monkeypatch):
    monkeypatch.delenv("ASPEN_USERNAME")
    environment = live_checks.child_environment()
    assert environment["ASPEN_PASSWORD"] == SETTINGS["ASPEN_PASSWORD"]
    assert environment["ASPEN_USERNAME"] == environment["ASPEN_TIMEOUT"] == ""

    loaded: list[Path] = []
    monkeypatch.setattr(live_checks, "load_dotenv", loaded.append)
    live_checks.load_env()
    assert len(loaded) == 1
    monkeypatch.setenv(live_checks.SETTINGS_COMPLETE, "1")
    live_checks.load_env()
    assert len(loaded) == 1


def test_settings_file_wins_over_exported_settings(monkeypatch, tmp_path):
    monkeypatch.undo()
    for name, value in SETTINGS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ASPEN_LOG_LEVEL", "INFO")
    file = tmp_path / "other.env"
    file.write_text(
        "ASPEN_BASE_URL=http://127.0.0.1/x\nASPEN_DATASOURCE=OTHER\nASPEN_TEST_TAGS=T1\n"
    )
    settings = live_checks.load_settings(file)
    assert (settings.host, settings.datasource, settings.tags) == ("127.0.0.1", "OTHER", ["T1"])
    assert settings.auth is None
    assert settings.server_timezone is None
    assert os.environ["ASPEN_LOG_LEVEL"] == ""


def test_exported_settings_win_over_the_default_file(monkeypatch, tmp_path):
    monkeypatch.undo()
    for name, value in SETTINGS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(live_checks, "ROOT", tmp_path)
    monkeypatch.delenv("ASPEN_TIMEOUT", raising=False)
    (tmp_path / ".env").write_text("ASPEN_DATASOURCE=OTHER\nASPEN_TIMEOUT=7\n")
    settings = live_checks.load_settings()
    monkeypatch.setenv("ASPEN_TIMEOUT", "")  # load_dotenv() set it: undone after the test
    assert (settings.datasource, settings.timeout) == ("FAKEDS", 7)


def test_a_missing_settings_file_is_an_error(server, tmp_path, capsys):
    assert check_release.main(["--env-file", str(tmp_path / "none.env")]) == 1
    assert capsys.readouterr().out == "ERROR: no settings file none.env\n"
    assert not server.requests


@pytest.mark.parametrize(
    ("user", "password", "in_url", "auth"),
    [
        ("env", "pw_env", "url:pw_url", ("env", "pw_env")),
        ("env", "", "url:pw_url", ("url", "pw_url")),
        ("", "pw_env", "url:pw_url", ("url", "pw_url")),
        ("env", "", "url", None),
        ("", "pw_env", "url", None),
    ],
)
def test_user_and_password_are_of_one_login(monkeypatch, user, password, in_url, auth):
    monkeypatch.setenv("ASPEN_USERNAME", user)
    monkeypatch.setenv("ASPEN_PASSWORD", password)
    monkeypatch.setenv("ASPEN_BASE_URL", BASE_URL.replace("//", f"//{in_url}@"))
    settings = live_checks.load_settings()
    assert settings.auth == auth
    shown = live_checks.Report(settings).redact(f"{user} {password} {in_url}")
    assert "pw" not in shown and "url" not in shown and "env" not in shown


# --- What is printed


def run_all_scripts(monkeypatch) -> None:
    """Every script that uses the server, except the children of the release check."""
    # Without the handlers of pytest, the library prints its messages as in a real run
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    monkeypatch.setenv("ASPEN_LOG_LEVEL", "DEBUG")
    check_release.main(["--days", "0.1", "--many-tags", "3"])
    smoke_test.main()
    check_read_speed.main([])
    check_row_limits.main(["--limit", "2"])
    check_search_patterns.main()
    check_aggregates.main(["--round-tags", "3", "--batch-tags", "3"])


@pytest.fixture
def secret_settings(monkeypatch):
    """Two logins with special characters, one of them in the URL; returns what must not show."""
    login = r"DOM%5csvc_url:p%40ss!w%C3%B6rd"
    monkeypatch.setenv("ASPEN_BASE_URL", BASE_URL.replace("//", f"//{login}@"))
    monkeypatch.setenv("ASPEN_USERNAME", "svc_user@corp.example")
    monkeypatch.setenv("ASPEN_PASSWORD", "it's \\ secret")
    monkeypatch.setattr(smoke_test, "retry_unreachable", lambda ctx: "not tried")
    return ("svc_url", "svc_user", "corp.example", "ss!w", "secret", "FAKEDS", "AtProcessData")


@pytest.mark.parametrize("reply", ["data", "error", "page", "refused"])
def test_no_secret_is_printed(server, secret_settings, monkeypatch, capfd, reply):
    monkeypatch.setattr(smoke_test.httpx, "HTTPTransport", lambda verify: Forward(server))
    page = "<html>Welcome Jane at PLANTHOST, svc_user</html>"
    message = {"es": "Failed to connect to Planthost for svc_user"}
    server.reply = {
        "data": None,
        "error": lambda: httpx.Response(200, json={"data": [{"r": "E", "er": 1, **message}]}),
        "page": lambda: httpx.Response(200, text=page),
        "refused": lambda: httpx.Response(403, text=page),
    }[reply]
    run_all_scripts(monkeypatch)
    out = "".join(capfd.readouterr())
    assert "aspen.local" in out
    assert "aspy21.client - INFO - Initialized AspenClient for <url>" in out
    for hidden in (*secret_settings, "Jane", "PLANTHOST", str(Path.home())):
        assert hidden.lower() not in out.lower(), hidden


def test_tags_found_by_a_search_are_not_named(server, monkeypatch, capfd):
    server.others = ["TAG_FOREIGN1", "TAG_FOREIGN2"]
    monkeypatch.setattr(smoke_test.httpx, "HTTPTransport", lambda verify: Forward(server))
    monkeypatch.setattr(smoke_test, "retry_unreachable", lambda ctx: "not tried")
    run_all_scripts(monkeypatch)
    out = "".join(capfd.readouterr())
    assert "TAG_A" in out
    assert "found tag 1" in out
    assert "FOREIGN" not in out


@pytest.mark.parametrize(
    "spelling",
    [
        "p@ss!wörd'\\",
        "p%40ss!w%c3%b6rd'%5c",
        "p%40ss%21w%C3%B6rd%27%5C",
        r"p@ss!w\u00f6rd'\\",
        ascii("p@ss!wörd'\\"),
        "p@ss!wörd''\\",
        "p@ss!wörd&#x27;\\",
        "p@ss!wörd&#39;\\",
        r"p@ss!w\u00f6rd\u0027\\",
        r"p\u0040ss\u0021w\u00F6rd\u0027\u005c",
        repr(("svc", "p@ss!wörd'\\")),
        base64.b64encode("svc:p@ss!wörd'\\".encode()).decode(),
    ],
)
def test_every_spelling_of_the_password_is_hidden(monkeypatch, spelling):
    monkeypatch.setenv("ASPEN_USERNAME", "svc")
    monkeypatch.setenv("ASPEN_PASSWORD", "p@ss!wörd'\\")
    report = live_checks.Report(live_checks.load_settings())
    text = report.redact(f"before {spelling} after")
    assert "***" in text
    assert "ss" not in text and "rd" not in text and spelling not in text


def test_escaped_slash_and_ampersand_are_hidden():
    report = live_checks.Report(secrets=["a/b&c"])
    for spelling in (r"a\/b&c", r"a/b\u0026c", "a/b&amp;c", "a/b&#38;c", "a%2Fb%26c"):
        assert report.redact(f"x {spelling} y") == "x *** y", spelling


@pytest.mark.parametrize(
    "path",
    [
        r"C:\Users\Jane Doe\x.py",
        "C:/Users/Jane Doe/x.py",
        r"c:\Users/Jane Doe\x.py",
        r"C:\\Users\\Jane Doe\\x.py",
        "/c/Users/Jane Doe/x.py",
        "file:///C:/Users/Jane%20Doe/x.py",
    ],
)
def test_windows_folders_are_hidden(monkeypatch, path):
    monkeypatch.setattr(live_checks, "machine_paths", lambda: {r"C:\Users\Jane Doe": "~"})
    shown = live_checks.Report().redact(f"in {path}")
    assert "Jane" not in shown
    assert "~" in shown and "x.py" in shown


@pytest.mark.parametrize(
    ("message", "shown"),
    [
        (
            "Tag descriptions unavailable: AspenSqlError: SQL API error: no link to HOST9",
            "Tag descriptions unavailable: AspenSqlError ...",
        ),
        (
            (
                "Tag definitions unavailable, types of tags are decided from their values: "
                "SQL API error: no link\nto HOST9"
            ),
            "Tag definitions unavailable, types of tags are decided from their values: ...",
        ),
        ("Tag descriptions unavailable: HTTP 403", "Tag descriptions unavailable: HTTP 403"),
        (
            "Tag definitions unavailable, types are unknown: AspenSqlError",
            "Tag definitions unavailable, types are unknown: AspenSqlError",
        ),
        ("x SQL API error: HOST9", "x SQL API error: ..."),
        ("x Browse API error: HOST9", "x Browse API error: ..."),
        (
            (
                "T1: returned as text: 9 of 10 values are numbers, but 'HOST9 is not a x' "
                "is not a plain decimal of at most 15 significant digits"
            ),
            (
                "T1: returned as text: 9 of 10 values are numbers, but one is not a plain decimal "
                "of at most 15 significant digits"
            ),
        ),
        (
            "T1: returned as text: 9 of 10 values are numbers, but 'HOST9' is not a number",
            "T1: returned as text: 9 of 10 values are numbers, but one is not a number",
        ),
    ],
)
def test_library_messages_show_no_text_of_the_server(message, shown):
    formatter = live_checks.RedactingFormatter(None, live_checks.Report().redact)
    record = logging.LogRecord("aspy21", logging.WARNING, "", 0, message, None, None)
    assert formatter.format(record) == shown


def test_rows_are_shown_without_errors_and_secrets():
    redact = live_checks.Report(secrets=["s3cret-pw"]).redact
    show = smoke_test.rows_or_outline
    assert show('[{"name": "TAG_A", "ts": "t"}]', redact) == '[{"name": "TAG_A", "ts": "t"}]'
    for length in range(380, 400):  # the secret is where the text is cut
        assert "s3" not in show(f'[{{"name": "{"x" * length} s3cret-pw"}}]', redact)
    with pytest.raises(smoke_test.AspenSqlError):
        show('[{"AtPD_ErrorCode": 1, "AtPD_ErrorString": "no link to HOST9"}]', redact)
    assert show('[{"name": "HOST9"', redact) == "not JSON, 17 characters"


def test_hybrid_search_names_no_found_tag(server, monkeypatch, capfd):
    """The library warns about found tags that have no data."""
    warn = logging.getLogger("aspy21").warning
    original = live_checks.AspenClient.search

    @wraps(original)  # the script looks for max_tags in the signature
    def search(self, *args, **kwargs):
        if kwargs.get("max_tags") == 50:
            warn("No data in SQL response for tag TAG_FOREIGN9")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(live_checks.AspenClient, "search", search)
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    check_release.main(["--section", "search", "--log-level", "WARNING"])
    out = "".join(capfd.readouterr())
    assert "[PASS] hybrid search reads the tag" in out
    assert "FOREIGN9" not in out


def test_a_client_that_cannot_be_made_gives_no_traceback(server, monkeypatch, capfd):
    def broken(*args, **kwargs):
        raise FileNotFoundError(f"{Path.home()}/ca.pem")

    monkeypatch.setattr(httpx, "Client", broken)
    monkeypatch.setattr(sys, "argv", ["measure_server_limits.py"])
    assert check_release.main(["--section", "client"]) == 1
    assert measure_server_limits.main() == 1
    out = "".join(capfd.readouterr())
    assert "[FAIL] the script ran to its end: FileNotFoundError" in out
    assert "ERROR: the connection cannot be set up: FileNotFoundError" in out
    assert "Traceback" not in out and "ca.pem" not in out


def run_example(name: str, folder: Path, port: int) -> subprocess.CompletedProcess[str]:
    """Run an example against the loopback server."""
    (folder / "examples").mkdir()  # the examples read .env from the folder above
    script = shutil.copy(SCRIPTS.parent / "examples" / name, folder / "examples")
    environment = {**os.environ, "ASPEN_BASE_URL": f"http://127.0.0.1:{port}/PrivatePath"}
    return subprocess.run(
        [sys.executable, script],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("name", ["basic_usage.py", "search_and_read.py", "multi_tag_merge.py"])
def test_examples_show_no_url_after_an_error(loopback, tmp_path, name):
    LoopbackHandler.status = 404
    done = run_example(name, tmp_path, loopback)
    out = done.stdout + done.stderr
    assert done.returncode == 1, out
    assert "HTTPStatusError: HTTP 404" in out
    for hidden in ("PrivatePath", "FAKEDS", "Traceback", "svc_user"):
        assert hidden not in out


def test_an_example_without_data_reports_no_success(loopback, tmp_path):
    done = run_example("basic_usage.py", tmp_path, loopback)
    assert done.returncode == 0, done.stderr
    assert "returned no values" in done.stdout
    assert "SUCCESS" not in done.stdout


def test_the_cache_example_shows_what_the_cache_does(loopback, tmp_path):
    done = run_example("caching_example.py", tmp_path, loopback)
    out = done.stdout + done.stderr
    assert done.returncode == 0, out
    assert "Cache miss: read" in out


def test_the_merge_example_mocks_the_definitions(loopback, tmp_path, monkeypatch):
    monkeypatch.setenv("ASPEN_LOG_LEVEL", "WARNING")
    done = run_example("multi_tag_merge.py", tmp_path, loopback)
    offline = done.stdout[: done.stdout.index("=== Live")]
    assert offline.count("[PASS]") == 10
    assert "[FAIL]" not in offline
    assert "definition" not in done.stderr


def test_connection_secrets(monkeypatch):
    monkeypatch.setenv("ASPEN_BASE_URL", "http://u:p%40w@srv.example.com:80/x")
    monkeypatch.setenv("ASPEN_USERNAME", "DOM\\user")
    secrets = live_checks.connection_secrets(live_checks.load_settings())
    assert {"srv.example.com", "srv", "FAKEDS", "user", "DOM", "u", "p@w"} <= secrets
    assert "" not in secrets


@pytest.mark.parametrize(
    "url",
    [
        "svc:pw1234@aspen.local/x",
        "https://svc:pw/1234@aspen.local/x",
        "https://svc:12/pw34@aspen.local/x",
        "https://svc:pw#1234@aspen.local/x",
        "https://[pw1234",
    ],
)
def test_an_unusable_url_is_refused_without_repeating_it(monkeypatch, url, capsys):
    monkeypatch.setenv("ASPEN_BASE_URL", url)
    assert check_row_limits.main([]) == 1
    out = capsys.readouterr().out
    assert "ASPEN_BASE_URL is not a usable URL" in out
    assert "1234" not in out and "pw" not in out


def test_an_unexpected_error_ends_a_script_without_a_traceback(server, monkeypatch, capfd):
    def broken(*args, **kwargs):
        raise RuntimeError("for s3cret-pw")

    monkeypatch.setattr(check_row_limits, "counts", broken)
    assert check_row_limits.main([]) == 1
    out, err = capfd.readouterr()
    assert "[FAIL] the script ran to its end: RuntimeError: for *** at check_row_limits.py:" in out
    assert "Traceback" not in out + err


def test_paths_are_short():
    assert live_checks.short_path(live_checks.ROOT / "src" / "a.py") == "src/a.py"
    installed = Path("/home/jane/venv/lib/site-packages/aspy21/__init__.py")
    assert live_checks.short_path(installed) == ".../site-packages/aspy21/__init__.py"
    line = f'File "{Path.home() / "x" / "y.py"}", line 1, in {live_checks.ROOT / "z.py"}'
    shown = live_checks.Report().redact(line)
    assert str(Path.home()) not in shown
    assert "<project>" in shown


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ('[{"name": "FIC1", "value": 1.5}, {}]', "[{name: str, value: float}, ... 2 items]"),
        ("<html>Welcome Jane</html>", "not JSON, 25 characters"),
        ("", "empty"),
    ],
)
def test_outline_shows_no_content(text, shown):
    assert live_checks.outline(text) == shown


def test_output_is_ascii(capsys):
    live_checks.Report().info("level", "80 °C")
    assert capsys.readouterr().out == "  [INFO] level: 80 \\xb0C\n"


@pytest.mark.parametrize(
    ("value", "level"),
    [("", "ERROR"), (" ", "ERROR"), ("info", "INFO"), ("verbose", "WARNING")],
)
def test_log_level_of_a_script(server, monkeypatch, value, level):
    """An unknown level in the environment does not stop a script."""
    monkeypatch.setenv("ASPEN_LOG_LEVEL", value)
    assert check_read_speed.main([]) == 0
    assert logging.getLevelName(logging.getLogger("aspy21").level) == level


# --- Refused login


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize(
    "run",
    [
        smoke_test.main,
        check_search_patterns.main,
        lambda: check_read_speed.main([]),
        lambda: check_row_limits.main([]),
        lambda: check_aggregates.main([]),
    ],
)
def test_a_script_stops_at_the_first_refused_login(server, run, status, capsys):
    server.reply = lambda: httpx.Response(status)
    assert run() == live_checks.REFUSED
    assert len(server.requests) == 1
    out = capsys.readouterr().out
    assert f"[FAIL] login: the server refused the login or the access (HTTP {status})" in out


def test_release_check_starts_no_other_script_after_a_refused_login(server, monkeypatch, capsys):
    server.reply = lambda: httpx.Response(401)
    monkeypatch.setattr(check_release, "run_existing", lambda r: pytest.fail("started"))
    code = check_release.main(["--run-existing"])
    assert code == live_checks.REFUSED
    assert len(server.requests) == 1
    out = capsys.readouterr().out
    assert "[SKIP] existing check scripts: the server refused the login" in out
    assert "Result: FAIL" in out


def test_no_more_scripts_after_one_was_refused(monkeypatch, capsys):
    started = []

    def refused(command, **kwargs):
        started.append(command)
        code = live_checks.REFUSED
        return check_release.subprocess.CompletedProcess(command, code, stdout="", stderr="")

    monkeypatch.setattr(check_release.subprocess, "run", refused)
    report = check_release.Report()
    check_release.run_existing(report)
    assert len(started) == 1
    assert report.summary() == live_checks.REFUSED


def test_a_retry_check_stops_at_a_refused_login(server, monkeypatch):
    """The clients of these checks bring their own connection."""
    server.reply = lambda: httpx.Response(401)
    monkeypatch.setattr(smoke_test.httpx, "HTTPTransport", lambda verify: Forward(server))
    ctx = smoke_test.Smoke(live_checks.load_settings())
    with pytest.raises(live_checks.LoginRefused):
        smoke_test.retry_recovers(ctx, 1, "503", "read")


# --- ASPEN_VERIFY_SSL

ON = ["true", "True", " TRUE ", "1", "yes", "on", "", " "]
OFF = ["false", "False", " FALSE ", "0", "no", "Off"]


def example_function(name: str) -> Callable[[], bool]:
    """verify_ssl_setting() of an example, which cannot be imported without running it."""
    source = (SCRIPTS.parent / "examples" / name).read_text(encoding="utf-8")
    tree = ast.parse(source)
    tree.body = [n for n in tree.body if getattr(n, "name", "") == "verify_ssl_setting"]
    scope: dict[str, Any] = {"os": os, "sys": sys}
    exec(compile(tree, name, "exec"), scope)  # noqa: S102
    return scope["verify_ssl_setting"]


@pytest.mark.parametrize(
    "example", ["basic_usage.py", "caching_example.py", "multi_tag_merge.py", "search_and_read.py"]
)
def test_verify_ssl(monkeypatch, example):
    in_example = example_function(example)
    for value in ON + OFF:
        monkeypatch.setenv("ASPEN_VERIFY_SSL", value)
        assert live_checks.load_settings().verify_ssl is (value in ON), value
        assert in_example() is (value in ON), value
    monkeypatch.delenv("ASPEN_VERIFY_SSL")
    assert live_checks.load_settings().verify_ssl is True
    assert in_example() is True
    monkeypatch.setenv("ASPEN_VERIFY_SSL", "flase")
    assert "ASPEN_VERIFY_SSL" in live_checks.load_settings()
    with pytest.raises(SystemExit, match="ASPEN_VERIFY_SSL"):
        in_example()


@pytest.mark.parametrize(
    ("name", "value"), [("ASPEN_TIMEOUT", "soon"), ("ASPEN_SERVER_TIMEZONE", "Not/A_Zone")]
)
def test_unusable_settings_are_named(monkeypatch, name, value, capsys):
    monkeypatch.setenv(name, value)
    assert check_read_speed.main([]) == 1
    assert f"ERROR: {name} must be" in capsys.readouterr().out


def test_every_script_reads_the_shared_settings():
    """A script with its own reading of ASPEN_VERIFY_SSL could turn the check off by mistake."""
    users = [p for p in SCRIPTS.glob("*.py") if "ASPEN_" in p.read_text(encoding="utf-8")]
    assert len(users) == 8
    for path in users:
        source = path.read_text(encoding="utf-8")
        assert ('getenv("ASPEN_VERIFY_SSL")' in source) == (path.name == "live_checks.py")
        assert "load_settings(" in source


# --- Clock changes


@pytest.mark.parametrize(
    ("tz", "now", "start", "hours"),
    [
        ("Europe/Berlin", "2026-05-01", "2026-03-29 00:00:00+01:00", 23),
        ("Europe/Berlin", "2026-12-01", "2026-10-25 00:00:00+02:00", 25),
        ("Europe/Berlin", "2026-10-25 12:00", "2026-03-29 00:00:00+01:00", 23),  # not over yet
        ("America/Santiago", "2026-12-01", "2026-09-06 01:00:00-03:00", 23),  # no midnight
        ("America/Santiago", "2026-06-01", "2026-04-04 00:00:00-03:00", 25),
        ("Atlantic/Azores", "2026-12-01", "2026-10-25 00:00:00+00:00", 25),  # midnight twice
        ("America/Havana", "2024-12-01", "2024-11-03 00:00:00-04:00", 25),
        ("Australia/Lord_Howe", "2026-05-01", "2026-04-05 00:00:00+11:00", 24.5),
        ("Asia/Kolkata", "2026-05-01", None, None),
    ],
)
def test_last_dst_change(tz, now, start, hours):
    day = live_checks.last_dst_change(tz, now=pd.Timestamp(now, tz="UTC"))
    if start is None:
        assert day is None
        return
    assert str(day) == start
    next_date = day.tz_localize(None).normalize() + pd.Timedelta(days=1)
    assert live_checks.day_start(next_date, tz) - day == pd.Timedelta(hours=hours)


def test_last_dst_change_back(monkeypatch):
    now = pd.Timestamp("2026-05-01", tz="UTC")
    day = live_checks.last_dst_change("Europe/Berlin", fall_back=True, now=now)
    assert str(day) == "2025-10-26 00:00:00+02:00"


@pytest.mark.parametrize("tz", ["America/Santiago", "Atlantic/Azores"])
def test_checks_over_a_clock_change_at_midnight(server, monkeypatch, tz, capsys):
    monkeypatch.setenv("ASPEN_SERVER_TIMEZONE", tz)
    check_aggregates.main(["--limit", "1"])
    check_release.main(["--section", "timezones"])
    out = capsys.readouterr().out
    assert "the script ran to its end" not in out
    assert "Repeated-hour probe" in out
    assert out.count("[PASS] period sent is the wall-clock") == 3


# --- Requests


def test_requests_of_the_scripts_are_retried(server):
    replies = iter([httpx.Response(503), httpx.Response(200, text="[]")])
    server.reply = lambda: next(replies)
    with live_checks.load_settings().client() as client:
        assert live_checks.raw_sql(client, "Select name from all_records").text == "[]"
    assert len(server.requests) == 2
    assert all(request.headers["Authorization"] for request in server.requests)


def test_no_script_sends_requests_past_the_retries():
    for path in SCRIPTS.glob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert not re.search(r"_client\.(get|post|request|send|stream)\(", source), path.name


def test_an_http_error_is_an_answer_to_the_browse_probe(server, capsys):
    server.unknown_datasource = httpx.Response(500, text="<html>")
    check_release.main(["--section", "errors"])
    out = capsys.readouterr().out
    assert "[INFO] raw Browse error response: HTTP 500: not JSON, 6 characters" in out
