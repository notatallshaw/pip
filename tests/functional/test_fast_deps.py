import fnmatch
import hashlib
import json
import os
import pathlib
import re
from collections.abc import Iterable
from itertools import repeat
from os.path import basename
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from pip._vendor.packaging.utils import canonicalize_name

from pip._internal.utils.misc import hash_file

from tests.lib import (
    PipTestEnvironment,
    TestData,
    TestPipResult,
    create_basic_wheel_for_package,
)
from tests.lib.resolver import source_restart_positions
from tests.lib.server import MockServer
from tests.lib.wheel import make_wheel

if TYPE_CHECKING:
    from _typeshed.wsgi import StartResponse, WSGIApplication, WSGIEnvironment


def pip(script: PipTestEnvironment, command: str, requirement: str) -> TestPipResult:
    return script.pip(
        command,
        "--prefer-binary",
        "--no-cache-dir",
        "--use-feature=fast-deps",
        requirement,
        allow_stderr_warning=True,
    )


def assert_installed(script: PipTestEnvironment, names: str) -> None:
    list_output = json.loads(script.pip("list", "--format=json").stdout)
    installed = {canonicalize_name(item["name"]) for item in list_output}
    assert installed.issuperset(map(canonicalize_name, names))


@pytest.mark.network
@pytest.mark.parametrize(
    "requirement, expected",
    [
        ("Paste==3.4.2", ("Paste", "six")),
        ("Paste[flup]==3.4.2", ("Paste", "six", "flup")),
    ],
)
def test_install_from_pypi(
    requirement: str, expected: str, script: PipTestEnvironment
) -> None:
    pip(script, "install", requirement)
    assert_installed(script, expected)


@pytest.mark.network
@pytest.mark.parametrize(
    "requirement, expected",
    [
        ("Paste==3.4.2", ("Paste-3.4.2-*.whl", "six-*.whl")),
        ("Paste[flup]==3.4.2", ("Paste-3.4.2-*.whl", "six-*.whl", "flup-*")),
    ],
)
def test_download_from_pypi(
    requirement: str, expected: Iterable[str], script: PipTestEnvironment
) -> None:
    result = pip(script, "download", requirement)
    created = [basename(f) for f in result.files_created]
    assert all(fnmatch.filter(created, f) for f in expected)


@pytest.mark.network
def test_build_wheel_with_deps(data: TestData, script: PipTestEnvironment) -> None:
    result = pip(script, "wheel", os.fspath(data.packages / "requiresPaste"))
    created = [basename(f) for f in result.files_created]
    assert fnmatch.filter(created, "requirespaste-3.1.4-*.whl")
    assert fnmatch.filter(created, "Paste-3.4.2-*.whl")
    assert fnmatch.filter(created, "six-*.whl")


@pytest.mark.network
def test_require_hash(script: PipTestEnvironment, tmp_path: pathlib.Path) -> None:
    reqs = tmp_path / "requirements.txt"
    reqs.write_text(
        "idna==2.10"
        " --hash=sha256:"
        "b97d804b1e9b523befed77c48dacec60e6dcb0b5391d57af6a65a312a90648c0"
        " --hash=sha256:"
        "b307872f855b18632ce0c21c5e45be78c0ea7ae4c15c828c20788b26921eb3f6"
    )
    result = script.pip(
        "download",
        "--use-feature=fast-deps",
        "-r",
        str(reqs),
        allow_stderr_warning=True,
    )
    created = [basename(f) for f in result.files_created]
    assert fnmatch.filter(created, "idna-2.10*")


@pytest.mark.network
def test_hash_mismatch(script: PipTestEnvironment, tmp_path: pathlib.Path) -> None:
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("idna==2.10 --hash=sha256:irna")
    result = script.pip(
        "download",
        "--use-feature=fast-deps",
        "-r",
        str(reqs),
        expect_error=True,
    )
    assert "DO NOT MATCH THE HASHES" in result.stderr


@pytest.mark.network
def test_hash_mismatch_existing_download_for_metadata_only_wheel(
    script: PipTestEnvironment, tmp_path: pathlib.Path
) -> None:
    """Metadata-only wheels from PEP 658 or fast-deps check for hash matching in
    a separate code path than when the wheel is downloaded all at once. Make sure we
    still check for hash mismatches."""
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("idna==2.10")
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    idna_wheel = dl_dir / "idna-2.10-py2.py3-none-any.whl"
    idna_wheel.write_text("asdf")
    result = script.pip(
        "download",
        # Ensure that we have a metadata-only dist for idna.
        "--use-feature=fast-deps",
        "-r",
        str(reqs),
        "-d",
        str(dl_dir),
        allow_stderr_warning=True,
    )
    assert re.search(
        r"WARNING: Previously-downloaded file.*has bad hash", result.stderr
    )
    # This is the correct hash for idna==2.10.
    assert (
        hash_file(str(idna_wheel))[0].hexdigest()
        == "b97d804b1e9b523befed77c48dacec60e6dcb0b5391d57af6a65a312a90648c0"
    )


def _range_response(content: bytes) -> "WSGIApplication":
    """Serve a wheel with HTTP ranges for metadata-only preparation."""

    def respond(
        environ: "WSGIEnvironment", start_response: "StartResponse"
    ) -> list[bytes]:
        body = content
        status = "200 OK"
        headers = [
            ("Accept-Ranges", "bytes"),
            ("Content-Type", "application/octet-stream"),
        ]
        requested = environ.get("HTTP_RANGE")
        if isinstance(requested, str):
            start, end = requested.removeprefix("bytes=").split("-", 1)
            if start:
                first = int(start)
                last = min(int(end) if end else len(content) - 1, len(content) - 1)
            else:
                first, last = max(0, len(content) - int(end)), len(content) - 1
            body = content[first : last + 1]
            status = "206 Partial Content"
            headers.append(("Content-Range", f"bytes {first}-{last}/{len(content)}"))
        headers.append(("Content-Length", str(len(body))))
        start_response(status, headers)
        return [] if environ["REQUEST_METHOD"] == "HEAD" else [body]

    return respond


@pytest.mark.parametrize("correct_hash", [False, True])
def test_metadata_only_source_checks_a_different_parent_hash(
    script: PipTestEnvironment, mock_server: MockServer, *, correct_hash: bool
) -> None:
    remote = script.scratch_path / "remote"
    remote.mkdir()
    supplied = Path(make_wheel("dep", "1").save_to_dir(remote))
    content = supplied.read_bytes()
    sha256 = hashlib.sha256(content).hexdigest()
    sha512 = hashlib.sha512(content).hexdigest() if correct_hash else "0" * 128

    mock_server.set_responses(repeat(_range_response(content)))
    source = f"http://{mock_server.host}:{mock_server.port}/{supplied.name}"
    constraints = script.scratch_path / "constraints.txt"
    constraints.write_text(f"dep @ {source}#sha256={sha256}\n")
    create_basic_wheel_for_package(
        script, "app", "1", depends=[f"dep @ {source}#sha512={sha512}"]
    )

    mock_server.start()
    try:
        result = script.pip_install_local(
            "--use-feature=fast-deps",
            "-c",
            constraints,
            "app",
            find_links=script.scratch_path,
            expect_error=not correct_hash,
            allow_stderr_warning=True,
        )
    finally:
        mock_server.stop()

    requests = mock_server.get_requests()
    assert any(request.get("HTTP_RANGE") for request in requests)
    assert any(request["REQUEST_METHOD"] == "HEAD" for request in requests)
    whole_downloads = [
        request
        for request in requests
        if request["REQUEST_METHOD"] == "GET" and not request.get("HTTP_RANGE")
    ]
    assert len(whole_downloads) <= 1
    assert not source_restart_positions(result.stdout)
    if not correct_hash:
        assert "THESE PACKAGES DO NOT MATCH THE HASHES" in result.stderr
        assert "sha512" in result.stderr
        script.assert_not_installed("app", "dep")
        return

    script.assert_installed(app="1", dep="1")
