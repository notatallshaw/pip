"""Solver limits and faults stop without another search."""

import pytest

from pip._vendor.nab_provider.catalogue.admission import IncompleteAdmissionError
from pip._vendor.nab_resolver.errors import (
    ResolutionError,
    ResolutionInvariantError,
    ResolutionLimitError,
    ResolutionStalledError,
)

from pip._internal.exceptions import InstallationError
from pip._internal.index.package_finder import PackageFinder
from pip._internal.operations.prepare import RequirementPreparer
from pip._internal.req.constructors import install_req_from_line
from pip._internal.resolution.nab import resolver as resolver_module
from pip._internal.resolution.nab.base import CandidateSourcesChanged
from pip._internal.resolution.nab.catalogue import (
    CatalogueCandidate,
    PipCandidateCatalogue,
)
from pip._internal.resolution.nab.resolver import Resolver


@pytest.fixture
def resolver(preparer: RequirementPreparer, finder: PackageFinder) -> Resolver:
    return Resolver(
        preparer=preparer,
        finder=finder,
        wheel_cache=None,
        make_install_req=install_req_from_line,
        use_user_site=False,
        ignore_dependencies=False,
        only_dependencies=False,
        ignore_installed=False,
        ignore_requires_python=False,
        force_reinstall=False,
        upgrade_strategy="to-satisfy-only",
    )


def test_resolver_reports_exhausted_work_budget(
    resolver: Resolver, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(resolver_module, "DEFAULT_MAX_ITERATIONS", 0)
    collected = resolver.factory.collect_root_requirements(
        [install_req_from_line("probe")]
    )

    with pytest.raises(InstallationError) as failure:
        resolver._resolve(collected)

    assert isinstance(failure.value.__cause__, ResolutionLimitError)


def test_source_change_during_listing_uses_the_last_round(
    resolver: Resolver, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(resolver_module, "DEFAULT_MAX_ITERATIONS", 1)
    listings: list[str] = []

    def list_candidates(
        catalogue: PipCandidateCatalogue, package: str
    ) -> tuple[CatalogueCandidate, ...]:
        listings.append(package)
        if len(listings) == 1:
            catalogue.factory.source_epoch += 1
            raise CandidateSourcesChanged("Found a new source")

        return ()

    monkeypatch.setattr(PipCandidateCatalogue, "read_choices", list_candidates)
    collected = resolver.factory.collect_root_requirements(
        [install_req_from_line("probe")]
    )

    with pytest.raises(InstallationError) as failure:
        resolver._resolve(collected)

    assert listings == ["probe"]
    assert isinstance(failure.value.__cause__, ResolutionLimitError)


@pytest.mark.parametrize(
    "error_type",
    [
        ResolutionError,
        IncompleteAdmissionError,
        ResolutionLimitError,
        ResolutionStalledError,
        ResolutionInvariantError,
    ],
)
def test_terminal_errors_do_not_restart_after_source_discovery(
    resolver: Resolver,
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[ResolutionError],
) -> None:
    attempts = 0
    original = error_type("analysis interrupted")

    def stop(
        catalogue: PipCandidateCatalogue, *_args: object, **_kwargs: object
    ) -> None:
        nonlocal attempts
        attempts += 1
        catalogue.factory.source_epoch += 1
        raise original

    monkeypatch.setattr(PipCandidateCatalogue, "solve", stop)
    collected = resolver.factory.collect_root_requirements([])

    with pytest.raises(InstallationError, match="analysis interrupted") as failure:
        resolver._resolve(collected)

    assert attempts == 1
    assert failure.value.__cause__ is original
