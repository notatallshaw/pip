"""Exercise finder, identity and prepared metadata at the catalogue boundary."""

from pathlib import Path

import pytest

from pip._vendor.packaging.ranges import VersionRange
from pip._vendor.packaging.version import Version

from pip._internal.exceptions import InstallationError
from pip._internal.index.package_finder import PackageFinder
from pip._internal.metadata import BaseDistribution
from pip._internal.models.candidate import InstallationCandidate
from pip._internal.models.link import Link
from pip._internal.req.constructors import install_req_from_line
from pip._internal.req.req_install import InstallRequirement
from pip._internal.resolution.nab.candidates import as_base_candidate
from pip._internal.resolution.nab.catalogue import (
    CatalogueCandidate,
    PipCandidateCatalogue,
)
from pip._internal.resolution.nab.factory import Factory

from tests.lib import TestData
from tests.lib.wheel import make_wheel


def make_catalogue(
    factory: Factory,
    *roots: str,
    ignore_dependencies: bool = False,
    upgrade_strategy: str = "to-satisfy-only",
) -> PipCandidateCatalogue:
    collected = factory.collect_root_requirements(
        [
            install_req_from_line(requirement, user_supplied=True)
            for requirement in roots
        ]
    )
    return PipCandidateCatalogue(
        factory,
        collected,
        ignore_dependencies=ignore_dependencies,
        upgrade_strategy=upgrade_strategy,
    )


@pytest.mark.parametrize(
    "strategy,requested,package,expected",
    [
        ("eager", [], "probe", True),
        ("only-if-needed", ["probe"], "probe", True),
        ("only-if-needed", ["probe[feature]"], "probe", True),
        ("only-if-needed", ["probe"], "probe[feature]", True),
        ("only-if-needed", ["other"], "probe", False),
        ("to-satisfy-only", ["probe"], "probe", False),
    ],
)
def test_upgrade_policy_uses_requested_base_names(
    factory: Factory, strategy: str, requested: list[str], package: str, expected: bool
) -> None:
    catalogue = make_catalogue(factory, *requested, upgrade_strategy=strategy)

    assert catalogue.eligible_for_upgrade(package) is expected


@pytest.mark.parametrize("ignore_dependencies", [False, True])
def test_no_deps_preserves_requires_python(
    factory: Factory, tmp_path: Path, ignore_dependencies: bool
) -> None:
    wheel = Path(
        make_wheel(
            "probe",
            "1",
            metadata_updates={
                "Requires-Dist": ["child>=1"],
                "Requires-Python": ">=3.8",
            },
        ).save_to_dir(tmp_path)
    )
    artifact = InstallationCandidate("probe", "1", Link(wheel.as_uri()))
    candidate = factory.prepare_index_candidate("probe", artifact)
    assert candidate is not None
    catalogue = make_catalogue(factory, ignore_dependencies=ignore_dependencies)

    requirements = catalogue.native_requirements(candidate)
    assert requirements is not None
    names = {requirement.name for requirement in requirements}

    assert "<Python from Requires-Python>" in names
    assert ("child" in names) is not ignore_dependencies


def test_missing_installed_artifact_reports_the_candidate(factory: Factory) -> None:
    catalogue = make_catalogue(factory)
    candidate = CatalogueCandidate("missing-probe", Version("1"), yanked=False)

    with pytest.raises(InstallationError, match="missing-probe 1"):
        catalogue.prepare(candidate)


def test_input_source_results_remain_caller_owned(
    factory: Factory, data: TestData
) -> None:
    wheel = data.packages / "simplewheel-2.0-1-py2.py3-none-any.whl"
    owner = make_catalogue(factory, str(wheel))

    sources = owner.input_sources("simplewheel")
    assert sources is not None
    source = sources.pop()

    assert owner.input_sources("simplewheel") == [source]


def installed_catalogue(
    factory: Factory, requirements: list[str]
) -> PipCandidateCatalogue:
    """Build a catalogue with probe1 installed and the given inputs."""
    dist = make_wheel("probe", "1").as_distribution("probe")
    factory._installed_dists[dist.canonical_name] = dist
    return make_catalogue(factory, *requirements)


@pytest.mark.parametrize(
    "requirements,identifier",
    [
        (["probe[feature]", "probe>=2"], "probe[feature]"),
        (["probe[feature]>=2"], "probe"),
        (["probe[a]>=2", "probe[b]"], "probe[b]"),
    ],
)
def test_fixed_base_bounds_exclude_installed_versions_for_every_identifier(
    factory: Factory,
    requirements: list[str],
    identifier: str,
) -> None:
    catalogue = installed_catalogue(factory, requirements)

    assert catalogue.installed_version(identifier) == Version("1")
    assert Version("1") not in catalogue.input_bounds(identifier)


def test_temporary_solver_exclusion_does_not_change_fixed_input_eligibility(
    factory: Factory,
) -> None:
    catalogue = installed_catalogue(factory, ["probe"])
    assert not catalogue.ordered("probe", VersionRange.singleton(Version("2")))

    assert catalogue.installed_version("probe") == Version("1")
    assert Version("1") in catalogue.input_bounds("probe")


def test_equal_versions_keep_distinct_files_and_original_labels() -> None:
    choices = [
        CatalogueCandidate(
            "probe",
            Version(version),
            yanked=False,
            artifact=InstallationCandidate("probe", version, Link(url)),
        )
        for version, url in (
            ("1", "https://index.invalid/probe-1-py3-none-any.whl"),
            ("1", "https://index.invalid/probe-1.tar.gz"),
            ("1.0", "https://index.invalid/probe-1.0-py3-none-any.whl"),
        )
    ]

    assert len(set(choices)) == 3
    assert [choice.label for choice in choices] == ["1", "1", "1.0"]
    for choice in choices:
        assert PipCandidateCatalogue.base_candidate(choice) == choice
        assert PipCandidateCatalogue.base_candidate(choice).artifact is choice.artifact


def test_source_modes_remain_distinct_in_candidate_sets() -> None:
    link = Link("file:///source/probe-1-py3-none-any.whl")
    modes = [(False, False), (True, False), (False, True)]
    choices = [
        CatalogueCandidate(
            "probe", Version("1"), yanked=False, source_key=(link, editable, direct)
        )
        for editable, direct in modes
    ]
    assert len(set(choices)) == 3


@pytest.mark.parametrize("kind", ["yank", "text"])
def test_temporary_solver_bounds_cannot_hide_an_input_eligible_group(
    factory: Factory,
    finder: PackageFinder,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    candidate = InstallationCandidate(
        "probe",
        "1",
        Link(
            "https://index.invalid/probe-1-py3-none-any.whl",
            yanked_reason="withdrawn" if kind == "yank" else None,
        ),
    )
    artifacts = [candidate]
    if kind == "text":
        artifacts.append(
            InstallationCandidate(
                "probe", "1.0", Link("https://index.invalid/probe-1.0-py3-none-any.whl")
            )
        )
    monkeypatch.setattr(finder, "find_all_candidates", lambda _name: artifacts)
    catalogue = make_catalogue(factory, "probe")
    assert not catalogue.ordered("probe", VersionRange.singleton(Version("2")))

    choices = catalogue.ordered("probe", VersionRange.full())
    assert {choice.label for choice in choices} == (
        {"1", "1.0"} if kind == "text" else {"1"}
    )


@pytest.mark.parametrize("rooted", [False, True])
def test_known_source_needs_an_active_declaration(
    factory: Factory, data: TestData, rooted: bool
) -> None:
    wheel = data.packages / "simplewheel-1.0-py2.py3-none-any.whl"
    source = f"simplewheel @ {wheel.as_uri()}"
    (requirement,) = factory.make_requirements_from_spec(source, comes_from=None)
    native, _ = requirement.get_candidate_lookup()
    assert native is not None
    # Discovery alone must not grant permission to select the source.
    factory.seed_source(native)

    catalogue = make_catalogue(factory, source if rooted else "simplewheel")
    choice = catalogue.source_candidate("simplewheel", native)
    assert catalogue.read_candidate(choice) is not None

    assert catalogue.selection_is_admitted({"simplewheel": choice}) is rooted


def test_preparation_keeps_index_and_direct_source_metadata_separate(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    declared = {
        variant: make_wheel(
            "probe", "1", metadata_updates={"Requires-Dist": [f"{variant}>=1"]}
        ).as_distribution("probe")
        for variant in ("alpha", "beta")
    }

    def prepare(
        requirement: InstallRequirement, *, parallel_builds: bool
    ) -> BaseDistribution:
        # The build backend supplies different metadata when configured.
        return declared["alpha" if requirement.config_settings else "beta"]

    monkeypatch.setattr(factory.preparer, "prepare_linked_requirement", prepare)
    link = Link("https://index.invalid/probe-1.tar.gz")
    artifact = InstallationCandidate("probe", "1", link)
    ordinary = factory.prepare_index_candidate(
        "probe",
        artifact,
        install_req_from_line("probe", config_settings={"variant": "alpha"}),
    )
    (requirement,) = factory.make_requirements_from_spec(
        f"probe @ {link.url}", comes_from=None
    )
    direct, _ = requirement.get_candidate_lookup()

    assert ordinary is not None
    assert direct is not None
    assert factory.candidate_source_key(ordinary) == (link, False, False)
    assert factory.candidate_source_key(direct) == (link, False, True)

    catalogue = make_catalogue(factory)
    for candidate, dependency in ((ordinary, "alpha"), (direct, "beta")):
        data = catalogue.prepare(catalogue.source_candidate("probe", candidate))
        assert data is not None
        assert set(data.dependencies) == {dependency}

    base = as_base_candidate(direct)
    assert base is not None
    extra = factory.make_extras_candidate(base, frozenset({"feature"}))
    assert factory.candidate_source_key(extra) == factory.candidate_source_key(direct)
