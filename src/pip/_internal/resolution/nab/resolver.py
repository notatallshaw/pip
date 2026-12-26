"""Run nab over pip's candidates and return a native install plan."""

from __future__ import annotations

import logging
import os

from pip._vendor.nab_candidates.admission import IncompleteAdmissionError
from pip._vendor.nab_resolver.errors import ResolutionError
from pip._vendor.nab_resolver.resolver import DEFAULT_MAX_ITERATIONS
from pip._vendor.packaging.version import Version

from pip._internal.exceptions import InstallationError

from ..factory import CollectedRootRequirements
from ..order import DependencyGraph
from ..reporter import report_backtracking
from ..resolver import Resolution
from ..resolver import Resolver as BaseResolver
from .catalogue import (
    CatalogueCandidate,
    PipCandidateCatalogue,
)
from .sources import CandidateSources, CandidateSourcesChanged

logger = logging.getLogger(__name__)


class Progress:
    """Count alternative versions once across extras and search restarts."""

    def __init__(self) -> None:
        self.versions: dict[str, set[Version]] = {}

    def __call__(self, candidate: CatalogueCandidate) -> None:
        versions = self.versions.setdefault(candidate.base, set())
        if candidate.version in versions:
            return

        versions.add(candidate.version)
        report_backtracking(candidate.base, len(versions) - 1)


class Resolver(BaseResolver):
    def _resolve(self, collected: CollectedRootRequirements) -> Resolution:
        debug = "PIP_RESOLVER_DEBUG" in os.environ
        progress = Progress()
        sources = CandidateSources(self.factory, collected)
        remaining = DEFAULT_MAX_ITERATIONS

        while True:
            if debug:
                logger.info("Reporter.starting()")

            catalogue = PipCandidateCatalogue(
                sources,
                ignore_dependencies=self.ignore_dependencies,
                upgrade_strategy=self.upgrade_strategy,
            )
            try:
                solution = catalogue.solve(
                    max_rounds=remaining,
                    on_candidate_considered=progress,
                    try_live=not sources.urls,
                )
            except CandidateSourcesChanged as error:
                # A new URL invalidates the solver's exclusions. A restart
                # before the first decision must still consume a round.
                remaining = min(catalogue.remaining_rounds, remaining - 1)
                logger.info("%s. Checking dependencies again.", error)
                continue
            except IncompleteAdmissionError as error:
                raise InstallationError(
                    f"No matching installation found: {error}"
                ) from error
            except ResolutionError as error:
                raise InstallationError(str(error)) from error
            break

        selected = {
            name: catalogue.selected_data(choice).pip_candidate
            for name, choice in solution.candidates.items()
        }
        if debug:
            for candidate in selected.values():
                logger.info("Reporter.pinning(%r)", candidate)

        graph: DependencyGraph = {name: [] for name in selected}
        graph[None] = list(solution.roots)
        for parent, child in solution.edges:
            graph[parent].append(child)

        return Resolution(selected, graph)
