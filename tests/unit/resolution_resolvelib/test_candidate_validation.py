from io import BytesIO
from pathlib import Path

import pytest

from pip._vendor.packaging.markers import UndefinedComparison
from pip._vendor.packaging.utils import canonicalize_name
from pip._vendor.packaging.version import Version

from pip._internal.exceptions import MetadataInconsistent, MetadataInvalid
from pip._internal.metadata import BaseDistribution, MemoryWheel
from pip._internal.metadata.importlib import Distribution
from pip._internal.metadata.pkg_resources import Distribution as LegacyDistribution
from pip._internal.models.link import Link
from pip._internal.req.constructors import install_req_from_line
from pip._internal.req.req_install import InstallRequirement
from pip._internal.resolution.resolvelib.candidates import LinkCandidate
from pip._internal.resolution.resolvelib.factory import Factory

from tests.lib.wheel import make_wheel


def test_wheel_requirement_reuses_validated_metadata(
    factory: Factory, tmp_path: Path
) -> None:
    path = make_wheel("probe", "1").save_to_dir(tmp_path)
    link = Link(Path(path).as_uri())

    candidate = LinkCandidate(link, install_req_from_line(link.url), factory)
    requirement = candidate.get_install_requirement()

    assert requirement.get_dist() is candidate.dist
    assert requirement.metadata["Name"] == "probe"


@pytest.mark.parametrize("distribution_type", [Distribution, LegacyDistribution])
def test_candidate_checks_name_from_metadata_on_each_backend(
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    distribution_type: type[Distribution] | type[LegacyDistribution],
) -> None:
    wheel = make_wheel("probe", "1", metadata_updates={"Name": "other"})
    dist = distribution_type.from_wheel(
        MemoryWheel("probe-1-py3-none-any.whl", BytesIO(wheel.as_bytes())), "probe"
    )
    link = Link("https://index.invalid/probe-1-py3-none-any.whl")

    def prepare(
        requirement: InstallRequirement, *, parallel_builds: bool
    ) -> BaseDistribution:
        assert requirement.link == link
        return dist

    monkeypatch.setattr(factory.preparer, "prepare_linked_requirement", prepare)

    with pytest.raises(MetadataInconsistent, match="expected 'probe'.*'other'"):
        LinkCandidate(
            link,
            install_req_from_line(str(link)),
            factory,
            canonicalize_name("probe"),
            Version("1"),
        )


@pytest.mark.parametrize("distribution_type", [Distribution, LegacyDistribution])
@pytest.mark.parametrize(
    "name,version,dependency,error",
    [
        ("other", "1.0", "broken=>1", MetadataInconsistent),
        ("probe", "2.0", "broken=>1", MetadataInconsistent),
        ("probe", "1.0", "broken=>1", MetadataInvalid),
        ("probe", "1.0", 'broken=>1; extra == "cli"', MetadataInvalid),
        ("probe", "1.0", 'dep; os_name ~= "posix"', UndefinedComparison),
    ],
)
def test_candidate_preserves_consistency_checks_and_error_wrapping(
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    distribution_type: type[Distribution] | type[LegacyDistribution],
    name: str,
    version: str,
    dependency: str,
    error: type[Exception],
) -> None:
    wheel = make_wheel(
        "probe",
        "1.0",
        metadata_updates={"Provides-Extra": ["cli"], "Requires-Dist": [dependency]},
    )
    dist = distribution_type.from_wheel(
        MemoryWheel("probe-1.0-py3-none-any.whl", BytesIO(wheel.as_bytes())), "probe"
    )
    link = Link((tmp_path / "probe-1.0-py3-none-any.whl").as_uri())

    def prepare(
        requirement: InstallRequirement, *, parallel_builds: bool
    ) -> BaseDistribution:
        assert requirement.link == link
        return dist

    monkeypatch.setattr(factory.preparer, "prepare_linked_requirement", prepare)

    with pytest.raises(error):
        LinkCandidate(
            link,
            install_req_from_line(str(link)),
            factory,
            canonicalize_name(name),
            Version(version),
        )
