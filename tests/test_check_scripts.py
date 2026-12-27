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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import check_aggregates
import check_read_speed
import check_release
import check_row_limits
import check_search_patterns
import httpx
import live_checks
import pandas as pd
import pytest
import respx
import smoke_test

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
def settings(monkeypatch, tmp_path):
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
        self.others: list[str] = []  # tags that are not in ASPEN_TEST_TAGS
        self.requests: list[httpx.Request] = []

    @property
    def tags(self) -> list[str]:
        return ["TAG_A", "TAG_B", *self.others]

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
                    for m in minutes
                )
            )
        if "from aggregates" in lower:
            return self.rows(
                *({"ts": "2025-06-20T08:00:00.000000Z", "name": tag, "avg": 1.5} for tag in named)
            )
        fields = {"d": "Tank level", "DEFINITION": "IP_AnalogDef", "name->ip_input_value": 1.5}
        return self.rows(*({"name": tag, **fields} for tag in named))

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

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.answer("POST " + body, b"[]")

    def do_GET(self) -> None:
        self.answer("GET", b'{"data": {"tags": []}}')

    def answer(self, request: str, reply: bytes) -> None:
        self.logins.append((request, self.headers["Authorization"]))
        self.send_response(200)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def loopback():
    LoopbackHandler.logins.clear()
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
    environment = {k: v for k, v in os.environ.items() if not k.startswith("ASPEN_")}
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

    loaded = []
    monkeypatch.setattr(live_checks, "load_dotenv", loaded.append)
    live_checks.load_env()
    assert len(loaded) == 1
    monkeypatch.setenv(live_checks.SETTINGS_COMPLETE, "1")
    live_checks.load_env()
    assert len(loaded) == 1


# --- What is printed


def run_all_scripts(tmp_path, monkeypatch) -> None:
    """Every script that uses the server, except the children of the release check."""
    # Without the handlers of pytest, the library prints its messages as in a real run
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    monkeypatch.setenv("ASPEN_LOG_LEVEL", "DEBUG")
    env_file = tmp_path / "private_folder.env"
    env_file.write_text("")
    check_release.main(["--env-file", str(env_file), "--days", "0.1", "--many-tags", "3"])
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
def test_no_secret_is_printed(server, secret_settings, monkeypatch, tmp_path, capfd, reply):
    monkeypatch.setattr(smoke_test.httpx, "HTTPTransport", lambda verify: Forward(server))
    page = "<html>Welcome Jane at PLANTHOST, svc_user</html>"
    message = {"es": "Failed to connect to Planthost for svc_user"}
    server.reply = {
        "data": None,
        "error": lambda: httpx.Response(200, json={"data": [{"r": "E", "er": 1, **message}]}),
        "page": lambda: httpx.Response(200, text=page),
        "refused": lambda: httpx.Response(403, text=page),
    }[reply]
    run_all_scripts(tmp_path, monkeypatch)
    out = "".join(capfd.readouterr())
    assert "aspen.local" in out
    assert "aspy21.client - INFO - Initialized AspenClient for <url>" in out
    for hidden in (*secret_settings, "Jane", "PLANTHOST", str(tmp_path), str(Path.home())):
        assert hidden.lower() not in out.lower(), hidden


def test_tags_found_by_a_search_are_not_named(server, monkeypatch, tmp_path, capfd):
    server.others = ["TAG_FOREIGN1", "TAG_FOREIGN2"]
    monkeypatch.setattr(smoke_test.httpx, "HTTPTransport", lambda verify: Forward(server))
    monkeypatch.setattr(smoke_test, "retry_unreachable", lambda ctx: "not tried")
    run_all_scripts(tmp_path, monkeypatch)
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


def test_release_check_starts_no_other_script_after_a_refused_login(
    server, monkeypatch, tmp_path, capsys
):
    server.reply = lambda: httpx.Response(401)
    monkeypatch.setattr(check_release, "run_existing", lambda r: pytest.fail("started"))
    code = check_release.main(["--env-file", str(tmp_path / "none.env"), "--run-existing"])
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


def example_function(name: str):
    """verify_ssl_setting() of an example, which cannot be imported without running it."""
    source = (SCRIPTS.parent / "examples" / name).read_text(encoding="utf-8")
    tree = ast.parse(source)
    tree.body = [n for n in tree.body if getattr(n, "name", "") == "verify_ssl_setting"]
    scope = {"os": os, "sys": sys}
    exec(compile(tree, name, "exec"), scope)  # noqa: S102
    return scope["verify_ssl_setting"]


@pytest.mark.parametrize("example", ["basic_usage.py", "multi_tag_merge.py"])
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
def test_checks_over_a_clock_change_at_midnight(server, monkeypatch, tz, tmp_path, capsys):
    monkeypatch.setenv("ASPEN_SERVER_TIMEZONE", tz)
    check_aggregates.main(["--limit", "1"])
    check_release.main(["--env-file", str(tmp_path / "none.env"), "--section", "timezones"])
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


def test_an_http_error_is_an_answer_to_the_browse_probe(server, tmp_path, capsys):
    server.unknown_datasource = httpx.Response(500, text="<html>")
    check_release.main(["--env-file", str(tmp_path / "none.env"), "--section", "errors"])
    out = capsys.readouterr().out
    assert "[INFO] raw Browse error response: HTTP 500: not JSON, 6 characters" in out
