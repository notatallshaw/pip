"""Resolve native candidates with nab and prepare their installation order."""

from __future__ import annotations

import contextlib
import functools
import gc
import logging
import os
import sys
from collections import defaultdict
from collections.abc import Iterator
from typing import NamedTuple

from pip._vendor.nab_provider.catalogue.admission import IncompleteAdmissionError
from pip._vendor.nab_resolver.errors import ResolutionError
from pip._vendor.nab_resolver.resolver import DEFAULT_MAX_ITERATIONS
from pip._vendor.packaging.utils import canonicalize_name
from pip._vendor.packaging.version import Version

from pip._internal.cache import WheelCache
from pip._internal.exceptions import InstallationError
from pip._internal.index.package_finder import PackageFinder
from pip._internal.operations.prepare import RequirementPreparer
from pip._internal.req.constructors import install_req_extend_extras
from pip._internal.req.req_install import InstallRequirement
from pip._internal.req.req_set import RequirementSet
from pip._internal.resolution.base import (
    BaseResolver,
    InstallRequirementProvider,
)
from pip._internal.resolution.nab.base import (
    Candidate,
    CandidateSourcesChanged,
    Constraint,
    Requirement,
)
from pip._internal.resolution.nab.catalogue import PipCandidateCatalogue
from pip._internal.resolution.nab.factory import CollectedRootRequirements, Factory
from pip._internal.resolution.nab.reporter import (
    PipDebuggingReporter,
    PipProgressReporter,
)
from pip._internal.utils.packaging import get_requirement

logger = logging.getLogger(__name__)
_IS_CPYTHON = sys.implementation.name == "cpython"

# Cap the search by counting edges, including those between installed packages.
_MAX_ORDER_EDGE_VISITS = 100_000

DependencyGraph = dict[str | None, set[str | None]]


@contextlib.contextmanager
def _collector_paused() -> Iterator[None]:
    """Restore a collector that this context temporarily disabled."""
    # CPython still releases acyclic objects through reference counting.
    enabled = _IS_CPYTHON and gc.isenabled()
    if enabled:
        gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


class Result(NamedTuple):
    """Selected native candidates and edges used to order their installation."""

    mapping: dict[str, Candidate]
    graph: DependencyGraph
    requirements: dict[str, list[Requirement]]
    index_reinstalls: frozenset[str] = frozenset()

    def installed_version_satisfies(
        self, package: str, version: Version, constraint: Constraint | None
    ) -> bool:
        """Check original version bounds before skipping a same-version installation."""
        if constraint is not None and not constraint.specifier.contains(
            version, prereleases=True
        ):
            return False

        for requirement in self.requirements.get(package, ()):
            _, ireq = requirement.get_candidate_lookup()
            if ireq is not None and not ireq.specifier.contains(
                version, prereleases=True
            ):
                return False
        return True


class Resolver(BaseResolver):
    """Prepare native requirements, solve them with nab, and order installations."""

    _allowed_strategies = {"eager", "only-if-needed", "to-satisfy-only"}

    def __init__(
        self,
        preparer: RequirementPreparer,
        finder: PackageFinder,
        wheel_cache: WheelCache | None,
        make_install_req: InstallRequirementProvider,
        use_user_site: bool,
        ignore_dependencies: bool,
        only_dependencies: bool,
        ignore_installed: bool,
        ignore_requires_python: bool,
        force_reinstall: bool,
        upgrade_strategy: str,
        py_version_info: tuple[int, ...] | None = None,
    ):
        super().__init__()
        if upgrade_strategy not in self._allowed_strategies:
            raise InstallationError(f"Unknown upgrade strategy {upgrade_strategy!r}.")
        if ignore_dependencies and only_dependencies:
            raise InstallationError(
                "Cannot ignore dependencies and install only dependencies."
            )

        self.factory = Factory(
            finder=finder,
            preparer=preparer,
            make_install_req=make_install_req,
            wheel_cache=wheel_cache,
            use_user_site=use_user_site,
            force_reinstall=force_reinstall,
            ignore_installed=ignore_installed,
            ignore_requires_python=ignore_requires_python,
            py_version_info=py_version_info,
        )
        self.ignore_dependencies = ignore_dependencies
        self.only_dependencies = only_dependencies
        self.upgrade_strategy = upgrade_strategy
        self._result: Result | None = None

    def _resolve(self, collected: CollectedRootRequirements) -> Result:
        factory = self.factory
        reporter = (
            PipDebuggingReporter() if "PIP_RESOLVER_DEBUG" in os.environ else None
        )
        progress = PipProgressReporter()
        remaining = DEFAULT_MAX_ITERATIONS
        try_live = True
        with _collector_paused(), factory.catalogue_context():
            while True:
                epoch = factory.source_epoch
                catalogue = PipCandidateCatalogue(
                    factory,
                    collected,
                    ignore_dependencies=self.ignore_dependencies,
                    upgrade_strategy=self.upgrade_strategy,
                )
                try:
                    solution = catalogue.solve(
                        reporter,
                        max_rounds=remaining,
                        on_candidate_considered=progress.candidate_considered,
                        try_live=try_live,
                    )
                except CandidateSourcesChanged as error:
                    if factory.source_epoch == epoch:
                        raise InstallationError(str(error)) from error

                    # Listing candidates can stop a query before its first solver
                    # round. Count at least one round for the discarded attempt.
                    remaining = min(catalogue.remaining_rounds, remaining - 1)
                    # Newly observed source choices need the full admission path.
                    try_live = False
                    logger.info("%s. Checking dependencies again.", error)
                    continue
                except IncompleteAdmissionError as error:
                    raise InstallationError(
                        f"No matching installation found: {error}"
                    ) from error
                except ResolutionError as error:
                    raise InstallationError(str(error)) from error
                break

        graph: DependencyGraph = {None: set(solution.roots)}
        graph.update((name, set()) for name in solution.candidates)
        for parent, child in solution.edges:
            graph[parent].add(child)

        # Installation checks use the base project, even for a requirement with extras.
        requirements: dict[str, list[Requirement]] = defaultdict(list)
        for requirement in catalogue.iter_requirements(solution.candidates.values()):
            requirements[requirement.project_name].append(requirement)

        selected = {}
        index_reinstalls = set()
        for name, choice in solution.candidates.items():
            selected[name] = catalogue.selected_data(choice).pip_candidate
            if (
                choice.artifact is not None
                and catalogue.installed_version(name) == choice.version
            ):
                index_reinstalls.add(choice.base)

        return Result(selected, graph, requirements, frozenset(index_reinstalls))

    def resolve(
        self, root_reqs: list[InstallRequirement], check_supported_wheels: bool
    ) -> RequirementSet:
        """Prepare installation actions and merge the selected extras."""
        collected = self.factory.collect_root_requirements(root_reqs)
        result = self._result = self._resolve(collected)

        req_set = RequirementSet(check_supported_wheels=check_supported_wheels)
        # Base requirements must exist before their extras can be merged.
        for candidate in sorted(
            result.mapping.values(), key=lambda c: c.name != c.project_name
        ):
            ireq = candidate.get_install_requirement()
            if ireq is None:
                if candidate.name != candidate.project_name:
                    req = req_set.requirements.get(candidate.project_name)
                    if req is not None:
                        req_set.add_named_requirement(
                            install_req_extend_extras(
                                req, get_requirement(candidate.name).extras
                            )
                        )
                continue

            installed_dist = self.factory.get_dist_to_uninstall(candidate)
            if installed_dist is None:
                ireq.should_reinstall = False
            elif self.factory.force_reinstall:
                ireq.should_reinstall = True
            elif candidate.project_name in result.index_reinstalls:
                ireq.should_reinstall = True
            elif installed_dist.version != candidate.version or (
                str(installed_dist.version) != str(candidate.version)
                and not result.installed_version_satisfies(
                    candidate.project_name,
                    installed_dist.version,
                    collected.constraints.get(candidate.project_name),
                )
            ):
                ireq.should_reinstall = True
            elif candidate.is_editable or installed_dist.editable:
                # A matching version does not establish unchanged editable source.
                ireq.should_reinstall = True
            elif candidate.source_link and candidate.source_link.is_file:
                if (
                    candidate.source_link.is_wheel
                    and not self.factory.is_discovered_replacement(
                        candidate, installed_dist
                    )
                ):
                    # Keep the usual force-reinstall rule for a supplied wheel.
                    logger.info(
                        "%s is already installed with the same version as the "
                        "provided wheel. Use --force-reinstall to force an "
                        "installation of the wheel.",
                        ireq.name,
                    )
                    continue

                ireq.should_reinstall = True
            else:
                continue

            link = candidate.source_link
            if link and link.is_yanked:
                logger.warning(
                    "Using a yanked file for %s %s (%s): %s",
                    candidate.project_name,
                    candidate.version,
                    link.filename,
                    link.yanked_reason or "no reason given",
                )

            req_set.add_named_requirement(ireq)

        if self.only_dependencies:
            for project_name in collected.user_requested:
                req_set.requirements.pop(project_name, None)

        return req_set

    def get_installation_order(
        self, req_set: RequirementSet
    ) -> list[InstallRequirement]:
        """Order dependencies first, with arbitrary ordering when cycles remain.

        Weight calculation prunes leaves from the stored result graph in place.
        """
        result = self._result
        if result is None:
            raise InstallationError(
                "Cannot determine installation order before resolving dependencies."
            )

        if not req_set.requirements:
            return []

        weights = get_topological_weights(result.graph, set(req_set.requirements))

        sorted_items = sorted(
            req_set.requirements.items(),
            key=functools.partial(_req_set_item_sorter, weights=weights),
            reverse=True,
        )
        return [ireq for _, ireq in sorted_items]


def get_topological_weights(
    graph: DependencyGraph, requirement_keys: set[str]
) -> dict[str, int]:
    """Give higher weights to packages that should be installed first.

    Remove packages with no remaining dependencies from the graph in place,
    one layer at a time. Earlier layers receive higher weights.

    Prefer the longest path found to each remaining installation key. When
    the search reaches its edge limit, use the order in which a single
    depth-first walk finishes the remaining packages.
    """
    weights: dict[str, int] = {}
    parents: defaultdict[str | None, set[str | None]] = defaultdict(set)
    leaves: set[str] = set()
    for node, children in graph.items():
        if node is not None and not children:
            leaves.add(node)
        for child in children:
            parents[child].add(node)

    while leaves:
        weight = len(graph) - 1
        next_leaves: set[str] = set()
        for leaf in leaves:
            if leaf in requirement_keys:
                weights[leaf] = weight
            del graph[leaf]

            # Only parents of removed packages can lose their last dependency.
            for parent in parents.pop(leaf, ()):
                children = graph[parent]
                children.remove(leaf)
                if parent is not None and not children:
                    next_leaves.add(parent)
        leaves = next_leaves

    remaining = requirement_keys - weights.keys()
    if not remaining:
        return weights

    # Paths through installed packages matter only if they reach an unweighted
    # installation key. Dense cycles elsewhere have no effect on ordering.
    relevant = _paths_to_requirements(parents, remaining)

    # Keep one iterator per active path node so long cycles need no recursion.
    depths: dict[str, list[int]] = {}
    remaining_edges = _MAX_ORDER_EDGE_VISITS
    path: set[str | None] = {None}
    stack: list[tuple[str | None, Iterator[str | None]]] = [(None, iter(graph[None]))]
    while stack:
        node, remaining_children = stack[-1]
        for child in remaining_children:
            remaining_edges -= 1
            if remaining_edges == 0:
                # Partial depth scores cover only the paths seen so far.
                return weights | _finish_order_weights(graph, remaining, relevant)

            if (
                child not in relevant
                or child in path
                or (child is not None and len(depths.get(child, ())) >= 5)
            ):
                continue

            path.add(child)
            stack.append((child, iter(graph[child])))
            break
        else:
            stack.pop()
            path.remove(node)
            if node is not None and node in remaining:
                depths.setdefault(node, []).append(len(path))

    return weights | {node: max(lengths) for node, lengths in depths.items()}


def _paths_to_requirements(
    parents: defaultdict[str | None, set[str | None]], requirements: set[str]
) -> set[str | None]:
    """Find nodes on a path to any remaining installation key."""
    relevant: set[str | None] = set(requirements)
    pending: list[str | None] = list(requirements)
    while pending:
        new_parents = parents[pending.pop()] - relevant
        relevant.update(new_parents)
        pending.extend(new_parents)
    return relevant


def _finish_order_weights(
    graph: DependencyGraph,
    requirements: set[str],
    relevant: set[str | None],
) -> dict[str, int]:
    """Rank each package after visiting its dependencies once.

    An edge back to a package on the stack closes a cycle. Skip that edge.
    Edges between distinct cycles still put dependencies before dependents.
    """
    weights: dict[str, int] = {}
    # Leaves already removed have higher weights than any node left here.
    weight = len(graph) - 1
    visited: set[str | None] = {None}
    stack: list[tuple[str | None, Iterator[str | None]]] = [(None, iter(graph[None]))]
    while stack:
        node, remaining_children = stack[-1]
        for child in remaining_children:
            if child not in relevant or child in visited:
                continue

            visited.add(child)
            stack.append((child, iter(graph[child])))
            break
        else:
            stack.pop()
            if node is not None and node in requirements:
                weights[node] = weight
                weight -= 1

    return weights


def _req_set_item_sorter(
    item: tuple[str, InstallRequirement],
    weights: dict[str, int],
) -> tuple[int, str]:
    """Break equal installation weights by canonical package name."""
    name = canonicalize_name(item[0])
    return weights[name], name
