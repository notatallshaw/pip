from __future__ import annotations

import logging
from typing import NamedTuple

from pip._internal.cache import WheelCache
from pip._internal.index.package_finder import PackageFinder
from pip._internal.models.link import Link, links_equivalent
from pip._internal.operations.prepare import RequirementPreparer
from pip._internal.req.constructors import install_req_extend_extras
from pip._internal.req.req_install import InstallRequirement
from pip._internal.req.req_set import RequirementSet
from pip._internal.utils.packaging import get_requirement

from .base import BaseResolver, InstallRequirementProvider
from .factory import CollectedRootRequirements, Factory
from .models import Candidate
from .order import DependencyGraph, installation_order

logger = logging.getLogger(__name__)


class Resolution(NamedTuple):
    mapping: dict[str, Candidate]
    graph: DependencyGraph


class Resolver(BaseResolver):
    """Prepare root requirements and turn the chosen candidates into an install plan."""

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
        assert upgrade_strategy in self._allowed_strategies
        assert not (ignore_dependencies and only_dependencies)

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
        self._graph: DependencyGraph | None = None

    def _resolve(self, collected: CollectedRootRequirements) -> Resolution:
        raise NotImplementedError

    def resolve(
        self, root_reqs: list[InstallRequirement], check_supported_wheels: bool
    ) -> RequirementSet:
        collected = self.factory.collect_root_requirements(root_reqs)
        result = self._resolve(collected)
        self._graph = result.graph

        req_set = RequirementSet(check_supported_wheels=check_supported_wheels)

        # Process base candidates first so their extras can extend them.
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

            # Check if there is already an installation under the same name,
            # and set a flag for later stages to uninstall it, if needed.
            installed_dist = self.factory.get_dist_to_uninstall(candidate)
            if installed_dist is None:
                # There is no existing installation -- nothing to uninstall.
                ireq.should_reinstall = False
            elif (
                self.factory.force_reinstall
                or installed_dist.version != candidate.version
                or candidate.is_editable
                or installed_dist.editable
                or not ireq.is_direct
            ):
                # An index candidate only gets here if the installed distribution
                # was unsuitable, even when its version compares equal.
                ireq.should_reinstall = True
            elif (
                not ireq.user_supplied
                and candidate.source_link
                and candidate.source_link.is_wheel
            ):
                # A dependency can require a different wheel at the same version.
                origin = installed_dist.direct_url
                if origin is not None and links_equivalent(
                    Link(origin.url), candidate.source_link, ignore_hashes=True
                ):
                    continue

                ireq.should_reinstall = True
            elif candidate.source_link and candidate.source_link.is_file:
                # The incoming distribution is under file://
                if candidate.source_link.is_wheel:
                    # is a local wheel -- do nothing.
                    logger.info(
                        "%s is already installed with the same version as the "
                        "provided wheel. Use --force-reinstall to force an "
                        "installation of the wheel.",
                        ireq.name,
                    )
                    continue

                # is a local sdist or path -- reinstall
                ireq.should_reinstall = True
            else:
                continue

            link = candidate.source_link
            if link and link.is_yanked:
                msg = (
                    "The candidate selected for download or install is a "
                    "yanked version: {name!r} candidate (version {version} "
                    "at {link})\nReason for being yanked: {reason}"
                ).format(
                    name=candidate.name,
                    version=candidate.version,
                    link=link,
                    reason=link.yanked_reason or "<none given>",
                )
                logger.warning(msg)

            req_set.add_named_requirement(ireq)

        if self.only_dependencies:
            for requested in collected.user_requested:
                project_name = requested.partition("[")[0]
                req_set.requirements.pop(project_name, None)

        return req_set

    def get_installation_order(
        self, req_set: RequirementSet
    ) -> list[InstallRequirement]:
        assert self._graph is not None, "must call resolve() first"
        return installation_order(self._graph, req_set)
