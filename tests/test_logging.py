import logging

import httpx
import pytest
import respx

from aspy21 import AspenClient, configure_logging

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"


@pytest.fixture
def package_logger():
    """The aspy21 package logger, restored after the test.

    The root logger's handlers are restored too, for tests that call bare_root().
    """
    logger = logging.getLogger("aspy21")
    root = logging.getLogger()
    level, handlers, propagate = logger.level, logger.handlers[:], logger.propagate
    root_handlers = root.handlers[:]
    logger.handlers.clear()
    yield logger
    root.handlers[:] = root_handlers
    logger.handlers[:] = handlers
    logger.setLevel(level)
    logger.propagate = propagate


def bare_root() -> None:
    """Remove the root logger's handlers, as in a script that has not configured logging.

    Called inside the test: pytest adds its handlers to the root logger after fixtures
    are set up. The package_logger fixture restores them.
    """
    logging.getLogger().handlers.clear()


def test_configure_logging_with_level(package_logger):
    """Test configure_logging with explicit level."""
    bare_root()
    configure_logging("DEBUG")
    assert package_logger.level == logging.DEBUG
    assert len(package_logger.handlers) > 0


def test_configure_logging_from_env(package_logger, monkeypatch):
    """Test configure_logging reads from environment variable."""
    monkeypatch.setenv("ASPEN_LOG_LEVEL", "ERROR")
    configure_logging()
    assert package_logger.level == logging.ERROR


def test_configure_logging_default(package_logger, monkeypatch):
    """Test configure_logging uses WARNING as default."""
    monkeypatch.delenv("ASPEN_LOG_LEVEL", raising=False)
    configure_logging()
    assert package_logger.level == logging.WARNING


@pytest.mark.parametrize(
    ("level", "number"),
    [
        ("info", logging.INFO),
        ("Critical", logging.CRITICAL),
        ("WARN", logging.WARNING),
        ("FATAL", logging.CRITICAL),
        ("NOTSET", logging.NOTSET),
        (logging.DEBUG, logging.DEBUG),
        (15, 15),
        (0, 0),
    ],
)
def test_configure_logging_known_levels(package_logger, monkeypatch, level, number):
    monkeypatch.setenv("ASPEN_LOG_LEVEL", "ERROR")  # an argument wins, also 0
    configure_logging(level)
    assert package_logger.level == number


@pytest.mark.parametrize(
    "level", ["VERBOSE", "", "10", " INFO", "BASIC_FORMAT", True, 1.5, b"INFO"]
)
def test_configure_logging_unknown_level(package_logger, level):
    bare_root()
    package_logger.setLevel(logging.ERROR)
    with pytest.raises(ValueError, match="level must be DEBUG, INFO"):
        configure_logging(level)
    # Nothing was changed
    assert package_logger.level == logging.ERROR
    assert package_logger.handlers == []


@pytest.mark.parametrize("value", ["", "  "])
def test_empty_level_in_environment_counts_as_not_set(package_logger, monkeypatch, capsys, value):
    bare_root()
    monkeypatch.setenv("ASPEN_LOG_LEVEL", value)
    configure_logging()
    assert package_logger.level == logging.WARNING
    assert capsys.readouterr().err == ""


def test_unknown_level_in_environment_warns(package_logger, monkeypatch, capsys):
    """An environment variable must not stop an application."""
    bare_root()
    monkeypatch.setenv("ASPEN_LOG_LEVEL", "verbose")
    configure_logging()
    assert package_logger.level == logging.WARNING
    err = capsys.readouterr().err
    assert "WARNING - ASPEN_LOG_LEVEL='verbose' is not a known level; using WARNING" in err


def test_configure_logging_handler_format(package_logger):
    """Test that handler has correct format."""
    bare_root()
    configure_logging("INFO")

    assert len(package_logger.handlers) == 1
    handler = package_logger.handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    assert handler.formatter is not None
    # Type narrowing: formatter._fmt could be None, check it
    fmt = handler.formatter._fmt
    assert fmt is not None
    assert "%(asctime)s" in fmt
    assert "%(name)s" in fmt
    assert "%(levelname)s" in fmt


def test_configure_logging_twice_adds_one_handler(package_logger):
    bare_root()
    configure_logging("INFO")
    configure_logging("DEBUG")
    assert len(package_logger.handlers) == 1
    assert package_logger.level == logging.DEBUG


def test_root_configured_first_prints_once_through_root(package_logger, capsys):
    """basicConfig() then configure_logging(): no own handler, records reach root."""
    bare_root()
    root_handler = logging.StreamHandler()
    root_handler.setFormatter(logging.Formatter("ROOT %(message)s"))
    logging.getLogger().addHandler(root_handler)

    configure_logging("INFO")
    logging.getLogger("aspy21.client").info("once please")

    err = capsys.readouterr().err
    assert err.count("once please") == 1
    assert "ROOT once please" in err
    assert package_logger.handlers == []
    assert package_logger.propagate is True
    assert package_logger.level == logging.INFO


def test_root_configured_later_prints_twice(package_logger, capsys):
    """The documented remaining case: root handlers added after configure_logging()."""
    bare_root()
    configure_logging("INFO")
    root_handler = logging.StreamHandler()
    root_handler.setFormatter(logging.Formatter("ROOT %(message)s"))
    logging.getLogger().addHandler(root_handler)

    logging.getLogger("aspy21.client").info("twice")

    err = capsys.readouterr().err
    assert " - aspy21.client - INFO - twice" in err
    assert "ROOT twice" in err
    assert package_logger.propagate is True


def test_records_reach_root_handlers_after_configure_logging(package_logger):
    bare_root()
    configure_logging("INFO")
    records: list[logging.LogRecord] = []
    collector = logging.Handler()
    collector.emit = records.append  # type: ignore[method-assign]
    logging.getLogger().addHandler(collector)

    logging.getLogger("aspy21.client").warning("to root")

    assert [record.getMessage() for record in records] == ["to root"]


def test_existing_handler_keeps_propagation(package_logger):
    """A handler added by the application is left alone, and so is propagation."""
    own = logging.NullHandler()
    package_logger.addHandler(own)
    package_logger.propagate = True

    configure_logging("INFO")

    assert package_logger.handlers == [own]
    assert package_logger.propagate is True


@pytest.mark.parametrize(
    "module",
    ["aspy21.client", "aspy21.retry", "aspy21.cache", "aspy21.readers.snapshot_reader"],
)
@pytest.mark.usefixtures("package_logger")
def test_level_applies_to_every_module(module):
    configure_logging("DEBUG")
    assert logging.getLogger(module).getEffectiveLevel() == logging.DEBUG

    configure_logging("ERROR")
    assert not logging.getLogger(module).isEnabledFor(logging.WARNING)


@pytest.mark.usefixtures("package_logger")
def test_module_messages_use_configured_format(capsys):
    """Messages from modules other than the client are formatted, not bare."""
    bare_root()
    configure_logging("DEBUG")
    logging.getLogger("aspy21.readers.snapshot_reader").warning("no data")

    err = capsys.readouterr().err
    assert " - aspy21.readers.snapshot_reader - WARNING - no data" in err


@pytest.mark.usefixtures("package_logger", "definitions_known")
@respx.mock
def test_retry_warnings_follow_configured_level(capsys):
    """With level ERROR, retry warnings are not printed."""
    configure_logging("ERROR")
    respx.post(f"{BASE_URL}/SQL").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json=[])]
    )
    with AspenClient(BASE_URL, datasource="IP21") as client:
        client.read(["TAG1"])

    assert "Request failed" not in capsys.readouterr().err


@pytest.mark.usefixtures("package_logger", "definitions_known")
@respx.mock
def test_retry_warnings_shown_at_warning_level(capsys):
    bare_root()
    configure_logging("WARNING")
    respx.post(f"{BASE_URL}/SQL").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json=[])]
    )
    with AspenClient(BASE_URL, datasource="IP21") as client:
        client.read(["TAG1"])

    assert " - aspy21.retry - WARNING - Request failed (HTTP 503)" in capsys.readouterr().err


def test_config_log_for_own_http_client(caplog):
    with caplog.at_level(logging.DEBUG, logger="aspy21.client"):
        AspenClient(BASE_URL, datasource="IP21", timeout=12, verify_ssl=False).close()

    assert "Config: timeout=12s, verify_ssl=False, datasource=IP21, retries=2" in caplog.text


def test_config_log_for_provided_http_client(caplog):
    """The client's own timeout is logged; ignored timeout/verify_ssl arguments are not."""
    with httpx.Client(timeout=60) as http, caplog.at_level(logging.DEBUG, logger="aspy21.client"):
        AspenClient(BASE_URL, datasource="IP21", http_client=http, timeout=12, retries=0)

    assert "Config: provided http_client (timeout=60s), datasource=IP21, retries=0" in (caplog.text)
    assert "verify_ssl" not in caplog.text
    assert "timeout=12" not in caplog.text


@pytest.mark.parametrize(
    ("kwargs", "ignored"),
    [
        ({"auth": ("user", "pass")}, "auth"),
        ({"timeout": 12}, "timeout"),
        ({"verify_ssl": False}, "verify_ssl"),
        ({"auth": ("u", "p"), "timeout": 5, "verify_ssl": False}, "auth, timeout, verify_ssl"),
    ],
)
def test_warning_for_arguments_ignored_with_http_client(caplog, kwargs, ignored):
    with httpx.Client() as http, caplog.at_level(logging.WARNING, logger="aspy21.client"):
        AspenClient(BASE_URL, datasource="IP21", http_client=http, **kwargs)

    assert f"{ignored} not applied to the provided http_client" in caplog.text


def test_no_warning_for_http_client_alone(caplog):
    with httpx.Client() as http, caplog.at_level(logging.WARNING, logger="aspy21.client"):
        AspenClient(BASE_URL, datasource="IP21", http_client=http)

    assert "not applied" not in caplog.text


@respx.mock
@pytest.mark.parametrize(("tags", "logged"), [(["A"], False), (["A", "B"], True)])
def test_row_limit_logged_only_when_changed(caplog, tags, logged):
    # Previously logged "Adjusted max_rows from 100000 to 100000" for one tag
    respx.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=[]))
    with AspenClient(BASE_URL, datasource="IP21") as client, caplog.at_level(logging.DEBUG):
        client.read(tags, start="2025-01-01 00:00:00", end="2025-01-01 01:00:00", limit=10)

    assert ("Row limit for 2 tags: 20 (10 per tag)" in caplog.text) is logged


@respx.mock
@pytest.mark.parametrize("description", [None, "pump"], ids=["browse", "sql"])
def test_failed_search_not_logged_as_error(caplog, description):
    """The caller gets the exception; it is not also logged as an ERROR."""
    respx.get(f"{BASE_URL}/Browse").mock(return_value=httpx.Response(503))
    respx.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(503))
    with (
        AspenClient(BASE_URL, datasource="IP21", retries=0) as client,
        caplog.at_level(logging.DEBUG),
        pytest.raises(httpx.HTTPStatusError),
    ):
        client.search("T*", description=description)

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


class TestInitWarnings:
    SSL_WARNING = "SSL certificate verification is disabled"
    CLEAR_TEXT_WARNING = "Credentials are sent in clear text"

    def test_verify_ssl_false_warns(self, caplog):
        with caplog.at_level(logging.WARNING, logger="aspy21.client"):
            AspenClient(BASE_URL, datasource="IP21", verify_ssl=False).close()

        assert self.SSL_WARNING in caplog.text

    @pytest.mark.parametrize("url", ["http://aspen.local/x.dll", "HTTP://aspen.local/x.dll"])
    def test_auth_over_http_warns(self, caplog, url):
        with caplog.at_level(logging.WARNING, logger="aspy21.client"):
            AspenClient(url, datasource="IP21", auth=("user", "pass")).close()

        assert self.CLEAR_TEXT_WARNING in caplog.text
        assert "pass" not in caplog.text.replace(self.CLEAR_TEXT_WARNING, "")

    def test_base_url_credentials_over_http_warn(self, caplog):
        with caplog.at_level(logging.WARNING, logger="aspy21.client"):
            AspenClient("http://user:s3cret@aspen.local/x.dll", datasource="IP21").close()

        assert self.CLEAR_TEXT_WARNING in caplog.text
        assert "s3cret" not in caplog.text

    def test_base_url_credentials_for_provided_client_over_http_warn(self, caplog):
        """A provided client without auth sends the base_url credentials."""
        with httpx.Client() as http, caplog.at_level(logging.WARNING, logger="aspy21.client"):
            AspenClient("http://user:s3cret@aspen.local/x.dll", datasource="IP21", http_client=http)

        assert self.CLEAR_TEXT_WARNING in caplog.text
        assert "s3cret" not in caplog.text

    def test_provided_client_own_auth_over_http_warns(self, caplog):
        with (
            httpx.Client(auth=("other", "pw")) as http,
            caplog.at_level(logging.WARNING, logger="aspy21.client"),
        ):
            AspenClient("http://aspen.local/x.dll", datasource="IP21", http_client=http)

        assert self.CLEAR_TEXT_WARNING in caplog.text

    def test_provided_client_own_auth_over_https_no_warning(self, caplog):
        with (
            httpx.Client(auth=("other", "pw")) as http,
            caplog.at_level(logging.WARNING, logger="aspy21.client"),
        ):
            AspenClient(BASE_URL, datasource="IP21", http_client=http)

        assert self.CLEAR_TEXT_WARNING not in caplog.text

    def test_setter_to_http_warns_when_credentials_in_use(self, caplog):
        # https at creation, so no warning before the change
        with (
            AspenClient(BASE_URL, datasource="IP21", auth=("user", "pass")) as aspen,
            caplog.at_level(logging.WARNING, logger="aspy21.client"),
        ):
            aspen.base_url = "http://aspen.local/x.dll"

        assert self.CLEAR_TEXT_WARNING in caplog.text

    def test_setter_to_http_without_credentials_no_warning(self, caplog):
        # https at creation, so no warning before the change
        with (
            AspenClient(BASE_URL, datasource="IP21") as aspen,
            caplog.at_level(logging.WARNING, logger="aspy21.client"),
        ):
            aspen.base_url = "http://aspen.local/x.dll"

        assert self.CLEAR_TEXT_WARNING not in caplog.text

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"base_url": BASE_URL, "auth": ("user", "pass")},
            {"base_url": "https://user:pass@aspen.local/x.dll"},
            {"base_url": "http://aspen.local/x.dll"},
            {"base_url": BASE_URL, "verify_ssl": True},
        ],
    )
    def test_no_warning_for_safe_settings(self, caplog, kwargs):
        with caplog.at_level(logging.WARNING, logger="aspy21.client"):
            AspenClient(datasource="IP21", **kwargs).close()

        assert caplog.records == []

    def test_no_warning_with_provided_http_client(self, caplog):
        """With a provided client these arguments are not applied; that has its own warning."""
        with httpx.Client() as http, caplog.at_level(logging.WARNING, logger="aspy21.client"):
            AspenClient(
                "http://aspen.local/x.dll",
                datasource="IP21",
                http_client=http,
                auth=("user", "pass"),
                verify_ssl=False,
            )

        assert self.SSL_WARNING not in caplog.text
        assert self.CLEAR_TEXT_WARNING not in caplog.text
        assert "auth, verify_ssl not applied" in caplog.text
