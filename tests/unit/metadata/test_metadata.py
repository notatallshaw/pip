import csv
import importlib.metadata
import io
import logging
import os
from pathlib import Path
from typing import cast
from unittest import mock

import pytest

from pip._vendor.packaging.utils import NormalizedName, canonicalize_name

from pip._internal.metadata import (
    BaseDistribution,
    get_directory_distribution,
    get_environment,
    get_wheel_distribution,
)
from pip._internal.metadata.base import FilesystemWheel
from pip._internal.metadata.importlib import Distribution as ImportlibDistribution
from pip._internal.metadata.importlib import Environment as ImportlibEnvironment
from pip._internal.metadata.pkg_resources import (
    Distribution as PkgResourcesDistribution,
)
from pip._internal.models.direct_url import DIRECT_URL_METADATA_NAME

from tests.lib.wheel import RECORD_FILENAMES, make_wheel

METADATA_BACKENDS = [
    pytest.param(ImportlibDistribution, id="importlib"),
    pytest.param(PkgResourcesDistribution, id="pkg_resources"),
]


def _record_text(terminator: str) -> str:
    """Build RECORD rows with quoted line breaks on every supported Python."""
    record = io.StringIO(newline="")
    # Older CSV writers only quote line breaks present in the row terminator.
    writer = csv.writer(
        record,
        lineterminator=terminator,
        quoting=csv.QUOTE_MINIMAL if terminator == "\r\n" else csv.QUOTE_ALL,
    )
    writer.writerows((filename, "", "") for filename in RECORD_FILENAMES)
    return record.getvalue()


@pytest.mark.parametrize("backend", METADATA_BACKENDS)
@pytest.mark.parametrize("terminator", ["\n", "\r\n", "\r"])
def test_declared_entries_preserve_record_filenames(
    tmp_path: Path,
    backend: type[BaseDistribution],
    terminator: str,
) -> None:
    info = tmp_path / "simple-1.0.dist-info"
    info.mkdir()
    (info / "RECORD").write_bytes(_record_text(terminator).encode("utf-8"))
    dist = backend.from_directory(str(info))

    entries = dist.iter_declared_entries()

    assert entries is not None
    assert list(entries) == list(RECORD_FILENAMES)


@pytest.mark.parametrize("backend", METADATA_BACKENDS)
def test_wheel_metadata_excludes_record(
    tmp_path: Path, backend: type[BaseDistribution]
) -> None:
    wheel_path = make_wheel(
        "simple",
        "1.0",
        extra_metadata_files={"./RECORD": "stale.dat,,\n", "licenses/RECORD": "text"},
    ).save_to_dir(tmp_path)

    dist = backend.from_wheel(FilesystemWheel(wheel_path), "simple")

    assert dist.raw_name == "simple"
    assert dist.read_text("licenses/RECORD") == "text"
    assert dist.iter_declared_entries() is None


@pytest.mark.parametrize("state", ["missing", "directory", "legacy-file"])
def test_importlib_missing_record(tmp_path: Path, state: str) -> None:
    if state == "legacy-file":
        info = tmp_path / "simple.egg-info"
        info.write_bytes(b"Name: simple\nVersion: 1.0\n")
    else:
        info = tmp_path / "simple-1.0.dist-info"
        info.mkdir()
        if state == "directory":
            (info / "RECORD").mkdir()

    dist = ImportlibDistribution.from_directory(str(info))

    assert dist.iter_declared_entries() is None


def test_importlib_empty_record(tmp_path: Path) -> None:
    info = tmp_path / "simple-1.0.dist-info"
    info.mkdir()
    (info / "RECORD").touch()
    dist = ImportlibDistribution.from_directory(str(info))

    entries = dist.iter_declared_entries()

    assert entries is not None
    assert list(entries) == []


def test_importlib_non_record_newline_handling(tmp_path: Path) -> None:
    info = tmp_path / "simple-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_bytes(b"Name: simple\r\nVersion: 1.0\r")
    dist = ImportlibDistribution.from_directory(str(info))

    assert dist.read_text("METADATA") == "Name: simple\nVersion: 1.0\n"


def test_importlib_record_without_metadata_location(tmp_path: Path) -> None:
    info = tmp_path / "simple-1.0.dist-info"
    info.mkdir()
    (info / "RECORD").write_bytes(b"plain.dat,,\n")
    underlying = importlib.metadata.Distribution.at(info)
    dist = ImportlibDistribution(underlying, None, None)

    assert dist.read_text("RECORD") == "plain.dat,,\n"


@pytest.mark.parametrize("terminator", ["\n", "\r\n", "\r"])
def test_declared_entries_preserve_zipped_record_filenames(
    tmp_path: Path, terminator: str
) -> None:
    location = str(tmp_path / "simple.zip")
    make_wheel("simple", "1.0", record=_record_text(terminator)).save_to(location)
    dist = ImportlibEnvironment.from_paths([location]).get_distribution("simple")

    assert dist is not None
    entries = dist.iter_declared_entries()

    assert entries is not None
    assert list(entries) == list(RECORD_FILENAMES)


@mock.patch.object(BaseDistribution, "read_text", side_effect=FileNotFoundError)
def test_dist_get_direct_url_no_metadata(mock_read_text: mock.Mock) -> None:
    class FakeDistribution(BaseDistribution):
        pass

    dist = FakeDistribution()  # type: ignore
    assert dist.direct_url is None
    mock_read_text.assert_called_once_with(DIRECT_URL_METADATA_NAME)


@mock.patch.object(BaseDistribution, "read_text", return_value="{}")
def test_dist_get_direct_url_invalid_json(
    mock_read_text: mock.Mock, caplog: pytest.LogCaptureFixture
) -> None:
    class FakeDistribution(BaseDistribution):
        canonical_name = cast(NormalizedName, "whatever")  # Needed for error logging.

    dist = FakeDistribution()  # type: ignore
    with caplog.at_level(logging.WARNING):
        assert dist.direct_url is None

    mock_read_text.assert_called_once_with(DIRECT_URL_METADATA_NAME)
    assert (
        caplog.records[-1]
        .getMessage()
        .startswith(
            "Error parsing direct_url.json for whatever:",
        )
    )


def test_metadata_reads_egg_info_requires_txt(tmp_path: Path) -> None:
    """Check Requires-Dist is obtained from requires.txt if absent in PKG-INFO."""
    egg_info_path = tmp_path / "whatever.egg-info"
    egg_info_path.mkdir()
    dist = get_directory_distribution(str(egg_info_path))
    assert dist.installed_with_setuptools_egg_info
    pkg_info_path = egg_info_path / "PKG-INFO"
    pkg_info_path.write_text("Name: whatever\n")
    egg_info_path.joinpath("requires.txt").write_text("pkga\npkgb\n")
    assert dist.metadata.get_all("Requires-Dist") == ["pkga", "pkgb"]


def test_metadata_pkg_info_requires_priority(tmp_path: Path) -> None:
    """Check Requires-Dist in PKG-INFO has priority over requires.txt."""
    egg_info_path = tmp_path / "whatever.egg-info"
    egg_info_path.mkdir()
    dist = get_directory_distribution(str(egg_info_path))
    assert dist.installed_with_setuptools_egg_info
    pkg_info_path = egg_info_path / "PKG-INFO"
    pkg_info_path.write_text(
        "Name: whatever\nRequires-Dist: pkgc\nRequires-Dist: pkgd\n"
    )
    egg_info_path.joinpath("requires.txt").write_text("pkga\npkgb\n")
    assert dist.metadata.get_all("Requires-Dist") == ["pkgc", "pkgd"]


@mock.patch.object(
    BaseDistribution,
    "read_text",
    return_value='{"url": "https://e.c/p.tgz", "archive_info": {}}',
)
def test_dist_get_direct_url_valid_metadata(mock_read_text: mock.Mock) -> None:
    class FakeDistribution(BaseDistribution):
        pass

    dist = FakeDistribution()  # type: ignore
    direct_url = dist.direct_url
    assert direct_url is not None
    mock_read_text.assert_called_once_with(DIRECT_URL_METADATA_NAME)
    assert direct_url.url == "https://e.c/p.tgz"
    assert direct_url.archive_info


def test_metadata_dict(tmp_path: Path) -> None:
    """Basic test of BaseDistribution metadata_dict.

    More tests are available in the original pkg_metadata project where this
    function comes from, and which we may vendor in the future.
    """
    wheel_path = make_wheel(name="pkga", version="1.0.1").save_to_dir(tmp_path)
    wheel = FilesystemWheel(wheel_path)
    dist = get_wheel_distribution(wheel, canonicalize_name("pkga"))
    metadata_dict = dist.metadata_dict
    assert metadata_dict["name"] == "pkga"
    assert metadata_dict["version"] == "1.0.1"


def test_no_dist_found_in_wheel(tmp_path: Path) -> None:
    location = os.fspath(tmp_path.joinpath("pkg-1-py3-none-any.whl"))
    make_wheel(name="pkg", version="1").save_to(location)
    assert get_environment([location]).get_distribution("pkg") is None


def test_dist_found_in_directory_named_whl(tmp_path: Path) -> None:
    dir_path = tmp_path.joinpath("pkg-1-py3-none-any.whl")
    info_path = dir_path.joinpath("pkg-1.dist-info")
    info_path.mkdir(parents=True)
    info_path.joinpath("METADATA").write_text("Name: pkg")
    location = os.fspath(dir_path)
    dist = get_environment([location]).get_distribution("pkg")
    assert dist is not None
    assert dist.location is not None
    assert Path(dist.location) == Path(location)


def test_dist_found_in_zip(tmp_path: Path) -> None:
    location = os.fspath(tmp_path.joinpath("pkg.zip"))
    make_wheel(name="pkg", version="1").save_to(location)
    dist = get_environment([location]).get_distribution("pkg")
    assert dist is not None
    assert dist.location is not None
    assert Path(dist.location) == Path(location)


@pytest.mark.parametrize("trailing_slash", [False, True])
def test_trailing_slash_directory_metadata(
    tmp_path: Path, trailing_slash: bool
) -> None:
    # Tests issue fixed by https://github.com/pypa/pip/pull/2530
    egg_info = tmp_path / "foo.egg-info"
    egg_info.mkdir()
    (egg_info / "PKG-INFO").write_text("Metadata-Version: 1.0\nName: foo\n")
    path = str(egg_info) + (os.sep if trailing_slash else "")
    dist = get_directory_distribution(path)
    assert dist.raw_name == dist.canonical_name == "foo"
    assert dist.location == str(tmp_path)


def test_iter_all_distributions_warns_on_incomplete_removal(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    valid_info = tmp_path / "valid-1.0.dist-info"
    valid_info.mkdir()
    valid_info.joinpath("METADATA").write_text("Metadata-Version: 1.0\nName: valid\n")

    leftover_info = tmp_path / "~eftover-1.0.dist-info"
    leftover_info.mkdir()
    leftover_info.joinpath("METADATA").write_text(
        "Metadata-Version: 1.0\nName: leftover\n"
    )

    env = get_environment([os.fspath(tmp_path)])
    with caplog.at_level(logging.WARNING):
        dists = list(env.iter_all_distributions())

    assert [dist.canonical_name for dist in dists] == ["valid"]
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert message.startswith(
        "Ignoring incompletely removed distribution ~eftover-1.0.dist-info ("
    )
    assert "previous incomplete installation, and can be deleted" in message
