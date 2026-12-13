"""Exercise pip's choice of trust roots against local HTTPS servers."""

from __future__ import annotations

import logging
import ssl
import sys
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
        with build_session(
            "--client-cert", cert, "--use-deprecated=mixed-certs"
        ) as session:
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


@pytest.mark.parametrize("cached", [False, True])
def test_only_compatibility_modes_trust_bundled_root(
    bundled_server: str, cached: bool, tmp_path: Path
) -> None:
    args = ["--cache-dir", str(tmp_path)] if cached else ["--no-cache-dir"]
    for mode in ("legacy-certs", "mixed-certs"):
        with build_session(*args, f"--use-deprecated={mode}") as session:
            assert session.get(bundled_server).status_code == 200

    with build_session(*args) as session, pytest.raises(SSLVerificationError):
        session.get(bundled_server)


def test_https_proxy_uses_selected_roots_for_http(bundled_server: str) -> None:
    args = ["--proxy", bundled_server]
    with build_session(*args) as session, pytest.raises(ProxyConnectionError):
        session.get("http://example.org/")

    with build_session(*args, "--use-deprecated=mixed-certs") as session:
        assert session.get("http://example.org/").status_code == 200


@pytest.fixture
def empty_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    if sys.platform in ("win32", "darwin"):
        pytest.skip("Truststore uses the native certificate store")

    from pip._vendor.truststore import _openssl

    paths = ssl.get_default_verify_paths()
    monkeypatch.delenv(paths.openssl_cafile_env, raising=False)
    monkeypatch.delenv(paths.openssl_capath_env, raising=False)
    empty = paths._replace(cafile="", capath=str(tmp_path))
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: empty)
    monkeypatch.setattr(_openssl, "_CA_FILE_CANDIDATES", [])


def test_empty_store_uses_certifi(
    empty_store: None,
    bundled_server: str,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    (tmp_path / "README").touch()

    with caplog.at_level(logging.WARNING), build_session() as session:
        response = session.get(bundled_server)

    assert response.status_code == 200
    assert "certifi" in caplog.text


@pytest.mark.parametrize(
    "source", ["--cert", "PIP_CERT", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"]
)
@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
def test_empty_custom_ca_never_falls_back(
    empty_store: None,
    bundled_server: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source: str,
    directory: bool,
) -> None:
    path = tmp_path / "empty"
    if directory:
        path.mkdir()
    else:
        path.touch()

    args = []
    if source == "--cert":
        args = [source, str(path)]
    else:
        monkeypatch.setenv(source, str(path))

    with build_session(*args) as session, pytest.raises(SSLVerificationError):
        session.get(bundled_server)

    assert "certifi" not in caplog.text


def test_truststore_finds_alternate_bundle(
    empty_store: None,
    bundled_server: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pip._vendor.truststore import _openssl

    from tests.lib.certs import make_tls_cert, serialize_cert

    # A second localhost certificate could mask an unintended fallback
    # because OpenSSL may select the first issuer with the same name.
    other, _ = make_tls_cert("other")
    bundle = tmp_path / "system.pem"
    bundle.write_bytes(serialize_cert(other))

    monkeypatch.setattr(_openssl, "_CA_FILE_CANDIDATES", [str(bundle)])
    with build_session() as session, pytest.raises(SSLVerificationError):
        session.get(bundled_server)

    monkeypatch.setattr(_openssl, "_CA_FILE_CANDIDATES", [certifi.where()])
    with build_session() as session:
        assert session.get(bundled_server).status_code == 200


def test_hashed_directory_prevents_fallback(
    empty_store: None, bundled_server: str, tmp_path: Path
) -> None:
    # OpenSSL looks for the subject hash on demand, so a count of loaded
    # certificates can be zero even with a populated directory.
    (tmp_path / "0123abcd.0").touch()

    with build_session() as session, pytest.raises(SSLVerificationError):
        session.get(bundled_server)


@pytest.mark.parametrize("source", ["SSL_CERT_DIR", "SSL_CERT_FILE"])
def test_explicit_openssl_paths_prevent_fallback(
    source: str,
    empty_store: None,
    bundled_server: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    path = tmp_path
    if source == "SSL_CERT_FILE":
        path = tmp_path / "empty.pem"
        path.touch()
    monkeypatch.setenv(source, str(path))

    with build_session() as session, pytest.raises(SSLVerificationError):
        session.get(bundled_server)


def test_conflicting_certificate_modes() -> None:
    with pytest.raises(CommandError, match="legacy-certs.*mixed-certs"):
        build_session("--use-deprecated=legacy-certs", "--use-deprecated=mixed-certs")
