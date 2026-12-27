"""The live check scripts against a mock server: exit codes, settings and what they print."""

import logging
import re

import check_aggregates
import check_read_speed
import check_release
import check_row_limits
import check_search_patterns
import httpx
import live_checks
import pytest
import respx
import smoke_test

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
    for name in [name for name in live_checks.os.environ if name.startswith("ASPEN_")]:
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
        self.requests: list[httpx.Request] = []

    def browse(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        pattern = re.escape(request.url.params["tag"]).replace(r"\*", ".*").replace(r"\?", ".")
        tags = [t for t in ("TAG_A", "TAG_B") if re.fullmatch(pattern, t, re.IGNORECASE)]
        found = [] if self.empty else [{"t": tag} for tag in tags]
        return httpx.Response(200, json={"data": {"tags": found}})

    def sql(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.sql_status != 200:
            return httpx.Response(self.sql_status)
        query = request.content.decode()
        lower = query.lower()
        if self.empty:
            return httpx.Response(200, json=[])
        if "= 'O'Brien'" in query:
            return httpx.Response(200, json={"data": [{"r": "E", "er": 1, "es": "Bad query"}]})
        named = [t for t in ("TAG_A", "TAG_B") if f"'{t.lower()}'" in lower]
        if literal := re.search(r"Select name, '(.*)' q from", query):
            return self.rows({"name": named[0], "q": literal[1].replace("''", "'")})
        if "' or name like" in query and "'' or name like" not in query:
            return self.rows({"name": "OTHER_1"}, {"name": "OTHER_2"})
        if 'response="Original"' in query:  # descriptions by name, or a description search
            words = re.findall(r"ip_description like '%?(.*?)%?'", query)
            found = named if named else ["TAG_A", "TAG_B"]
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


def run_smoke(monkeypatch, error=None):
    """Run the smoke test with its checks replaced by one that passes and one with `error`."""

    def checks(ctx, client):
        return 2, 1 if error else 0

    monkeypatch.setattr(smoke_test, "run_checks", checks)
    monkeypatch.setattr(smoke_test, "timezone_diagnostics", lambda ctx, client: None)
    return smoke_test.main()


def test_smoke_exit_code(monkeypatch, capsys):
    assert run_smoke(monkeypatch) == 0
    assert run_smoke(monkeypatch, error=True) == 1
    assert "1/2 checks passed" in capsys.readouterr().out


def test_smoke_passes_against_a_good_server(server, monkeypatch, capsys):
    monkeypatch.setattr(smoke_test, "retry_unreachable", lambda ctx: "not tried")
    monkeypatch.setattr(smoke_test.httpx, "HTTPTransport", lambda verify: Forward(server))
    assert smoke_test.main() == 0, capsys.readouterr().out


def test_smoke_fails_when_nothing_came_back(server, monkeypatch, capsys):
    server.empty = True
    monkeypatch.setattr(smoke_test, "retry_unreachable", lambda ctx: "not tried")
    assert smoke_test.main() == 1
    out = capsys.readouterr().out
    assert "FAIL  snapshot read" in out
    assert "FAIL  history read (INT)" in out
    assert "FAIL  browse search" in out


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
