import pytest

from pip._internal.req.constructors import install_req_from_line
from pip._internal.resolution.nab.base import Candidate, Requirement
from pip._internal.resolution.nab.catalogue import PipCandidateCatalogue
from pip._internal.resolution.nab.factory import Factory

from tests.lib import TestData


def candidates_for(factory: Factory, spec: str) -> tuple[Requirement, list[Candidate]]:
    collected = factory.collect_root_requirements([install_req_from_line(spec)])
    (requirement,) = collected.requirements
    catalogue = PipCandidateCatalogue(
        factory,
        collected,
        ignore_dependencies=False,
        upgrade_strategy="to-satisfy-only",
    )
    candidates = []
    for choice in catalogue.ordered(
        requirement.name, catalogue.input_bounds(requirement.name)
    ):
        native = catalogue.prepare_candidate(choice)
        if native is not None:
            candidates.append(native)
    return requirement, candidates


@pytest.mark.parametrize(
    "spec, as_url, name, match_count",
    [
        pytest.param("simple", False, "simple", 3, id="unrestricted"),
        pytest.param("simple>1.0", False, "simple", 2, id="bounds"),
        pytest.param(
            "simplewheel-1.0-py2.py3-none-any.whl",
            False,
            "simplewheel",
            1,
            id="wheel-path",
        ),
        pytest.param(
            "simplewheel-1.0-py2.py3-none-any.whl",
            True,
            "simplewheel",
            1,
            id="wheel-url",
        ),
        pytest.param("simple-1.0.tar.gz", False, "simple", 1, id="sdist-path"),
        pytest.param("simple-1.0.tar.gz", True, "simple", 1, id="sdist-url"),
    ],
)
def test_finder_returns_candidates_for_the_requirement(
    factory: Factory,
    data: TestData,
    spec: str,
    as_url: bool,
    name: str,
    match_count: int,
) -> None:
    if spec.endswith((".whl", ".tar.gz")):
        artifact = data.packages / spec
        spec = artifact.as_uri() if as_url else str(artifact)

    requirement, candidates = candidates_for(factory, spec)

    assert requirement.name == name
    assert len(candidates) == match_count
    assert all(requirement.is_satisfied_by(candidate) for candidate in candidates)


def test_new_resolver_full_resolve(factory: Factory) -> None:
    collected = factory.collect_root_requirements(
        [install_req_from_line("simplewheel")]
    )
    catalogue = PipCandidateCatalogue(
        factory,
        collected,
        ignore_dependencies=False,
        upgrade_strategy="to-satisfy-only",
    )

    solution = catalogue.solve()
    assert set(solution.candidates) == {"simplewheel"}
    assert str(solution.candidates["simplewheel"].version) == "2.0"
