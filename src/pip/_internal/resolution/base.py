from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from pip._internal.req.req_install import InstallRequirement
from pip._internal.req.req_set import RequirementSet

if TYPE_CHECKING:
    from pip._vendor.packaging.version import Version

    from pip._internal.models.link import Link


InstallRequirementProvider = Callable[
    [str, InstallRequirement | None], InstallRequirement
]


def format_yanked_warning(name: str, version: Version, link: Link) -> str:
    """Identify the selected file and give the index's reason for yanking it."""
    reason = link.yanked_reason or "no reason given"
    return f"The selected file for {name} {version} was yanked: {reason}\nFile: {link}"


class BaseResolver:
    def resolve(
        self, root_reqs: list[InstallRequirement], check_supported_wheels: bool
    ) -> RequirementSet:
        raise NotImplementedError()

    def get_installation_order(
        self, req_set: RequirementSet
    ) -> list[InstallRequirement]:
        raise NotImplementedError()
