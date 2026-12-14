from __future__ import annotations

import contextlib
import gc
import sys
from collections.abc import Generator

import pytest

from pip._vendor.nab_candidates.admission import IncompleteAdmissionError
from pip._vendor.nab_resolver.errors import (
    ResolutionError,
    ResolutionInvariantError,
    ResolutionLimitError,
)
from pip._vendor.packaging.utils import canonicalize_name

from pip._internal.exceptions import InstallationError
from pip._internal.req.constructors import install_req_from_line
from pip._internal.req.req_set import RequirementSet
from pip._internal.resolution.nab import resolver as resolver_module
from pip._internal.resolution.nab.base import CandidateSourcesChanged
from pip._internal.resolution.nab.catalogue import (
    CatalogueCandidate,
    PipCandidateCatalogue,
)
from pip._internal.resolution.nab.resolver import (
    DependencyGraph,
    Resolver,
    Result,
    get_topological_weights,
)


def _make_graph(
    edges: list[tuple[str | None, str | None]],
) -> DependencyGraph:
    """Build graph from edge declarations."""

    graph: DependencyGraph = {}
    for parent, child in edges:
        parent = canonicalize_name(parent) if parent is not None else None
        child = canonicalize_name(child) if child is not None else None
        for v in (parent, child):
            if v not in graph:
                graph[v] = set()
        graph[parent].add(child)
    return graph


@pytest.mark.parametrize(
    "edges, ordered_reqs",
    [
        (
            [(None, "require-simple"), ("require-simple", "simple")],
            ["simple==3.0", "require-simple==1.0"],
        ),
        (
            [(None, "meta"), ("meta", "simple"), ("meta", "simple2")],
            ["simple2==3.0", "simple==3.0", "meta==1.0"],
        ),
        (
            [
                (None, "toporequires"),
                (None, "toporequires2"),
                (None, "toporequires3"),
                (None, "toporequires4"),
                ("toporequires2", "toporequires"),
                ("toporequires3", "toporequires"),
                ("toporequires4", "toporequires"),
                ("toporequires4", "toporequires2"),
                ("toporequires4", "toporequires3"),
            ],
            [
                "toporequires==0.0.1",
                "toporequires3==0.0.1",
                "toporequires2==0.0.1",
                "toporequires4==0.0.1",
            ],
        ),
    ],
)
def test_new_resolver_get_installation_order(
    resolver: Resolver,
    edges: list[tuple[str | None, str | None]],
    ordered_reqs: list[str],
) -> None:
    graph = _make_graph(edges)

    resolver._result = Result({}, graph, {})

    reqset = RequirementSet()
    for r in ordered_reqs:
        reqset.add_named_requirement(install_req_from_line(r))

    ireqs = resolver.get_installation_order(reqset)
    req_strs = [str(r.req) for r in ireqs]
    assert req_strs == ordered_reqs


@pytest.mark.parametrize(
    "name, edges, requirement_keys, expected_weights",
    [
        (
            # From https://github.com/pypa/pip/pull/8127#discussion_r414564664
            "deep second edge",
            [
                (None, "one"),
                (None, "two"),
                ("one", "five"),
                ("two", "three"),
                ("three", "four"),
                ("four", "five"),
            ],
            {"one", "two", "three", "four", "five"},
            {"five": 5, "four": 4, "one": 4, "three": 2, "two": 1},
        ),
        (
            "linear",
            [
                (None, "one"),
                ("one", "two"),
                ("two", "three"),
                ("three", "four"),
                ("four", "five"),
            ],
            {"one", "two", "three", "four", "five"},
            {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5},
        ),
        (
            "linear AND restricted",
            [
                (None, "one"),
                ("one", "two"),
                ("two", "three"),
                ("three", "four"),
                ("four", "five"),
            ],
            {"one", "three", "five"},
            {"one": 1, "three": 3, "five": 5},
        ),
        (
            "linear AND root -> two",
            [
                (None, "one"),
                ("one", "two"),
                ("two", "three"),
                ("three", "four"),
                ("four", "five"),
                (None, "two"),
            ],
            {"one", "two", "three", "four", "five"},
            {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5},
        ),
        (
            "linear AND root -> three",
            [
                (None, "one"),
                ("one", "two"),
                ("two", "three"),
                ("three", "four"),
                ("four", "five"),
                (None, "three"),
            ],
            {"one", "two", "three", "four", "five"},
            {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5},
        ),
        (
            "linear AND root -> four",
            [
                (None, "one"),
                ("one", "two"),
                ("two", "three"),
                ("three", "four"),
                ("four", "five"),
                (None, "four"),
            ],
            {"one", "two", "three", "four", "five"},
            {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5},
        ),
        (
            "linear AND root -> five",
            [
                (None, "one"),
                ("one", "two"),
                ("two", "three"),
                ("three", "four"),
                ("four", "five"),
                (None, "five"),
            ],
            {"one", "two", "three", "four", "five"},
            {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5},
        ),
        (
            "linear AND one -> four",
            [
                (None, "one"),
                ("one", "two"),
                ("two", "three"),
                ("three", "four"),
                ("four", "five"),
                ("one", "four"),
            ],
            {"one", "two", "three", "four", "five"},
            {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5},
        ),
        (
            "linear AND two -> four",
            [
                (None, "one"),
                ("one", "two"),
                ("two", "three"),
                ("three", "four"),
                ("four", "five"),
                ("two", "four"),
            ],
            {"one", "two", "three", "four", "five"},
            {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5},
        ),
        (
            "linear AND four -> one (cycle)",
            [
                (None, "one"),
                ("one", "two"),
                ("two", "three"),
                ("three", "four"),
                ("four", "five"),
                ("four", "one"),
            ],
            {"one", "two", "three", "four", "five"},
            {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5},
        ),
        (
            "linear AND four -> two (cycle)",
            [
                (None, "one"),
                ("one", "two"),
                ("two", "three"),
                ("three", "four"),
                ("four", "five"),
                ("four", "two"),
            ],
            {"one", "two", "three", "four", "five"},
            {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5},
        ),
        (
            "linear AND four -> three (cycle)",
            [
                (None, "one"),
                ("one", "two"),
                ("two", "three"),
                ("three", "four"),
                ("four", "five"),
                ("four", "three"),
            ],
            {"one", "two", "three", "four", "five"},
            {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5},
        ),
        (
            "linear AND four -> three (cycle) AND restricted 1-2-3",
            [
                (None, "one"),
                ("one", "two"),
                ("two", "three"),
                ("three", "four"),
                ("four", "five"),
                ("four", "three"),
            ],
            {"one", "two", "three"},
            {"one": 1, "two": 2, "three": 3},
        ),
        (
            "linear AND four -> three (cycle) AND restricted 4-5",
            [
                (None, "one"),
                ("one", "two"),
                ("two", "three"),
                ("three", "four"),
                ("four", "five"),
                ("four", "three"),
            ],
            {"four", "five"},
            {"four": 4, "five": 5},
        ),
    ],
)
def test_new_resolver_topological_weights(
    name: str,
    edges: list[tuple[str | None, str | None]],
    requirement_keys: set[str],
    expected_weights: dict[str | None, int],
) -> None:
    graph = _make_graph(edges)

    weights = get_topological_weights(graph, requirement_keys)
    assert weights == expected_weights


def test_topological_weights_handles_a_cycle_beyond_the_recursion_limit() -> None:
    names = [f"package-{index}" for index in range(sys.getrecursionlimit() + 1)]
    edges = zip(names, [*names[1:], names[0]], strict=True)
    graph = _make_graph([(None, names[0]), *edges])

    weights = get_topological_weights(graph, set(names))

    assert weights == {name: depth for depth, name in enumerate(names, 1)}


def test_topological_weights_skips_cycles_unrelated_to_installation() -> None:
    class ObservedGraph(dict[str | None, set[str | None]]):
        expanded: set[str | None]

        def __getitem__(self, node: str | None) -> set[str | None]:
            self.expanded.add(node)
            return super().__getitem__(node)

    graph = ObservedGraph(
        _make_graph(
            [
                (None, "unrelated"),
                ("unrelated", "unrelated"),
                (None, "installed"),
                ("installed", "new"),
                ("new", "installed"),
            ]
        )
    )
    graph.expanded = set()

    weights = get_topological_weights(graph, {"new"})

    assert weights == {"new": 2}
    assert graph.expanded == {None, "installed", "new"}


def test_install_shared_cycle_before_all_its_dependents() -> None:
    # The shared package can be reached through many paths of different lengths.
    graph = _make_graph(
        [
            (None, "app"),
            ("shared", "shared"),
            *(("app", f"dep-{i}") for i in range(10)),
            *((f"dep-{i}", "shared") for i in range(10)),
            *((f"dep-{i}", f"dep-{i + 1}") for i in range(9)),
        ]
    )

    weights = get_topological_weights(graph, {"app", "shared", "dep-9"})

    assert weights["shared"] > weights["dep-9"] > weights["app"]


def test_install_dependencies_of_the_whole_cycle_first() -> None:
    # Both new packages depend on both libraries through the installed hub.
    graph = _make_graph(
        [
            (None, "hub"),
            ("hub", "left"),
            ("hub", "right"),
            ("left", "hub"),
            ("right", "hub"),
            ("left", "lib-a"),
            ("right", "lib-b"),
            ("lib-a", "lib-a"),
            ("lib-b", "lib-b"),
        ]
    )

    weights = get_topological_weights(graph, {"left", "right", "lib-a", "lib-b"})

    assert min(weights["lib-a"], weights["lib-b"]) > max(
        weights["left"], weights["right"]
    )


def test_install_dependencies_before_a_cycle_and_the_cycle_before_its_parent() -> None:
    graph = _make_graph(
        [
            (None, "app"),
            ("app", "a"),
            ("a", "b"),
            ("b", "a"),
            ("b", "leaf"),
        ]
    )

    weights = get_topological_weights(graph, {"app", "a", "b", "leaf"})

    assert sorted(weights, key=weights.__getitem__, reverse=True) == [
        "leaf",
        "b",
        "a",
        "app",
    ]


@pytest.mark.parametrize(
    "cpython, enabled",
    [
        pytest.param(False, True, id="non-cpython"),
        pytest.param(True, False, id="already-disabled"),
    ],
)
def test_collector_state_survives_success_and_failure(
    monkeypatch: pytest.MonkeyPatch, cpython: bool, enabled: bool
) -> None:
    original = gc.isenabled()
    monkeypatch.setattr(resolver_module, "_IS_CPYTHON", cpython)
    (gc.enable if enabled else gc.disable)()
    try:
        with resolver_module._collector_paused():
            assert gc.isenabled() == (enabled and not cpython)
        assert gc.isenabled() == enabled
    finally:
        (gc.enable if original else gc.disable)()


@pytest.mark.parametrize("failure", [False, True])
def test_real_resolution_restores_collection_after_its_factory_context(
    resolver: Resolver,
    monkeypatch: pytest.MonkeyPatch,
    failure: bool,
) -> None:
    owner = resolver.factory
    inputs = owner.collect_root_requirements([])
    factory_context = owner.catalogue_context
    observed = []

    @contextlib.contextmanager
    def context() -> Generator[None]:
        observed.append(gc.isenabled())
        with factory_context():
            if failure:
                raise RuntimeError("factory failure")

            yield

    original = gc.isenabled()
    monkeypatch.setattr(resolver_module, "_IS_CPYTHON", True)
    monkeypatch.setattr(owner, "catalogue_context", context)
    expected = pytest.raises(RuntimeError) if failure else contextlib.nullcontext()
    gc.enable()
    try:
        with expected:
            resolver._resolve(inputs)
        assert observed == [False]
        assert gc.isenabled()
    finally:
        (gc.enable if original else gc.disable)()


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
    "error_type", [ResolutionInvariantError, IncompleteAdmissionError]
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
