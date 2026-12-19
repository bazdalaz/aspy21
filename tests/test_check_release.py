"""The release check script runs end to end against a mock server without crashing.

The mock cannot confirm how a real server behaves, so failed checks are allowed here;
an exception escaping main(), a leaked password or a missing summary are not.
"""

import importlib.util
import logging
import sys
from pathlib import Path

import httpx
import pytest
import respx

SCRIPT = Path(__file__).parent.parent / "scripts" / "check_release.py"
BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
PASSWORD = "s3cret-pw"


@pytest.fixture(scope="module")
def check_release():
    spec = importlib.util.spec_from_file_location("check_release", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_release"] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop("check_release", None)


@pytest.fixture(autouse=True)
def restore_logging():
    """main() calls configure_logging(); keep its level and handler out of other tests."""
    logger = logging.getLogger("aspy21")
    saved = (logger.handlers[:], logger.level, logger.propagate)
    yield
    logger.handlers, level, logger.propagate = saved
    logger.setLevel(level)


@pytest.fixture
def env(monkeypatch, tmp_path):
    settings = {
        "ASPEN_BASE_URL": BASE_URL,
        "ASPEN_USERNAME": "user",
        "ASPEN_PASSWORD": PASSWORD,
        "ASPEN_DATASOURCE": "IP21",
        "ASPEN_TEST_TAGS": "tag_a, tag_b",
        "ASPEN_SERVER_TIMEZONE": "Europe/Berlin",
        "ASPEN_VERIFY_SSL": "True",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    env_file = tmp_path / ".env"
    env_file.write_text("")
    return env_file


def sql_response(request: httpx.Request) -> httpx.Response:
    """A few RAW-shaped records for the two test tags, whatever the query."""
    records = [
        {"ts": f"2025-06-20T08:{minute:02d}:00.000000Z", "name": name, "value": float(minute)}
        for name in ("TAG_A", "TAG_B")
        for minute in range(0, 60, 10)
    ]
    return httpx.Response(200, json=records)


def browse_response(request: httpx.Request) -> httpx.Response:
    tags = [{"t": "TAG_A", "n": "Alpha temperature"}, {"t": "TAG_B", "n": "Beta flow"}]
    return httpx.Response(200, json={"data": {"tags": tags}})


@pytest.fixture
def mock_server():
    with respx.mock(assert_all_called=False) as router:
        router.post(f"{BASE_URL}/SQL").mock(side_effect=sql_response)
        router.get(url__startswith=f"{BASE_URL}/Browse").mock(side_effect=browse_response)
        yield router


def test_main_runs_every_section(check_release, env, mock_server, capsys):
    code = check_release.main(["--env-file", str(env), "--days", "0.1", "--many-tags", "2"])
    out = capsys.readouterr().out
    assert code in (0, 1)
    assert "=== Summary" in out
    assert "Result: " in out
    for section in check_release.SECTIONS:
        assert f"[{section}]" in out
        assert f"section {section} stopped" not in out
    assert PASSWORD not in out
    assert "aspen.local" in out  # the host is shown
    assert mock_server.calls.call_count > 0


def test_quick_and_section(check_release, env, mock_server, capsys):
    code = check_release.main(["--env-file", str(env), "--quick", "--section", "client"])
    out = capsys.readouterr().out
    assert code in (0, 1)
    assert "[client]" in out
    assert "[reads]" not in out


def test_unknown_section_is_an_argument_error(check_release, env):
    with pytest.raises(SystemExit):
        check_release.main(["--env-file", str(env), "--section", "nope"])


def test_missing_settings(check_release, monkeypatch, tmp_path, capsys):
    for name in ("ASPEN_BASE_URL", "ASPEN_DATASOURCE", "ASPEN_TEST_TAGS"):
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("")
    assert check_release.main(["--env-file", str(env_file)]) == 1
    assert "ERROR" in capsys.readouterr().out


def test_redact(check_release):
    report = check_release.Report(["pw1234", "user:pw1234"])
    assert report.redact("auth user:pw1234 and pw1234") == "auth *** and ***"


def test_credentials_in_base_url_are_decoded(check_release, env, monkeypatch):
    monkeypatch.setenv("ASPEN_BASE_URL", "https://us%40er:p%3Aw%25@aspen.local/ProcessData")
    monkeypatch.delenv("ASPEN_USERNAME")
    monkeypatch.delenv("ASPEN_PASSWORD")
    settings = check_release.load_settings(env)
    assert (settings.username, settings.password) == ("us@er", "p:w%")
    assert settings.base_url == "https://aspen.local/ProcessData"


def test_no_server_timezone_branch_does_not_crash(
    check_release, env, mock_server, monkeypatch, capsys
):
    monkeypatch.delenv("ASPEN_SERVER_TIMEZONE")
    check_release.main(["--env-file", str(env), "--section", "timezones"])
    out = capsys.readouterr().out
    assert "section timezones stopped" not in out
    assert "aware start/end in this machine's zone" in out


def test_aggregate_tag_is_the_first_one_with_values(check_release, env, mock_server, capsys):
    def only_tag_b(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        if "FROM aggregates" not in body:
            return sql_response(request)
        if "name = 'tag_b'" not in body:
            return httpx.Response(200, json=[])
        records = [
            {"ts": f"2025-06-20T08:{minute:02d}:00.000000Z", "name": "TAG_B", "avg": 1.0}
            for minute in range(0, 60, 10)
        ]
        return httpx.Response(200, json=records)

    mock_server.post(f"{BASE_URL}/SQL").mock(side_effect=only_tag_b)
    check_release.main(["--env-file", str(env), "--section", "reads"])
    assert "aggregate tag: tag_b" in capsys.readouterr().out.lower()


def test_aggregates_are_skipped_when_no_tag_returns_values(check_release, env, mock_server, capsys):
    mock_server.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=[]))
    check_release.main(["--env-file", str(env), "--section", "reads"])
    out = capsys.readouterr().out
    assert "aggregate tag: none" in out
    assert "no test tag returned AVG values" in out
    assert "section reads stopped" not in out


def test_range_ends_one_hour_before_the_servers_now(check_release, env, mock_server, capsys):
    check_release.main(["--env-file", str(env), "--section", "client"])
    out = capsys.readouterr().out
    assert "ends 1 h before the server's now" in out
    assert "Checkout: " in out or not check_release.git_revision()


def test_git_revision_without_git(check_release, monkeypatch):
    def no_git(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(check_release.subprocess, "run", no_git)
    assert check_release.git_revision() == ""
