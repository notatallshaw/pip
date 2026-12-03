from pip._vendor.packaging.ranges import VersionRange
from pip._vendor.packaging.specifiers import SpecifierSet
from pip._vendor.packaging.version import Version

from pip._internal.req.constructors import install_req_from_line
from pip._internal.resolution.nab.catalogue import (
    CatalogueCandidate,
    PipCandidateCatalogue,
)
from pip._internal.resolution.nab.factory import Factory

from tests.lib import TestData


def catalogue(factory: Factory) -> PipCandidateCatalogue:
    return PipCandidateCatalogue(
        factory,
        factory.collect_root_requirements([]),
        ignore_dependencies=False,
        upgrade_strategy="to-satisfy-only",
    )


def test_unchanged_listing_reuses_immutable_order(factory: Factory) -> None:
    owner = catalogue(factory)
    newest, older = (
        CatalogueCandidate("probe", Version(version), yanked=False)
        for version in ("2", "1")
    )
    owner.candidates["probe"] = newest, older
    allowed = VersionRange.full()

    result = owner.ordered("probe", allowed)
    assert result == (newest, older)
    assert owner.ordered("probe", allowed) is result


def test_input_source_results_remain_caller_owned(
    factory: Factory, data: TestData
) -> None:
    wheel = data.packages / "simplewheel-2.0-1-py2.py3-none-any.whl"
    owner = PipCandidateCatalogue(
        factory,
        factory.collect_root_requirements([install_req_from_line(str(wheel))]),
        ignore_dependencies=False,
        upgrade_strategy="to-satisfy-only",
    )

    sources = owner.input_sources("simplewheel")
    assert sources is not None
    source = sources.pop()

    assert owner.input_sources("simplewheel") == [source]


def test_explicit_subset_does_not_replace_complete_order(factory: Factory) -> None:
    owner = catalogue(factory)
    newest, older = (
        CatalogueCandidate("probe", Version(version), yanked=False)
        for version in ("2", "1")
    )
    owner.candidates["probe"] = newest, older
    allowed = VersionRange.full()

    assert owner.ordered("probe", allowed) == (newest, older)
    assert owner.ordered("probe", allowed, choices=(older,)) == (older,)
    assert owner.ordered("probe", allowed) == (newest, older)


def test_replaced_snapshot_is_ordered_afresh(factory: Factory) -> None:
    owner = catalogue(factory)
    newest, older = (
        CatalogueCandidate("probe", Version(version), yanked=False)
        for version in ("2", "1")
    )
    owner.candidates["probe"] = newest, older
    allowed = VersionRange.full()
    assert owner.ordered("probe", allowed) == (newest, older)

    owner.candidates["probe"] = (older,)
    assert owner.ordered("probe", allowed) == (older,)


def test_original_version_labels_and_bounds_remain_distinct(factory: Factory) -> None:
    owner = catalogue(factory)
    short, long = (
        CatalogueCandidate("probe", Version(version), yanked=False)
        for version in ("1", "1.0")
    )
    owner.candidates["probe"] = short, long

    assert owner.ordered("probe", SpecifierSet("===1").to_range()) == (short,)
    assert owner.ordered("probe", SpecifierSet("===1.0").to_range()) == (long,)
    assert not owner.ordered("probe", SpecifierSet(">=2").to_range())
    assert owner.ordered("probe", VersionRange.full()) == (short, long)
