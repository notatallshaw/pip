from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Literal

from pip._internal.req.req_install import InstallRequirement
from pip._internal.req.req_set import RequirementSet

if TYPE_CHECKING:
    from .legacy.resolver import Resolver as LegacyResolver
    from .nab.resolver import Resolver as NabResolver
    from .resolvelib.resolver import Resolver as ResolvelibResolver

ResolverVariant = Literal["resolvelib", "nab", "legacy"]
InstallRequirementProvider = Callable[
    [str, InstallRequirement | None], InstallRequirement
]


class BaseResolver:
    def resolve(
        self, root_reqs: list[InstallRequirement], check_supported_wheels: bool
    ) -> RequirementSet:
        raise NotImplementedError()

    def get_installation_order(
        self, req_set: RequirementSet
    ) -> list[InstallRequirement]:
        raise NotImplementedError()


def get_resolver(
    variant: ResolverVariant,
) -> type[LegacyResolver | ResolvelibResolver | NabResolver]:
    """Load only the resolver selected for this command."""
    if variant == "legacy":
        from .legacy.resolver import Resolver as LegacyResolver

        return LegacyResolver

    if variant == "nab":
        from .nab.resolver import Resolver as NabResolver

        return NabResolver

    from .resolvelib.resolver import Resolver as ResolvelibResolver

    return ResolvelibResolver
