from pathlib import Path

import pytest

from pip._vendor.nab_resolver.errors import ResolutionLimitError
from pip._vendor.packaging.ranges import VersionRange
from pip._vendor.packaging.version import Version

from pip._internal.exceptions import InstallationError
from pip._internal.index.package_finder import PackageFinder
from pip._internal.models.candidate import InstallationCandidate
from pip._internal.models.link import Link
from pip._internal.models.search_scope import SearchScope
from pip._internal.operations.prepare import RequirementPreparer
from pip._internal.req.constructors import (
    install_req_from_line,
    install_req_from_req_string,
)
from pip._internal.resolution.factory import Factory
from pip._internal.resolution.nab import resolver
from pip._internal.resolution.nab.catalogue import (
    CatalogueCandidate,
    PipCandidateCatalogue,
)
from pip._internal.resolution.nab.sources import CandidateSources

from tests.lib.wheel import make_wheel


def test_extras_keep_the_exact_wheel_and_version_label() -> None:
    choices = []
    for version, build in (("1", 1), ("1", 2), ("1.0", 1)):
        link = Link(f"https://example.org/pkg-{version}-{build}-py3-none-any.whl")
        file = InstallationCandidate("pkg", version, link)
        choices.append(
            CatalogueCandidate(
                "pkg[extra]", Version(version), yanked=False, artifact=file
            )
        )

    assert len(set(choices)) == 3
    assert CatalogueCandidate("pkg", Version("1"), yanked=False) != CatalogueCandidate(
        "pkg", Version("1.0"), yanked=False
    )
    for choice in choices:
        base = PipCandidateCatalogue.base_candidate(choice)
        assert base.package == "pkg"
        assert base.artifact is choice.artifact


def test_extra_order_keeps_the_full_listing_for_file_search(factory: Factory) -> None:
    roots = factory.collect_root_requirements(
        [install_req_from_line("simple[fast]>=2")]
    )
    catalogue = PipCandidateCatalogue(
        CandidateSources(factory, roots),
        ignore_dependencies=False,
        upgrade_strategy="to-satisfy-only",
    )

    package = "simple[fast]"
    newest = catalogue.ordered(package, VersionRange.singleton(Version("3")))

    assert catalogue.cached_choices(package) is None
    assert len(newest) == 1
    assert newest[0].package == package
    assert newest[0].artifact is catalogue.choices("simple")[0].artifact

    files = catalogue.choices(package)
    assert [item.label for item in files] == ["3.0", "2.0", "1.0"]
    assert newest[0] == files[0]


@pytest.mark.parametrize("package", ["pkg", "pkg[fast]"])
def test_preparing_a_wheel_rules_out_lower_ranked_builds(
    factory: Factory, finder: PackageFinder, tmp_path: Path, package: str
) -> None:
    for build in ("1", "2"):
        wheel = make_wheel("pkg", "1", metadata_updates={"Provides-Extra": ["fast"]})
        wheel.save_to(tmp_path / f"pkg-1-{build}-py3-none-any.whl")
    finder.search_scope = SearchScope([str(tmp_path)], [], True)
    roots = factory.collect_root_requirements([install_req_from_line(package)])
    catalogue = PipCandidateCatalogue(
        CandidateSources(factory, roots),
        ignore_dependencies=False,
        upgrade_strategy="to-satisfy-only",
    )
    preferred, other = catalogue.ordered(package, catalogue.full_range())

    assert catalogue.prepare(preferred) is not None

    # Nab looks for untried files before accepting a solution after backtracking.
    assert catalogue.facts[catalogue.base_candidate(other)] is None
    assert catalogue.prepare(other) is None


@pytest.mark.parametrize("rounds", [5, 6])
def test_new_url_does_not_reset_search_limit(
    rounds: int,
    finder: PackageFinder,
    preparer: RequirementPreparer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dep = Path(make_wheel("dep", "1").save_to_dir(tmp_path))
    app = make_wheel(
        "app", "1", metadata_updates={"Requires-Dist": f"dep @ {dep.as_uri()}"}
    )
    app.save_to_dir(tmp_path)
    finder.search_scope = SearchScope([str(tmp_path)], [], True)
    instance = resolver.Resolver(
        preparer=preparer,
        finder=finder,
        wheel_cache=None,
        make_install_req=install_req_from_req_string,
        use_user_site=False,
        ignore_dependencies=False,
        only_dependencies=False,
        ignore_installed=True,
        ignore_requires_python=False,
        force_reinstall=False,
        upgrade_strategy="to-satisfy-only",
    )
    # Discovering the URL costs one round. The restarted search needs five.
    monkeypatch.setattr(resolver, "DEFAULT_MAX_ITERATIONS", rounds)
    roots = [install_req_from_line("app")]

    if rounds == 5:
        with pytest.raises(InstallationError) as failure:
            instance.resolve(roots, check_supported_wheels=True)

        assert isinstance(failure.value.__cause__, ResolutionLimitError)
    else:
        result = instance.resolve(roots, check_supported_wheels=True)

        assert set(result.requirements) == {"app", "dep"}
