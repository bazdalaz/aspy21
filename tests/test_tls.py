"""Certificate checks of real connections to servers on this machine.

A client created with an http:// base_url loads the certificates at its first https://
connection; its checks must be those of a client created with https://.
"""

from __future__ import annotations

import contextlib
import shutil
import socket
import ssl
import subprocess
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import certifi
import httpx
import pytest

from aspy21 import AspenClient
from aspy21.client import _default_ssl_context, _LazyContext

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")

CONFIG = """[req]
distinguished_name = name
x509_extensions = extensions
prompt = no
[name]
CN = {common_name}
[extensions]
basicConstraints = critical, CA:TRUE
keyUsage = critical, digitalSignature, keyCertSign
subjectKeyIdentifier = hash
"""


def make_certificate(folder: Path, name: str, common_name: str, extension: str = "") -> Path:
    """Create a certificate that signs itself, in one file with its key.

    Certificates need different common names: OpenSSL looks for the issuer by name.
    """
    config = folder / f"{name}.cnf"
    config.write_text(CONFIG.format(common_name=common_name) + extension)
    key, certificate = folder / f"{name}.key", folder / f"{name}.crt"
    command = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"]
    command += ["-config", str(config), "-keyout", str(key), "-out", str(certificate)]
    subprocess.run(command, check=True, capture_output=True)
    both = folder / f"{name}.pem"
    both.write_text(certificate.read_text() + key.read_text())
    return both


@pytest.fixture(scope="module")
def certificates(tmp_path_factory) -> dict[str, Path]:
    folder = tmp_path_factory.mktemp("certificates")
    return {
        "localhost": make_certificate(
            folder, "server", "Server for tests", "subjectAltName = DNS:localhost\n"
        ),
        "other host": make_certificate(
            folder, "other", "Other server for tests", "subjectAltName = DNS:other.local\n"
        ),
        "common name only": make_certificate(folder, "common", "localhost"),
    }


class BrowseHandler(BaseHTTPRequestHandler):
    """Finds one tag, whatever is searched."""

    def do_GET(self) -> None:
        self.server.requests.append(self.path)  # type: ignore[attr-defined]
        reply = b'{"data": {"tags": [{"t": "T1"}]}}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def do_CONNECT(self) -> None:
        """Pass everything on to the server asked for, as a proxy does."""
        self.server.requests.append(self.path)  # type: ignore[attr-defined]
        host, port = self.path.split(":")
        with socket.create_connection((host, int(port)), timeout=10) as target:
            self.send_response(200)
            self.end_headers()
            answers = threading.Thread(target=pump, args=(target, self.connection), daemon=True)
            answers.start()
            pump(self.connection, target)
            answers.join(10)
        self.close_connection = True

    def log_message(self, format: str, *args: object) -> None:
        pass


def pump(source: socket.socket, target: socket.socket) -> None:
    with contextlib.suppress(OSError):
        while data := source.recv(65536):
            target.sendall(data)
    with contextlib.suppress(OSError):
        target.shutdown(socket.SHUT_WR)


class QuietServer(ThreadingHTTPServer):
    """A server that expects clients to refuse its certificate."""

    daemon_threads = True

    def __init__(self, certificate: Path) -> None:
        super().__init__(("127.0.0.1", 0), BrowseHandler)
        self.requests: list[str] = []
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(certificate)

    def finish_request(self, request: Any, client_address: Any) -> None:
        # The handshake is made in the thread of the connection
        with contextlib.suppress(OSError):
            request.settimeout(10)
            with self.context.wrap_socket(request, server_side=True) as connection:
                super().finish_request(connection, client_address)


Serve = Callable[[Path], QuietServer]


@pytest.fixture
def serve() -> Iterator[Serve]:
    servers = []

    def start(certificate: Path) -> QuietServer:
        server = QuietServer(certificate)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture
def trust(monkeypatch):
    """Use the given certificate as the only trusted one."""

    def set_trusted(certificate: Path) -> None:
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate))

    _default_ssl_context.cache_clear()
    yield set_trusted
    _default_ssl_context.cache_clear()


def client_for(url: str, created_with: str) -> AspenClient:
    """Return a client for url, created with it or moved to it from an http:// base_url."""
    if created_with == "https":
        return AspenClient(url, datasource="IP21", retries=0, timeout=10)
    client = AspenClient("http://localhost:1/x", datasource="IP21", retries=0, timeout=10)
    assert _default_ssl_context.cache_info().currsize == 0
    client.base_url = url
    return client


@pytest.mark.parametrize("created_with", ["https", "http"])
def test_trusted_certificate_is_accepted(certificates, serve, trust, created_with):
    trust(certificates["localhost"])
    server = serve(certificates["localhost"])
    with client_for(f"https://localhost:{server.server_port}/x", created_with) as client:
        assert client.search("T1") == ["T1"]
    assert len(server.requests) == 1


@pytest.mark.parametrize("created_with", ["https", "http"])
@pytest.mark.parametrize(
    ("trusted", "served", "host", "reason"),
    [
        (None, "localhost", "localhost", "self-signed|self signed"),
        ("other host", "localhost", "localhost", "self-signed|self signed"),
        ("localhost", "localhost", "127.0.0.1", "IP address mismatch"),
        ("other host", "other host", "localhost", "Hostname mismatch"),
    ],
)
def test_other_certificates_are_refused(
    certificates, serve, trust, created_with, trusted, served, host, reason
):
    if trusted:
        trust(certificates[trusted])
    server = serve(certificates[served])
    with (
        client_for(f"https://{host}:{server.server_port}/x", created_with) as client,
        pytest.raises(httpx.ConnectError, match=reason),
    ):
        client.search("T1")
    assert server.requests == []


def test_common_name_counts_the_same_for_both(certificates, serve, trust):
    """Whether it may stand for a missing host name depends on httpx, not on the client."""
    trust(certificates["common name only"])
    server = serve(certificates["common name only"])
    accepted = []
    for created_with in ("http", "https"):
        with client_for(f"https://localhost:{server.server_port}/x", created_with) as client:
            try:
                accepted.append(client.search("T1") == ["T1"])
            except httpx.ConnectError as e:
                assert "Hostname mismatch" in str(e)
                accepted.append(False)
    assert accepted[0] == accepted[1]
    assert len(server.requests) == sum(accepted)


@pytest.mark.parametrize("created_with", ["https", "http"])
@pytest.mark.parametrize("trusted", [True, False])
def test_server_behind_an_https_proxy(
    certificates, serve, trust, monkeypatch, created_with, trusted
):
    """The connection to the server runs inside the one to the proxy, with the same checks."""
    server, proxy = serve(certificates["localhost"]), serve(certificates["localhost"])
    # httpx trusts proxies by the certificates of certifi
    monkeypatch.setattr(certifi, "where", lambda: str(certificates["localhost"]))
    monkeypatch.setenv("HTTPS_PROXY", f"https://localhost:{proxy.server_port}")
    trust(certificates["localhost" if trusted else "other host"])

    with client_for(f"https://localhost:{server.server_port}/x", created_with) as client:
        if trusted:
            assert client.search("T1") == ["T1"]
        else:
            with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
                client.search("T1")
    assert proxy.requests == [f"localhost:{server.server_port}"]
    assert len(server.requests) == (1 if trusted else 0)


def test_verify_ssl_false_accepts_any_certificate(certificates, serve):
    server = serve(certificates["other host"])
    url = f"https://localhost:{server.server_port}/x"
    with AspenClient(url, datasource="IP21", verify_ssl=False) as client:
        assert client.search("T1") == ["T1"]


def test_context_without_certificates_refuses_connections(certificates, serve):
    """Used directly, the context of an http:// client trusts no server."""
    server = serve(certificates["localhost"])
    context = _LazyContext(ssl.PROTOCOL_TLS_CLIENT)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    with (
        socket.create_connection(("localhost", server.server_port), timeout=10) as connection,
        pytest.raises(ssl.SSLCertVerificationError),
    ):
        ssl.SSLContext.wrap_socket(context, connection, server_hostname="localhost")
