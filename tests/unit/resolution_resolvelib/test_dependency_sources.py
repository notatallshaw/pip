from pathlib import Path
from typing import NoReturn

import pytest

from pip._internal.exceptions import DistributionNotFound, InstallationError
from pip._internal.req.constructors import (
    install_req_from_line,
    install_req_from_req_string,
)
from pip._internal.req.dependency_sources import DependencySources, Source
from pip._internal.resolution.resolvelib.factory import Factory
from pip._internal.resolution.resolvelib.requirements import (
    SourceRequirement,
    SpecifierRequirement,
)

from tests.lib import make_wheel


@pytest.fixture
def core_source(factory: Factory, tmp_path: Path) -> Path:
    wheel = Path(make_wheel("core", "1.0").save_to_dir(tmp_path))
    project = tmp_path / "pyproject.toml"
    project.write_text(f'[develop.sources]\ncore = {{path = "{wheel.name}"}}')
    factory._dependency_sources = DependencySources(project)
    return wheel


def test_source_replaces_direct_reference_from_private_index(
    factory: Factory, core_source: Path
) -> None:
    factory._make_install_req_from_spec = install_req_from_req_string
    parent = install_req_from_line("outer @ https://packages.example/outer.zip")

    (requirement,) = factory.make_requirements_from_spec(
        "core @ https://example.org/old.zip", parent
    )
    candidate, _ = requirement.get_candidate_lookup()

    assert candidate is not None
    assert candidate.source_link is not None
    assert candidate.source_link.file_path == str(core_source)


@pytest.mark.usefixtures("core_source")
def test_source_cannot_override_pypi_metadata_checks(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = make_wheel(
        "outer",
        "1.0",
        metadata_updates={"Requires-Dist": ["core @ https://example.org/old.zip"]},
    )
    monkeypatch.setattr(
        factory.preparer,
        "_fetch_metadata_only",
        lambda req: parent.as_distribution("outer"),
    )
    root = install_req_from_line(
        "outer @ https://files.pythonhosted.org/outer-1.0-py3-none-any.whl"
    )

    with pytest.raises(InstallationError, match="Distributions from PyPI"):
        factory.collect_root_requirements([root])


@pytest.mark.parametrize("kind", ["index", "path", "url", "git"])
def test_source_error_reporting_does_not_query_default_indexes(
    factory: Factory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    package = tmp_path / "core"
    package.mkdir()
    (package / "index.html").write_text("")
    source = Source(kind=kind, location=tmp_path.as_uri())
    ireq = install_req_from_line("core>=2")
    assert ireq.req is not None
    requirement = SourceRequirement(
        SpecifierRequirement(ireq), source, ireq.req.specifier
    )

    def forbid_default_query(project_name: str) -> NoReturn:
        raise AssertionError(f"Queried an unselected index for {project_name}")

    monkeypatch.setattr(factory._finder, "find_all_candidates", forbid_default_query)

    failure = factory._report_single_requirement_conflict(requirement, None)

    assert isinstance(failure, DistributionNotFound)
