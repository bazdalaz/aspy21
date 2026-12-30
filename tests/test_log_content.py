"""What log messages and errors must not hold: extra lines, keys, pages and process values."""

from __future__ import annotations

import logging

import httpx
import pytest

from aspy21 import AspenClient, IncludeFields, ReaderType
from aspy21.log_text import get_logger, shorten
from aspy21.retry import send

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
SPAN = {"start": "2025-01-01 00:00:00", "end": "2025-01-01 01:00:00"}
RAW = {**SPAN, "read_type": ReaderType.RAW}
BREAK = "T1\r\n2025-01-01 - aspy21 - CRITICAL - forged\x1b[31m\u2028x"
KEY = "k3y-v4lue"
TICKET = "t1cket-v4lue"
PAGE = "<html>page of the proxy</html>"

FAILURES = [
    pytest.param(httpx.Response(403, text=PAGE), "HTTP 403", id="status"),
    pytest.param(
        httpx.Response(302, headers={"location": f"https://u:p4ss@login/x?ticket={TICKET}#{KEY}"}),
        "HTTP 302",
        id="redirect",
    ),
    pytest.param(httpx.Response(200, text=PAGE), "AspenSqlError", id="page"),
    pytest.param(
        httpx.Response(200, json=[{"AtPD_ErrorCode": 1, "AtPD_ErrorString": "secret host"}]),
        "AspenSqlError",
        id="server-error",
    ),
]
SECRETS = (KEY, TICKET, PAGE, "p4ss", "secret host", "https://")


@pytest.fixture
def client():
    with httpx.Client(params={"apikey": KEY}) as http:
        yield AspenClient(BASE_URL, datasource="IP21", http_client=http)


def rows(name: str, values: list[str]) -> list[dict]:
    return [
        {"ts": f"2025-01-01T00:{i:02d}:00Z", "name": name, "value": value}
        for i, value in enumerate(values)
    ]


def warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


@pytest.mark.parametrize(("failure", "reason"), FAILURES)
def test_descriptions_unavailable(mock_api, client, caplog, failure, reason):
    tags = httpx.Response(200, json={"data": {"tags": [{"t": "T1"}]}})
    mock_api.get(url__startswith=f"{BASE_URL}/Browse").mock(return_value=tags)
    mock_api.post(url__startswith=f"{BASE_URL}/SQL").mock(return_value=failure)
    assert client.search("T*", include=IncludeFields.DESCRIPTION) == [
        {"name": "T1", "description": ""}
    ]
    assert warnings(caplog) == [f"Tag descriptions unavailable: {reason}"]


@pytest.mark.parametrize(("failure", "reason"), FAILURES)
def test_definitions_unavailable(mock_api, client, caplog, failure, reason):
    data = httpx.Response(200, json=rows("T1", ["1"]))
    mock_api.post(url__startswith=f"{BASE_URL}/SQL").mock(side_effect=[data, failure])
    assert client.read(["T1"], **RAW)[0]["value"] == 1
    assert warnings(caplog) == [
        f"Tag definitions unavailable, types of tags are decided from their values: {reason}"
    ]


@pytest.mark.parametrize("failure", [FAILURES[0].values[0], FAILURES[1].values[0]])
def test_error_has_no_query(mock_api, client, caplog, failure):
    """The caller gets the text of httpx with the URLs, but without what can be secret in them."""
    caplog.set_level(logging.DEBUG, logger="aspy21")
    mock_api.route(url__startswith=BASE_URL).mock(return_value=failure)
    for call in (lambda: client.search("T*"), lambda: client.read(["T1"])):
        with pytest.raises(httpx.HTTPStatusError) as caught:
            call()
        text = str(caught.value)
        assert str(failure.status_code) in text
        assert BASE_URL in text
        assert "?apikey" not in text
        assert not any(secret in text for secret in (KEY, TICKET, "p4ss"))
        assert caught.value.response.status_code == failure.status_code
    messages = [r.getMessage() for r in caplog.records if r.name.startswith("aspy21")]
    assert messages and not any(s in m for s in (KEY, TICKET, "p4ss") for m in messages)


@pytest.mark.parametrize("definition", ["IP_AnalogDef", "Other"])
def test_no_process_value_in_a_warning(mock_api, client, caplog, definition):
    data = httpx.Response(200, json=rows("T1", ["1"] * 19 + ["V4LUE"]))
    types = httpx.Response(200, json=[{"name": "T1", "DEFINITION": definition}])
    mock_api.post(url__startswith=f"{BASE_URL}/SQL").mock(side_effect=[data, types])
    client.read(["T1"], **RAW)
    (message,) = warnings(caplog)
    assert "19 of 20 values are numbers, but at least one is text that is not a " in message
    assert "V4LUE" not in message


def test_no_text_adds_a_line(mock_api, client, caplog):
    """Names, patterns, descriptions and errors with line breaks, at every level."""
    caplog.set_level(logging.DEBUG, logger="aspy21")
    entry = {"t": BREAK, "n": 5}
    browse = httpx.Response(200, json={"data": {"tags": [entry, {"t": BREAK + "]]>"}]}})
    mock_api.get(url__startswith=f"{BASE_URL}/Browse").mock(return_value=browse)
    data = httpx.Response(200, json=rows(BREAK, ["1"] * 19 + ["x\ny"]))
    error = httpx.Response(200, json=[{"AtPD_ErrorCode": 1, "AtPD_ErrorString": BREAK}])
    mock_api.post(url__startswith=f"{BASE_URL}/SQL").mock(side_effect=[data, error])
    result = client.search("T1\r\n*", limit=20, **RAW)
    assert len(result) == 20

    messages = [r.getMessage() for r in caplog.records if r.name.startswith("aspy21")]
    assert len(warnings(caplog)) == 5
    assert all(message.isprintable() for message in messages)
    assert any("T1\\r\\n2025" in message for message in warnings(caplog))


def test_long_text_is_cut(mock_api, client, caplog):
    caplog.set_level(logging.INFO, logger="aspy21")
    name = "N" * 5000 + "]]>"
    browse = httpx.Response(200, json={"data": {"tags": [{"t": name}]}})
    mock_api.get(url__startswith=f"{BASE_URL}/Browse").mock(return_value=browse)
    client.search("N" * 4000 + "*", **SPAN)
    messages = [r.getMessage() for r in caplog.records if r.name.startswith("aspy21")]
    assert any("N" * 256 + "... (5003 characters)" in message for message in messages)
    assert all(len(message) < 1000 for message in messages)


def test_shorten():
    assert shorten("N" * 256) == "N" * 256
    assert shorten("abcdef", 3) == "abc... (6 characters)"


def test_message_with_arguments_and_surrogate(caplog):
    logger = get_logger("aspy21.client")
    assert get_logger("aspy21.client").filters == logger.filters
    logger.warning("%s and %d", "a\nb\ud800", 5)
    assert caplog.messages == ["a\\nb\\ud800 and 5"]


REQUEST = f"{BASE_URL}/Browse?dataSource=D&apikey={KEY}"


@pytest.mark.parametrize(
    ("location", "shown"),
    [
        (f"{BASE_URL}/Browse?dataSource=D", f"{BASE_URL}/Browse"),
        (f"{BASE_URL}/Browse", f"{BASE_URL}/Browse"),
        (REQUEST, f"{BASE_URL}/Browse"),
        (f"{REQUEST}&ticket={TICKET}", f"{BASE_URL}/Browse"),
        (f"/login?ticket={TICKET}", "/login"),
        ("/ProcessData/AtProcessDataREST.dll/Browse?dataSource=D", None),
        (f"?dataSource=D&apikey={KEY}", ""),
        ("Browse", "Browse"),
        ("", None),
    ],
)
def test_error_text_of_a_redirect(mock_api, location, shown):
    """Either URL can be a part of the other."""
    mock_api.get(url__startswith=BASE_URL).mock(
        return_value=httpx.Response(302, headers={"location": location})
    )
    with httpx.Client() as http, pytest.raises(httpx.HTTPStatusError) as caught:
        send(http, "GET", REQUEST, retries=0, auth=httpx.Auth())
    text = str(caught.value)
    assert f"for url '{BASE_URL}/Browse'\n" in text
    assert not any(secret in text for secret in (KEY, TICKET, "dataSource"))
    if shown is not None:
        assert f"Redirect location: '{shown}'" in text
