"""Exercise pip's choice of trust roots against local HTTPS servers."""

from __future__ import annotations

import ssl
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from pip._vendor import certifi
from pip._vendor.requests import adapters

from pip._internal.cli.index_command import SessionCommandMixin
from pip._internal.commands import create_command
from pip._internal.exceptions import (
    CommandError,
    ProxyConnectionError,
    SSLVerificationError,
)
from pip._internal.network.session import PipSession

from tests.lib.server import make_mock_server, server_running, text_html_response


def build_session(*args: str) -> PipSession:
    command = create_command("download")
    assert isinstance(command, SessionCommandMixin)
    options, _ = command.parse_args(["--retries", "0", *args])
    return command._build_session(options)


@pytest.fixture(autouse=True)
def certificate_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "PIP_CERT",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "PIP_PROXY",
        "PIP_NO_PROXY_ENV",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", "localhost")

    # Start with populated OpenSSL paths even on a minimal test image.
    # The server fixture will replace only pip's bundled roots.
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())


@pytest.fixture
def bundled_server(
    monkeypatch: pytest.MonkeyPatch, cert_factory: Callable[[], str]
) -> Iterator[str]:
    cert = cert_factory()

    # Requests saves the bundle path at import time. Both paths must point
    # at the same test root for this to catch an implicit second load.
    monkeypatch.setattr(certifi, "where", lambda: cert)
    monkeypatch.setattr(adapters, "DEFAULT_CA_BUNDLE_PATH", cert)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert)
    with make_mock_server(ssl_context=context) as server, server_running(server):
        server.mock.return_value = text_html_response("OK")
        yield f"https://localhost:{server.port}/"


@pytest.mark.parametrize("cached", [False, True])
def test_supplied_context_excludes_bundled_root(
    bundled_server: str, cached: bool, tmp_path: Path
) -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    cache = str(tmp_path) if cached else None

    with PipSession(ssl_context=context, cache=cache) as session:
        with pytest.raises(SSLVerificationError):
            session.get(bundled_server)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(certifi.where())
    with PipSession(ssl_context=context, cache=cache) as session:
        assert session.get(bundled_server).status_code == 200


def test_missing_client_cert(bundled_server: str, tmp_path: Path) -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    with PipSession(ssl_context=context) as session:
        with pytest.raises(OSError, match="missing.pem"):
            session.get(bundled_server, cert=str(tmp_path / "missing.pem"))


@pytest.mark.parametrize("source", ["--cert", "PIP_CERT"])
def test_pip_ca_takes_precedence(
    bundled_server: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str
) -> None:
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(tmp_path / "missing.pem"))
    args = []
    if source == "--cert":
        args = ["--cert", certifi.where()]
    else:
        monkeypatch.setenv(source, certifi.where())

    with build_session(*args) as session:
        assert session.get(bundled_server).status_code == 200


def test_custom_ca_replaces_system_roots(
    bundled_server: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())

    with build_session("--cert", str(tmp_path)) as session:
        with pytest.raises(SSLVerificationError):
            session.get(bundled_server)


def test_empty_cert_argument() -> None:
    with pytest.raises(CommandError, match="--cert"):
        build_session("--cert", "")


def test_https_proxy_uses_custom_ca_for_http(
    bundled_server: str, tmp_path: Path
) -> None:
    args = ["--proxy", bundled_server]
    with build_session(*args, "--cert", str(tmp_path)) as session:
        with pytest.raises(ProxyConnectionError):
            session.get("http://example.org/")

    with build_session(*args, "--cert", certifi.where()) as session:
        assert session.get("http://example.org/").status_code == 200


def test_client_certificate_stays_on_destination(bundled_server: str) -> None:
    cert = certifi.where()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert)
    context.load_verify_locations(cert)
    context.verify_mode = ssl.CERT_OPTIONAL
    with make_mock_server(ssl_context=context) as server, server_running(server):
        server.mock.return_value = text_html_response("OK")
        url = f"https://localhost:{server.port}/"
        with build_session("--client-cert", cert) as session:
            session.get(url)
            session.get("http://example.org/", proxies={"http": url})

    direct, forwarded = server.mock.call_args_list
    assert direct.args[0]["SSL_CLIENT_CERT"]
    assert "SSL_CLIENT_CERT" not in forwarded.args[0]


def test_certificate_mode_is_local_to_a_command() -> None:
    first, _ = create_command("download").parse_args(["--use-deprecated=legacy-certs"])
    second, _ = create_command("download").parse_args([])

    assert "legacy-certs" in first.deprecated_features_enabled
    assert "legacy-certs" not in second.deprecated_features_enabled
