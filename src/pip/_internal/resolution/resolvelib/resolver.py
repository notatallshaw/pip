from __future__ import annotations

import os

from pip._vendor.resolvelib import BaseReporter, ResolutionImpossible, ResolutionTooDeep
from pip._vendor.resolvelib import Resolver as RLResolver

from pip._internal.exceptions import ResolutionTooDeepError
from pip._internal.resolution.resolvelib.provider import PipProvider
from pip._internal.resolution.resolvelib.reporter import (
    PipDebuggingReporter,
    PipReporter,
)

from ..factory import CollectedRootRequirements
from ..models import Candidate, Requirement
from ..resolver import Resolution
from ..resolver import Resolver as BaseResolver


class Resolver(BaseResolver):
    def _resolve(self, collected: CollectedRootRequirements) -> Resolution:
        provider = PipProvider(
            factory=self.factory,
            constraints=collected.constraints,
            ignore_dependencies=self.ignore_dependencies,
            only_dependencies=self.only_dependencies,
            upgrade_strategy=self.upgrade_strategy,
            user_requested=collected.user_requested,
        )
        if "PIP_RESOLVER_DEBUG" in os.environ:
            reporter: BaseReporter[Requirement, Candidate, str] = PipDebuggingReporter()
        else:
            reporter = PipReporter(constraints=provider.constraints)

        resolver: RLResolver[Requirement, Candidate, str] = RLResolver(
            provider,
            reporter,
        )

        try:
            result = resolver.resolve(collected.requirements, max_rounds=200_000)
        except ResolutionImpossible as e:
            error = self.factory.get_installation_error(e.causes, collected.constraints)
            raise error from e
        except ResolutionTooDeep:
            raise ResolutionTooDeepError from None

        graph = {node: list(result.graph.iter_children(node)) for node in result.graph}
        return Resolution(result.mapping, graph)
