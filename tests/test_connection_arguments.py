"""The connection settings of the client: what is accepted, and what the errors tell."""

from __future__ import annotations

import copy
import logging
import pickle
import ssl
import traceback
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

from aspy21 import AspenClient, OutputFormat, ReaderType

HOST = "aspen.local"
BASE_URL = f"https://{HOST}/ProcessData/AtProcessDataREST.dll"
PASSWORD = "S3cret"


def error_of(kind: type[Exception], call, *args: Any, **kwargs: Any) -> str:
    """Return the message of the error a call raises; no part of the password may be shown."""
    with pytest.raises(kind) as caught:
        call(*args, **kwargs)
    error = caught.value
    shown = "".join(traceback.format_exception(error))
    assert PASSWORD not in shown
    assert PASSWORD[:3] not in shown
    # Nor in an exception that a traceback hides but an error tracker may read
    assert error.__cause__ is None
    assert error.__context__ is None
    return str(error)


def test_settings_of_a_typical_caller(mock_api):
    """All settings given by keyword, with empty credentials and an integer timeout."""
    rows = [{"ts": "2025-01-01T00:00:00Z", "name": "T1", "value": 1.5}]
    mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(200, json=rows))
    mock_api.get(f"{BASE_URL}/Browse").mock(side_effect=httpx.ReadTimeout("slow"))

    with AspenClient(
        base_url=BASE_URL,
        auth=("", ""),
        timeout=60,
        datasource="IP21",
        cache=False,
        server_timezone="Europe/Berlin",
    ) as client:
        df = client.read(
            ["T1"],
            start="2025-01-01 00:00:00",
            end="2025-01-01 01:00:00",
            read_type=ReaderType.RAW,
            output=OutputFormat.DATAFRAME,
        )
        with pytest.raises(httpx.TimeoutException):
            client.search("T*")
        mock_api.post(f"{BASE_URL}/SQL").mock(return_value=httpx.Response(401))
        with pytest.raises(httpx.HTTPStatusError):
            client.read(["T1"])

    assert df["T1"].tolist() == [1.5]
    request = mock_api.calls[0].request
    assert request.headers["Authorization"] == "Basic Og=="
    assert request.extensions["timeout"]["read"] == 60


# --- base_url


@pytest.mark.parametrize(
    "url",
    [
        f"http://{HOST}/x.dll",
        f"HTTPS://{HOST}/x.dll",
        f"http://{HOST}:8080/x.dll",
        f"http://{HOST}",
        "http://127.0.0.1:1/x.dll",
        "http://[::1]/x.dll",
        "http://[::1]:8080/x.dll",
        # No credentials can be meant: no colon, or an IPv6 host
        f"http://{HOST}/site@plant/x.dll",
        "http://[::1]:8080/site@plant/x.dll",
        f"http://{HOST}:8080/site%40plant/x.dll",
    ],
)
def test_valid_base_url_is_kept(url):
    with AspenClient(url + "/", datasource="IP21") as client:
        assert client.base_url == url
        assert client.auth is None
        client.base_url = url
        assert client.base_url == url


@pytest.mark.parametrize(
    ("credentials", "expected"),
    [
        ("user:pass", ("user", "pass")),
        ("user:", ("user", "")),
        ("user", ("user", "")),
        ("us%20er:pa%20ss", ("us er", "pa ss")),
        ("user:a%2Fb%3Fc%23d%40e%3Af", ("user", "a/b?c#d@e:f")),
        ("user:p@ss", ("user", "p@ss")),
        ("DOMAIN%5Cuser:pass", ("DOMAIN\\user", "pass")),
    ],
)
@pytest.mark.parametrize("host", [HOST, f"{HOST}:8080", "[::1]:8080"])
def test_credentials_in_base_url_are_taken_out(credentials, expected, host):
    with AspenClient(f"http://{credentials}@{host}/x.dll", datasource="IP21") as client:
        assert client.auth == expected
        assert client.base_url == f"http://{host}/x.dll"


BAD_CREDENTIALS = [
    f"http://svc:1/{PASSWORD}@{HOST}/x.dll",
    f"http://svc:/{PASSWORD}@{HOST}/x.dll",
    f"http://svc:{PASSWORD}/x@{HOST}/x.dll",
    f"http://svc:1?{PASSWORD}@{HOST}/x.dll",
    f"http://svc:{PASSWORD}?x@{HOST}/x.dll",
    f"http://svc:1#{PASSWORD}@{HOST}/x.dll",
    f"http://svc:{PASSWORD}#x@{HOST}/x.dll",
    f"http://svc:x@y/{PASSWORD}@{HOST}/x.dll",
    f"http://DOMAIN/svc:{PASSWORD}@{HOST}/x.dll",
]
BAD_URLS = [
    f"svc:{PASSWORD}@{HOST}/x.dll",
    f"{HOST}/x.dll",
    f"https//svc:{PASSWORD}@{HOST}/x.dll",
    f"https:/svc:{PASSWORD}@{HOST}/x.dll",
    f" https://svc:{PASSWORD}@{HOST}/x.dll",
    f"'https://svc:{PASSWORD}@{HOST}/x.dll'",
    f"ftp://svc:{PASSWORD}@{HOST}/x.dll",
    f"https://svc:{PASSWORD}",
    f"https://svc:{PASSWORD}\n@{HOST}/x.dll",
    f"https://svc:{PASSWORD}\ud800@{HOST}/x.dll",
    "https://",
    "https:///x.dll",
    "",
]


@pytest.mark.parametrize("url", BAD_CREDENTIALS)
def test_credentials_that_are_not_encoded(url, caplog):
    with caplog.at_level(logging.DEBUG):
        message = error_of(ValueError, AspenClient, url, datasource="IP21")
        assert "Percent-encode" in message
        assert "auth" in message
        # Also when auth is given
        assert message == error_of(ValueError, AspenClient, url, auth=("user", "x"))
        with AspenClient(BASE_URL) as client:
            assert message == error_of(ValueError, setattr, client, "base_url", url)
            assert client.base_url == BASE_URL
    assert PASSWORD not in caplog.text


@pytest.mark.parametrize("url", BAD_URLS)
def test_base_url_without_scheme_or_host(url, caplog):
    with caplog.at_level(logging.DEBUG):
        message = error_of(ValueError, AspenClient, url, datasource="IP21")
        assert "https://server/ProcessData/AtProcessDataREST.dll" in message
        with AspenClient(BASE_URL) as client:
            assert message == error_of(ValueError, setattr, client, "base_url", url)
            assert client.base_url == BASE_URL
    assert PASSWORD not in caplog.text


@pytest.mark.parametrize(
    "url", [None, 5, f"https://svc:{PASSWORD}@{HOST}/".encode(), httpx.URL(BASE_URL)]
)
def test_base_url_that_is_not_text(url):
    message = error_of(ValueError, AspenClient, url, datasource="IP21")
    assert message == f"base_url must be a string, got {type(url).__name__}"
    with AspenClient(BASE_URL) as client:
        assert message == error_of(ValueError, setattr, client, "base_url", url)


# --- auth


@pytest.mark.parametrize(
    ("auth", "header"),
    [
        (None, None),
        (("", ""), "Basic Og=="),
        (("user", ""), "Basic dXNlcjo="),
        (("user", "pass"), "Basic dXNlcjpwYXNz"),
        ((b"user", b"pass"), "Basic dXNlcjpwYXNz"),
        (("user", b"pass"), "Basic dXNlcjpwYXNz"),
        (httpx.BasicAuth("user", "pass"), "Basic dXNlcjpwYXNz"),
    ],
)
def test_valid_auth_is_sent(mock_api, auth, header):
    mock_api.get(f"{BASE_URL}/Browse").mock(
        return_value=httpx.Response(200, json={"data": {"tags": [{"t": "T1"}]}})
    )
    with AspenClient(BASE_URL, auth=auth, datasource="IP21") as client:
        assert client.auth is auth
        assert client.search("T1") == ["T1"]
    assert mock_api.calls[0].request.headers.get("Authorization") == header


@pytest.mark.parametrize(
    ("auth", "got"),
    [
        (["svc", PASSWORD], "list"),
        (f"svc:{PASSWORD}", "str"),
        ({"svc": PASSWORD}, "dict"),
        ((PASSWORD,), "a tuple of (str)"),
        (("svc", PASSWORD, "x"), "a tuple of (str, str, str)"),
        ((PASSWORD, None), "a tuple of (str, NoneType)"),
        ((None, PASSWORD), "a tuple of (NoneType, str)"),
        ((), "a tuple of ()"),
        (("svc", 12345), "a tuple of (str, int)"),
        (False, "bool"),
        ("", "str"),
        (httpx.BasicAuth, "type"),
    ],
)
def test_auth_of_a_wrong_type(auth, got):
    message = error_of(TypeError, AspenClient, BASE_URL, auth=auth, datasource="IP21")
    assert message == (
        "auth must be None, a tuple of two strings (username, password) or an httpx.Auth "
        f"object, got {got}"
    )
    with httpx.Client() as http:
        assert message == error_of(TypeError, AspenClient, BASE_URL, auth=auth, http_client=http)


# --- verify_ssl


@pytest.mark.parametrize("value", [None, 0, 1, 1.0, []])
def test_verify_ssl_that_is_not_a_bool(value):
    message = error_of(TypeError, AspenClient, BASE_URL, verify_ssl=value, datasource="IP21")
    assert message == f"verify_ssl must be True or False, got {type(value).__name__}"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "false",
        f"/home/{PASSWORD}/ca.pem",
        Path(f"{PASSWORD}.pem"),
        ssl.create_default_context(),
    ],
)
def test_verify_ssl_with_a_certificate_points_to_http_client(value):
    message = error_of(TypeError, AspenClient, BASE_URL, verify_ssl=value, datasource="IP21")
    assert message.startswith(f"verify_ssl must be True or False, got {type(value).__name__}; ")
    assert "http_client=httpx.Client(verify=context)" in message
    with httpx.Client() as http:
        assert message == error_of(
            TypeError, AspenClient, BASE_URL, verify_ssl=value, http_client=http
        )


# --- Copies


@pytest.mark.parametrize("copy_client", [copy.copy, copy.deepcopy, pickle.dumps])
def test_client_cannot_be_copied(copy_client):
    with AspenClient(BASE_URL, auth=("svc", PASSWORD), datasource="IP21") as client:
        for value in (client, [client] if copy_client is copy.deepcopy else client):
            message = error_of(TypeError, copy_client, value)
            assert message == "AspenClient cannot be copied or pickled; create a new client"


class PlainSubclass(AspenClient):
    pass


class WithCopy(AspenClient):
    def __copy__(self) -> WithCopy:
        return WithCopy(self.base_url, datasource=self.datasource)


class WithReduce(AspenClient):
    def __reduce__(self) -> tuple:
        return WithReduce, (self.base_url,), {"_datasource": self.datasource}


class WithReduceEx(AspenClient):
    def __reduce_ex__(self, protocol: Any) -> tuple:
        return WithReduceEx, (self.base_url,), {"_datasource": self.datasource}


class WithState(AspenClient):
    """Leaves the HTTP client out of the state and makes a new one."""

    def __getstate__(self) -> dict:
        return {"base_url": self.base_url, "datasource": self.datasource}

    def __setstate__(self, state: dict) -> None:
        self.__init__(**state)  # type: ignore[misc]


class WithInheritedState(WithState):
    """Starts from the state of the base class."""

    def __getstate__(self) -> dict:
        state: Any = super(WithState, self).__getstate__()
        return {"base_url": state["_base_url"], "datasource": state["_datasource"]}


class WithSetState(AspenClient):
    """copy.copy() passes the whole state."""

    def __setstate__(self, state: dict) -> None:
        self.__init__(state["_base_url"], datasource=state["_datasource"])  # type: ignore[misc]


def through_pickle(client: AspenClient) -> AspenClient:
    return pickle.loads(pickle.dumps(client))


@pytest.mark.parametrize(
    ("kind", "copy_client"),
    [
        (WithCopy, copy.copy),
        (WithSetState, copy.copy),
        *(
            (kind, copy_client)
            for kind in (WithReduce, WithReduceEx, WithState, WithInheritedState)
            for copy_client in (copy.copy, copy.deepcopy, through_pickle)
        ),
    ],
)
def test_subclass_that_handles_copies(kind, copy_client):
    with kind(BASE_URL, datasource="IP21") as client, copy_client(client) as copied:
        assert type(copied) is kind
        assert (copied.base_url, copied.datasource) == (BASE_URL, "IP21")
        assert copied._client is not client._client
        copied.datasource = "OTHER"
        assert {reader.datasource for reader in client._readers} == {"IP21"}


@pytest.mark.parametrize(
    ("kind", "copy_client"),
    [(PlainSubclass, copy.copy), (PlainSubclass, copy.deepcopy), (WithCopy, copy.deepcopy)],
)
def test_subclass_that_does_not_handle_copies(kind, copy_client):
    with kind(BASE_URL, datasource="IP21") as client:
        message = error_of(TypeError, copy_client, client)
    assert message == f"{kind.__name__} cannot be copied or pickled; create a new client"


@pytest.mark.parametrize("value", [np.True_, np.False_])
def test_numpy_bool_as_verify_ssl(value, caplog):
    with (
        caplog.at_level(logging.WARNING),
        AspenClient(BASE_URL, verify_ssl=value) as client,
    ):
        assert client.verify_ssl is bool(value)
    assert ("verification is disabled" in caplog.text) == (not value)

    caplog.clear()
    with httpx.Client() as http:
        AspenClient(BASE_URL, verify_ssl=value, http_client=http)
    assert ("verify_ssl not applied" in caplog.text) == (not value)
