"""Exercise pip's choice of trust roots against local HTTPS servers."""

from __future__ import annotations

import logging
import os
import re
import ssl
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from pip._vendor import certifi
from pip._vendor.requests import adapters

from pip._internal.cli.index_command import SessionCommandMixin, _load_system_roots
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


@pytest.fixture
def other_ca() -> bytes:
    # As in cert_factory, defer importing cryptography until the test runs.
    from tests.lib.certs import make_tls_cert, serialize_cert

    # Distinct subjects prevent OpenSSL from selecting the first of two
    # localhost issuers and masking an unintended fallback.
    cert, _ = make_tls_cert("other")
    return serialize_cert(cert)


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
def empty_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    if sys.platform in ("win32", "darwin"):
        pytest.skip("Truststore uses the native certificate store")

    from pip._vendor.truststore import _openssl

    paths = ssl.get_default_verify_paths()
    monkeypatch.delenv(paths.openssl_cafile_env, raising=False)
    monkeypatch.delenv(paths.openssl_capath_env, raising=False)
    root = tmp_path / "store"
    (root / "files").mkdir(parents=True)
    (root / "certs").mkdir()
    empty = paths._replace(
        cafile="",
        capath=str(root / "certs"),
        openssl_cafile=str(root / "files" / "cert.pem"),
        openssl_capath=str(root / "certs"),
    )

    # Isolate both Python's path discovery and the TLS library's independent
    # default loader from certificates installed on the test machine.
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: empty)
    monkeypatch.setattr(_openssl, "_CA_FILE_CANDIDATES", [str(root / "alternate.pem")])
    monkeypatch.setattr(ssl.SSLContext, "set_default_verify_paths", lambda ctx: None)
    return root


def test_empty_store_uses_certifi(
    empty_store: Path,
    bundled_server: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    (empty_store / "certs" / "README").touch()

    with caplog.at_level(logging.WARNING), build_session() as session:
        response = session.get(bundled_server)

    assert response.status_code == 200
    assert re.search(r"\bcertifi\b", caplog.text)


@pytest.mark.parametrize("location", ["files", "certs"])
def test_inaccessible_default_prevents_fallback(
    empty_store: Path,
    bundled_server: str,
    location: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    private = empty_store / location
    private.chmod(0)
    try:
        if os.access(private, os.X_OK):
            pytest.skip("This user can still search the directory")

        session = build_session()
    finally:
        # Truststore checks the directory again during the handshake. Allow
        # that lookup so a second permission error cannot mask a fallback.
        private.chmod(0o700)

    with session, pytest.raises(SSLVerificationError):
        session.get(bundled_server)

    assert any(
        record.levelno == logging.WARNING and str(private) in record.getMessage()
        for record in caplog.records
    )


def test_empty_default_file_prevents_fallback(
    empty_store: Path, bundled_server: str
) -> None:
    (empty_store / "files" / "cert.pem").touch()

    with build_session() as session, pytest.raises(SSLVerificationError):
        session.get(bundled_server)


def test_runtime_roots_do_not_extend_a_loaded_store(
    bundled_server: str, other_ca: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cadata=other_ca.decode("ascii"))

    assert _load_system_roots(ctx, None)

    with PipSession(ssl_context=ctx) as session, pytest.raises(SSLVerificationError):
        session.get(bundled_server)


def test_runtime_roots_reach_destination_and_proxy(
    bundled_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A bare context starts without roots. Only the runtime's default
    # loader can pick up the test CA from the environment.
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    proxy = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    assert _load_system_roots(ctx, proxy)

    with PipSession(ssl_context=ctx, proxy_verify=proxy) as session:
        assert session.get(bundled_server).status_code == 200
        response = session.get("http://example.org/", proxies={"http": bundled_server})

    assert response.status_code == 200


@pytest.mark.parametrize(
    "source", ["--cert", "PIP_CERT", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"]
)
@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
def test_empty_custom_ca_never_falls_back(
    empty_store: Path,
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

    assert not re.search(r"\bcertifi\b", caplog.text)


def test_truststore_finds_alternate_bundle(
    empty_store: Path, bundled_server: str, other_ca: bytes
) -> None:
    bundle = empty_store / "alternate.pem"
    bundle.write_bytes(other_ca)

    with build_session() as session, pytest.raises(SSLVerificationError):
        session.get(bundled_server)

    bundle.write_bytes(Path(certifi.where()).read_bytes())
    with build_session() as session:
        assert session.get(bundled_server).status_code == 200


@pytest.mark.parametrize(
    "entry", ["0123abcd.0", "0123ABCD.1", "0123abcd.10", "0123abcd.r0"]
)
def test_hashed_directory_prevents_fallback(
    empty_store: Path, bundled_server: str, entry: str
) -> None:
    (empty_store / "certs" / entry).touch()

    with build_session() as session, pytest.raises(SSLVerificationError):
        session.get(bundled_server)


@pytest.mark.parametrize("source", ["SSL_CERT_DIR", "SSL_CERT_FILE"])
def test_explicit_openssl_paths_prevent_fallback(
    source: str,
    empty_store: Path,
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
