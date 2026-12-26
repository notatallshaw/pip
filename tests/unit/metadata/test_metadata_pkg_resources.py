import email.message
import itertools
import logging
import os
from pathlib import Path

import pytest

from pip._vendor import pkg_resources
from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.specifiers import SpecifierSet
from pip._vendor.packaging.utils import canonicalize_name
from pip._vendor.packaging.version import parse as parse_version

from pip._internal.exceptions import InstallationError, UnsupportedWheel
from pip._internal.metadata.pkg_resources import (
    Distribution,
    Environment,
    InMemoryMetadata,
)


def _working_set(names: list[str]) -> pkg_resources.WorkingSet:
    """Build an isolated working set without scanning installed packages."""
    ws = pkg_resources.WorkingSet([])
    for name in names:
        ws.add(
            pkg_resources.Distribution(
                location="<in-memory>", project_name=name, version="1.0"
            )
        )
    return ws


workingset = _working_set(["global", "editable", "normal", "user"])
workingset_stdlib = _working_set(["argparse", "wsgiref"])


@pytest.mark.parametrize(
    "ws, req_name",
    [
        *itertools.product(
            [workingset],
            (d.project_name for d in workingset),
        ),
        *itertools.product(
            [workingset_stdlib],
            (d.project_name for d in workingset_stdlib),
        ),
    ],
)
def test_get_distribution(ws: pkg_resources.WorkingSet, req_name: str) -> None:
    """Ensure get_distribution() finds all kinds of distributions."""
    dist = Environment(ws).get_distribution(req_name)

    assert dist is not None
    assert dist.canonical_name == canonicalize_name(req_name)


def test_get_distribution_nonexist() -> None:
    dist = Environment(workingset).get_distribution("non-exist")
    assert dist is None


def test_wheel_metadata_works() -> None:
    name = "simple"
    version = "0.1.0"
    require_a = "a==1.0"
    require_b = 'b==1.1; extra == "also_b"'
    requires = [require_a, require_b, 'c==1.2; extra == "also_c"']
    extras = ["also_b", "also_c"]
    requires_python = ">=3"

    metadata = email.message.Message()
    metadata["Name"] = name
    metadata["Version"] = version
    for require in requires:
        metadata["Requires-Dist"] = require
    for extra in extras:
        metadata["Provides-Extra"] = extra
    metadata["Requires-Python"] = requires_python

    dist = Distribution(
        pkg_resources.DistInfoDistribution(
            location="<in-memory>",
            metadata=InMemoryMetadata({"METADATA": metadata.as_bytes()}, "<in-memory>"),
            project_name=name,
        ),
    )

    dependencies = list(dist.iter_dependencies())
    extra_dependencies = list(dist.iter_dependencies(["also_b"]))

    assert name == dist.canonical_name == dist.raw_name
    assert parse_version(version) == dist.version
    assert dist.raw_version == version
    assert dist.info_location is None
    assert not dist.installed_by_distutils
    assert dist.is_file("METADATA") is True
    assert dist.is_file("missing") is False

    assert {canonicalize_name(e) for e in extras} == set(dist.iter_provided_extras())
    assert all(isinstance(r, Requirement) for r in dependencies + extra_dependencies)
    assert [require_a] == [str(r) for r in dependencies]
    assert [Requirement(require_a), Requirement(require_b)] == [
        Requirement(str(r)) for r in extra_dependencies
    ]

    assert metadata.as_string() == dist.metadata.as_string()
    assert SpecifierSet(requires_python) == dist.requires_python


def test_wheel_metadata_throws_on_bad_unicode() -> None:
    metadata = InMemoryMetadata({"METADATA": b"\xff"}, "<in-memory>")

    with pytest.raises(UnsupportedWheel) as e:
        metadata.get_metadata("METADATA")
    assert "METADATA" in str(e.value)

    with pytest.raises(UnsupportedWheel, match="METADATA"):
        list(metadata.get_metadata_lines("METADATA"))


@pytest.mark.parametrize(
    "content, expected",
    [
        (b"", []),
        (b" Name: simple\r\nVersion: 0.1.0 \r\n", ["Name: simple", "Version: 0.1.0"]),
        (b"\n# comment\n  Requires-Dist: a # inline\n", ["Requires-Dist: a # inline"]),
    ],
)
def test_in_memory_metadata_lines(content: bytes, expected: list[str]) -> None:
    metadata = InMemoryMetadata({"METADATA": content}, "<in-memory>")

    assert list(metadata.get_metadata_lines("METADATA")) == expected


def test_in_memory_metadata_does_not_expose_scripts() -> None:
    metadata = InMemoryMetadata({"scripts/run": b"ran = True"}, "<in-memory>")
    namespace: dict[str, object] = {}

    metadata.run_script("run", namespace)

    assert namespace == {}
    assert not metadata.metadata_isdir("scripts")
    assert metadata.metadata_listdir("scripts") == []


@pytest.mark.parametrize("path, expected", [("", False), ("PKG-INFO", True)])
def test_installed_by_distutils_file_metadata(path: str, expected: bool) -> None:
    dist = Distribution(
        pkg_resources.Distribution(metadata=pkg_resources.FileMetadata(path))
    )

    assert dist.installed_by_distutils is expected


def test_installed_by_distutils_file_metadata_subclass() -> None:
    class CustomFileMetadata(pkg_resources.FileMetadata):
        pass

    dist = Distribution(
        pkg_resources.Distribution(metadata=CustomFileMetadata("PKG-INFO"))
    )

    assert dist.installed_by_distutils


def test_installed_by_distutils_ignores_other_provider_paths() -> None:
    class OtherProvider(pkg_resources.EmptyProvider):
        path = "PKG-INFO"

    dist = Distribution(pkg_resources.Distribution(metadata=OtherProvider()))

    assert not dist.installed_by_distutils


def test_installed_by_distutils_handles_attribute_error_in_path() -> None:
    class PathWithMissingTruthValue(os.PathLike[str]):
        """A filesystem path whose truth test raises AttributeError."""

        def __fspath__(self) -> str:
            return "PKG-INFO"

        def __bool__(self) -> bool:
            raise AttributeError("path truth value unavailable")

    dist = Distribution(
        pkg_resources.Distribution(
            metadata=pkg_resources.FileMetadata(PathWithMissingTruthValue())
        )
    )

    assert not dist.installed_by_distutils


def test_iter_all_distributions_warns_on_incomplete_removal(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    leftover_info = tmp_path / "~eftover-1.0.dist-info"
    leftover_info.mkdir()
    leftover_info.joinpath("METADATA").write_text(
        "Metadata-Version: 1.0\nName: leftover\n"
    )

    env = Environment.from_paths([os.fspath(tmp_path)])
    with caplog.at_level(logging.WARNING):
        dists = list(env.iter_all_distributions())

    assert dists == []
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert message.startswith(
        "Ignoring incompletely removed distribution ~eftover-1.0.dist-info ("
    )
    assert "previous incomplete installation, and can be deleted" in message


def test_iter_entry_points_throws_on_invalid_entry_point() -> None:
    dist = Distribution(
        pkg_resources.DistInfoDistribution(
            location="<in-memory>",
            metadata=InMemoryMetadata(
                {"entry_points.txt": b"[console_scripts]\nhello = hello:\n"},
                "<in-memory>",
            ),
            project_name="simple",
        ),
    )

    with pytest.raises(InstallationError) as e:
        list(dist.iter_entry_points())
    assert "hello = hello:" in str(e.value)
