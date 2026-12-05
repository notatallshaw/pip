"""Keep pip's finder results and dependency metadata for one resolution attempt.

    pip finder / preparer <--> catalogue <--> nab resolver
         files and metadata      exact files     decisions and version ranges

Matching versions can have different wheel metadata, and an extra must use
the same base artifact. The catalogue preserves finder order, exact file
identities, input constraints and the declarations permitting yanked files.

A new dependency URL changes the available candidates. The factory retains
its preparations, and the resolver starts a fresh catalogue with the remaining
budget. The selected requirements must still justify using that URL.
"""

from __future__ import annotations

import copy
import logging
import typing
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Final, NoReturn

from pip._vendor.nab_provider.catalogue.admission import IncompleteAdmissionError
from pip._vendor.nab_provider.catalogue.release_search import PythonFileResolution
from pip._vendor.nab_provider.catalogue.versions import (
    VersionCandidate,
    VersionCandidateCatalogue,
    is_pin,
)
from pip._vendor.nab_resolver.errors import ResolutionError, ResolutionTerminatedError
from pip._vendor.packaging.ranges import VersionRange
from pip._vendor.packaging.utils import canonicalize_name
from pip._vendor.packaging.version import Version

from pip._internal.exceptions import (
    DistributionNotFound,
    MetadataInvalid,
    UnsupportedWheel,
)
from pip._internal.models.candidate import InstallationCandidate
from pip._internal.models.link import Link
from pip._internal.req.constructors import (
    install_req_extend_extras,
    install_req_from_line,
)
from pip._internal.req.req_install import InstallRequirement
from pip._internal.resolution.nab.base import (
    Candidate as PipCandidate,
)
from pip._internal.resolution.nab.base import (
    Constraint,
    Requirement,
    RequirementCause,
)
from pip._internal.resolution.nab.candidates import (
    ExtrasCandidate,
    as_base_candidate,
)
from pip._internal.resolution.nab.factory import (
    CollectedRootRequirements,
    Factory,
)
from pip._internal.resolution.nab.reporter import PipDebuggingReporter
from pip._internal.resolution.nab.requirements import (
    RequiresPythonRequirement,
    SpecifierWithoutExtrasRequirement,
)
from pip._internal.utils.packaging import get_requirement

if TYPE_CHECKING:
    from typing_extensions import override

    from pip._vendor.nab_provider.catalogue.resolution import CandidateSelection
    from pip._vendor.packaging.requirements import Requirement as PinDeclaration

else:
    override = getattr(typing, "override", lambda method: method)

logger = logging.getLogger(__name__)
_UNRESTRICTED = VersionRange.full()


class CatalogueCandidate(VersionCandidate):
    """Keep concrete finder files distinct at the same version."""

    __slots__ = ("artifact", "origin", "source_key")
    __record_fields__ = (*VersionCandidate.__slots__, "artifact", "source_key")
    __record_init_fields__ = (
        "package",
        "version",
        "yanked",
        "artifact",
        "origin",
        "source_key",
    )

    artifact: Final[InstallationCandidate | None]
    origin: PipCandidate | None
    source_key: Final[tuple[Link, bool, bool] | None]

    def __init__(
        self,
        package: str,
        version: Version,
        *,
        yanked: bool,
        artifact: InstallationCandidate | None = None,
        origin: PipCandidate | None = None,
        source_key: tuple[Link, bool, bool] | None = None,
    ) -> None:
        super().__init__(package, version, yanked=yanked)
        self.artifact = artifact
        self.origin = origin
        self.source_key = source_key

    @override
    def _comparison_values(self) -> tuple[object, ...]:
        """Include both the release label and the concrete file identity."""
        return (
            self.package,
            self.label,
            self.yanked,
            self.artifact,
            self.source_key,
        )


class CandidateMetadata:
    """Keep a pip candidate with its dependency declarations."""

    __slots__ = ("pip_candidate", "requirements", "dependencies", "pins")

    pip_candidate: PipCandidate
    requirements: tuple[Requirement, ...]
    dependencies: dict[str, VersionRange]
    pins: tuple[PinDeclaration, ...]

    def __init__(
        self,
        pip_candidate: PipCandidate,
        requirements: tuple[Requirement, ...],
        dependencies: dict[str, VersionRange],
        pins: tuple[PinDeclaration, ...],
    ) -> None:
        self.pip_candidate = pip_candidate
        self.requirements = requirements
        self.dependencies = dependencies
        self.pins = pins

    @property
    def original_requirements(self) -> tuple[Requirement, ...]:
        if isinstance(self.pip_candidate, ExtrasCandidate):
            # Extras emit one synthetic base equality before their metadata.
            assert self.requirements
            assert (
                self.requirements[0].get_candidate_lookup()[0]
                is self.pip_candidate.base
            )
            return self.requirements[1:]

        return self.requirements


class PipCandidateCatalogue(
    VersionCandidateCatalogue[CatalogueCandidate, CandidateMetadata]
):
    """Adapt Pip candidates to Nab's prepared solver."""

    def __init__(
        self,
        factory: Factory,
        collected: CollectedRootRequirements,
        *,
        ignore_dependencies: bool,
        upgrade_strategy: str,
    ) -> None:
        super().__init__(unavailable_reason="required metadata is unavailable")
        self.factory = factory
        self.ignore_dependencies = ignore_dependencies
        self.collected = collected
        self.upgrade_all = upgrade_strategy == "eager"
        self.upgrade_projects = (
            collected.user_requested
            if upgrade_strategy == "only-if-needed"
            else frozenset()
        )

        python = factory.python_candidate
        self.python_choice = CatalogueCandidate(
            python.name, python.version, yanked=False
        )
        self.installations: dict[
            str, tuple[Version, Callable[[], PipCandidate]] | None
        ] = {}
        self.rejections: list[str] = []
        self.invalid_versions: set[tuple[str, Version, bool]] = set()
        self.templates: dict[str, InstallRequirement] = {}
        self._ordered: dict[
            tuple[str, bool],
            tuple[
                VersionRange,
                tuple[CatalogueCandidate, ...],
                tuple[CatalogueCandidate, ...],
            ],
        ] = {}
        self.file_groups: dict[
            tuple[str, str, bool], tuple[CatalogueCandidate, ...]
        ] = {}

        # Preserve prepared input identities before binding any dependencies.
        self._explicit_inputs: dict[str, list[PipCandidate]] = {}
        for requirement in collected.requirements:
            candidate, _ = requirement.get_candidate_lookup()
            if candidate is not None:
                self.factory.seed_source(candidate)
                self._explicit_inputs.setdefault(requirement.project_name, []).append(
                    candidate
                )

        self.roots = self.ranges(collected.requirements, roots=True)
        self.constraints = {
            package: constraint.specifier.to_range()
            for package, constraint in collected.constraints.items()
        }

    @staticmethod
    @override
    def base_name(package: str) -> str:
        return package.partition("[")[0]

    @staticmethod
    @override
    def base_candidate(candidate: CatalogueCandidate) -> CatalogueCandidate:
        base = candidate.base
        if base == candidate.package:
            return candidate

        return CatalogueCandidate(
            base,
            candidate.version,
            yanked=candidate.yanked,
            artifact=candidate.artifact,
            origin=candidate.origin,
            source_key=candidate.source_key,
        )

    def eligible_for_upgrade(self, package: str) -> bool:
        return self.upgrade_all or self.base_name(package) in self.upgrade_projects

    def get_dependencies(self, candidate: PipCandidate) -> Iterable[Requirement]:
        return (
            requirement
            for requirement in candidate.iter_dependencies(not self.ignore_dependencies)
            if requirement is not None
        )

    def input_sources(self, package: str) -> list[PipCandidate] | None:
        """Read sources declared in requirements and constraints."""
        base = self.base_name(package)
        explicit = self._explicit_inputs.get(base)
        constraint = self.collected.constraints.get(base)
        if explicit is not None:
            return [
                candidate
                for candidate in explicit
                if constraint is None or constraint.is_satisfied_by(candidate)
            ]
        if constraint is None or not constraint.links:
            return None

        template = self.preparation_template(package) or install_req_from_line(package)
        try:
            candidates = self.factory.candidates_from_constraints(
                package, constraint, template
            )
            sources = [
                candidate
                for candidate in candidates
                if constraint.is_satisfied_by(candidate)
            ]
            for candidate in sources:
                self.factory.seed_source(candidate)
            return sources
        except UnsupportedWheel:
            return []

    def source_candidate(
        self, package: str, pip_candidate: PipCandidate
    ) -> CatalogueCandidate:
        """Keep a known source optional until its original declaration is active."""
        base = (
            pip_candidate.base
            if isinstance(pip_candidate, ExtrasCandidate)
            else pip_candidate
        )
        return CatalogueCandidate(
            package,
            base.version,
            yanked=False,
            origin=base,
            source_key=self.factory.candidate_source_key(base),
        )

    def reject_input(self, package: str) -> NoReturn:
        """Report conflicting inputs supplied by the user."""
        causes = [
            RequirementCause(req, None)
            for req in self.collected.requirements
            if req.project_name == package
        ]
        if causes:
            raise self.factory.get_input_conflict_error(
                causes, self.collected.constraints
            )
        raise DistributionNotFound(f"Conflicting fixed sources for {package}")

    def ranges(
        self, requirements: Iterable[Requirement], *, roots: bool = False
    ) -> dict[str, VersionRange]:
        """Project original requirements into version bounds."""
        ranges: dict[str, VersionRange] = {}
        for requirement in requirements:
            candidate, ireq = requirement.get_candidate_lookup()
            if candidate is not None:
                allowed = VersionRange.singleton(candidate.version)
            elif ireq is not None:
                assert ireq.link is None, "A specifier requirement cannot carry a link"
                if not roots or not isinstance(
                    requirement, SpecifierWithoutExtrasRequirement
                ):
                    self.templates.setdefault(requirement.name, ireq)
                    if roots:
                        self.templates.setdefault(requirement.project_name, ireq)
                allowed = ireq.specifier.to_range()
            else:
                allowed = VersionRange.empty()
            name = requirement.name
            if name != requirement.project_name:
                constraint = self.collected.constraints.get(requirement.project_name)
                if constraint is not None:
                    allowed &= constraint.specifier.to_range()
            ranges[name] = ranges.get(name, VersionRange.full()) & allowed
        return ranges

    def preparation_template(self, package: str) -> InstallRequirement | None:
        """Combine base provenance with the identifier's extras for preparation."""
        base, bracket, _ = package.partition("[")
        template = self.templates.get(base, self.templates.get(package))
        policy = self.collected.constraints.get(base)
        if (
            template is not None
            and policy is not None
            and not template.hash_options
            and any(policy.hash_options.values())
        ):
            template = copy.copy(template)
            template.hash_options = {
                key: list(values) for key, values in policy.hash_options.items()
            }
        if template is not None and bracket:
            return install_req_extend_extras(template, get_requirement(package).extras)
        return template

    def installed_version(self, package: str) -> Version | None:
        """Cache installed availability independently of finder versions."""
        if package not in self.installations:
            self.installations[package] = self.factory.installed_candidate_info(
                package, self.preparation_template(package)
            )
        info = self.installations[package]
        return None if info is None else info[0]

    def input_bounds(self, package: str) -> VersionRange:
        """Intersect immutable base, extras and constraint version declarations."""
        base = package.partition("[")[0]
        allowed = self.roots.get(base, VersionRange.full())
        if package != base:
            allowed &= self.roots.get(package, VersionRange.full())
        return allowed & self.constraints.get(base, VersionRange.full())

    @override
    def read_choices(self, package: str) -> tuple[CatalogueCandidate, ...]:
        """List inputs, installed choices and finder files without index metadata."""
        if package == self.python_choice.package:
            return (self.python_choice,)

        inputs = self.input_sources(package)
        if inputs is not None:
            return tuple(
                self.source_candidate(package, candidate) for candidate in inputs
            )

        artifacts = self.factory.index_candidates(package)
        available = [
            CatalogueCandidate(
                package,
                item.version,
                yanked=item.link.is_yanked,
                artifact=item,
            )
            for item in artifacts
        ]
        groups: dict[tuple[str, str, bool], list[CatalogueCandidate]] = {}
        for candidate in available:
            groups.setdefault((package, candidate.label, candidate.yanked), []).append(
                candidate
            )
        # Only competing files need a remembered finder order.
        self.file_groups.update(
            (key, tuple(values)) for key, values in groups.items() if len(values) > 1
        )
        installed = self.installed_version(package)
        if installed is not None:
            available.insert(0, CatalogueCandidate(package, installed, yanked=False))

        discovered = [
            self.source_candidate(package, candidate)
            for candidate in self.factory.observed_sources.get(
                canonicalize_name(self.base_name(package)), ()
            )
        ]
        # Keep installed self-replacements ahead of unrelated index upgrades.
        refinements = [
            candidate
            for candidate in discovered
            if candidate.source_key in self.factory.observed_self_sources
            and not self.eligible_for_upgrade(package)
        ]
        return tuple(
            refinements
            + available
            + [candidate for candidate in discovered if candidate not in refinements]
        )

    @override
    def ordered(
        self,
        package: str,
        version_range: VersionRange,
        *,
        choices: Sequence[CatalogueCandidate] | None = None,
    ) -> tuple[CatalogueCandidate, ...]:
        """Return the candidate order for this listing and range."""
        if choices is not None:
            return tuple(self._order_native_choices(package, version_range, choices))

        available = self.choices(package)
        # Keep the unrestricted order when backtracking replaces a narrower one.
        key = package, version_range == _UNRESTRICTED
        cached = self._ordered.get(key)
        if cached is not None and cached[0] == version_range and cached[1] is available:
            return cached[2]

        ordered = tuple(self._order_native_choices(package, version_range, available))
        self._ordered[key] = version_range, available, ordered
        return ordered

    def _order_native_choices(
        self,
        package: str,
        version_range: VersionRange,
        available: Sequence[CatalogueCandidate],
    ) -> list[CatalogueCandidate]:
        installed = None if package.startswith("<") else self.installed_version(package)
        result = self.order_candidates(package, version_range, available)

        # --only-final filters finder results. A named wheel can also satisfy
        # an ordinary dependency once a selected requirement authorizes its URL.
        if (
            self.factory.observed_sources
            and self.candidate_prereleases(package) is False
        ):
            result.extend(
                item
                for item in available
                if item.origin is not None
                and item.version.is_prerelease
                and item.version in version_range
            )

        if installed is None:
            return result

        same_version_choice = next(
            (
                item
                for item in available
                if not item.yanked
                and item.version == installed
                and item.label == str(installed)
                and item.version in version_range
            ),
            None,
        )
        if same_version_choice is None:
            return result

        result = [item for item in result if item != same_version_choice]
        if not self.eligible_for_upgrade(package):
            position = 0
        else:
            position = next(
                (
                    index
                    for index, item in enumerate(result)
                    if item.yanked or item.version <= same_version_choice.version
                ),
                len(result),
            )
        result.insert(position, same_version_choice)
        return result

    @override
    def candidate_prereleases(self, package: str) -> bool | None:
        return (
            None
            if package.startswith("<")
            else self.factory.catalogue_prerelease_policy(package)
        )

    @override
    def allows_metadata_lookahead(self, candidate: CatalogueCandidate) -> bool:
        """Check whether a finder artifact can supply metadata without a build."""
        artifact = candidate.artifact
        if artifact is None or artifact.link.is_wheel:
            return True

        return (
            artifact.link.metadata_file_data is not None
            and not self.factory.preparer.require_hashes
        )

    @override
    def order_candidate_batch(
        self, package: str, candidates: Sequence[CatalogueCandidate]
    ) -> list[CatalogueCandidate]:
        # Finder order includes file-format preference, not only version precedence.
        return list(candidates)

    @override
    def read_candidate(self, candidate: CatalogueCandidate) -> CandidateMetadata | None:
        """Prepare metadata after the provider admits this candidate."""
        if candidate.artifact is not None:
            group = candidate.package, candidate.label, candidate.yanked
            for preferred in self.file_groups.get(group, ()):
                if preferred == candidate:
                    break
                if self.prepare(preferred) is not None:
                    return None
        if (
            candidate.artifact is not None
            and (candidate.base, candidate.version, candidate.yanked)
            in self.invalid_versions
        ):
            return None

        # A cached rejection of the base file also rules out its extras.
        if self.facts.get(self.base_candidate(candidate), candidate) is None:
            return None

        pip_candidate = self.prepare_candidate(candidate)
        if pip_candidate is None:
            return None

        requirements = self.native_requirements(pip_candidate)
        if requirements is None:
            return None

        return self.record_metadata(candidate, pip_candidate, requirements)

    def native_requirements(
        self, candidate: PipCandidate
    ) -> tuple[Requirement, ...] | None:
        """Keep Python conflicts and stop at installed self-replacements."""
        # Check base Python support before reading extra-only dependencies.
        if isinstance(candidate, ExtrasCandidate) and not candidate.base.is_installed:
            python_requirement = self.factory.make_requires_python_requirement(
                candidate.base.dist.requires_python
            )
            if (
                python_requirement is not None
                and python_requirement.get_candidate_lookup()[0] is None
            ):
                return (
                    self.factory.make_requirement_from_candidate(candidate.base),
                    python_requirement,
                )

        requirements: list[Requirement] = []
        for requirement in self.get_dependencies(candidate):
            if (
                isinstance(requirement, RequiresPythonRequirement)
                and requirement.get_candidate_lookup()[0] is None
            ):
                # Keep the Python conflict without reading irrelevant dependencies.
                requirements.append(requirement)
                break

            subject = candidate
            if (
                isinstance(candidate, ExtrasCandidate)
                and requirement.name == candidate.base.name
            ):
                subject = candidate.base
            if (
                subject.is_installed
                and requirement.name == subject.name
                and not requirement.is_satisfied_by(subject)
            ):
                return None
            requirements.append(requirement)
        return tuple(requirements)

    def prepare_candidate(self, candidate: CatalogueCandidate) -> PipCandidate | None:
        """Prepare the chosen file or installed distribution."""
        package, version = candidate.package, candidate.version
        if package == self.python_choice.package:
            assert candidate == self.python_choice
            return self.factory.python_candidate
        if candidate.origin is not None:
            base = as_base_candidate(candidate.origin)
            assert base is not None
            extras = get_requirement(package).extras
            return (
                self.factory.make_extras_candidate(
                    base,
                    frozenset(extras),
                    comes_from=self.preparation_template(package),
                )
                if extras
                else base
            )
        if (
            candidate.artifact is None
            and not candidate.yanked
            and candidate.label == str(self.installed_version(package))
        ):
            info = self.installations[package]
            assert info is not None
            return info[1]()

        artifact = candidate.artifact
        assert artifact is not None
        try:
            return self.factory.prepare_index_candidate(
                package, artifact, self.preparation_template(package)
            )
        except MetadataInvalid as error:
            logger.warning(
                "Ignoring version %s of %s since it has invalid metadata:\n"
                "%s\n"
                "Please use pip<24.1 if you need to use this version.",
                version,
                error.ireq.name,
                error,
            )
            self.rejections.append(str(error))
            self.invalid_versions.add(
                (candidate.base, candidate.version, candidate.yanked)
            )
            self.facts[self.base_candidate(candidate)] = None
            return None

    def selection_is_admitted(self, selected: Mapping[str, CatalogueCandidate]) -> bool:
        """Check pip's requirements, policy and source authority for the plan."""
        requirements: dict[str, list[Requirement]] = defaultdict(list)
        for requirement in self.iter_requirements(selected.values()):
            requirements[requirement.name].append(requirement)

        for package, choice in selected.items():
            pip_candidate = self.selected_data(choice).pip_candidate
            constraint = self.collected.constraints.get(choice.base)
            if not all(
                self.requirement_is_satisfied_by(requirement, pip_candidate)
                for requirement in requirements.get(package, ())
            ):
                return False
            if constraint is not None and not constraint.is_satisfied_by(pip_candidate):
                return False
            if (
                choice.origin is None
                and pip_candidate.version.is_prerelease
                and not self.factory.catalogue_prerelease_admitted(
                    pip_candidate, requirements, constraint or Constraint.empty()
                )
            ):
                return False

        return self.sources_are_admitted(selected)

    def requirement_is_satisfied_by(
        self, requirement: Requirement, pip_candidate: PipCandidate
    ) -> bool:
        if not requirement.is_satisfied_by(pip_candidate):
            return False

        required, _ = requirement.get_candidate_lookup()
        if required is None or required.source_link is None:
            return True

        # Native link equality does not distinguish index and direct provenance.
        required_source = self.factory.candidate_source_key(required)
        return required_source == self.factory.candidate_source_key(pip_candidate)

    def sources_are_admitted(self, selected: Mapping[str, CatalogueCandidate]) -> bool:
        """Check source authority along rooted dependency paths."""
        # Nab passes the reachable selection. Only inputs and discovered sources
        # need a second walk to establish their authority.
        if all(choice.origin is None for choice in selected.values()):
            return True

        # Input requirements seed the rooted dependency walk.
        rooted_requirements: dict[str, list[Requirement]] = {}
        for requirement in self.collected.requirements:
            rooted_requirements.setdefault(requirement.name, []).append(requirement)
        demanded_packages = set(rooted_requirements)
        admitted_packages: set[str] = set()
        pending = dict(selected)

        while pending:
            pending_count = len(pending)
            for package, choice in tuple(pending.items()):
                if package not in demanded_packages:
                    continue

                data = self.selected_data(choice)
                # An admitted base authorizes extras of that same artifact.
                if choice.origin is not None and (
                    choice.base not in admitted_packages
                    or selected.get(choice.base) != self.base_candidate(choice)
                ):
                    declarations = tuple(rooted_requirements.get(package, ()))
                    if package != choice.base:
                        declarations += tuple(rooted_requirements.get(choice.base, ()))
                    if not self.source_is_admitted(
                        choice, data.pip_candidate, declarations
                    ):
                        continue

                admitted_packages.add(package)

                # Synthetic extras equality adds demand, never source authority.
                demanded_packages.update(
                    requirement.name for requirement in data.requirements
                )
                for requirement in data.original_requirements:
                    rooted_requirements.setdefault(requirement.name, []).append(
                        requirement
                    )
                del pending[package]

            if len(pending) == pending_count:
                return False

        return True

    def source_is_admitted(
        self,
        choice: CatalogueCandidate,
        pip_candidate: PipCandidate,
        rooted_declarations: tuple[Requirement, ...],
    ) -> bool:
        """Authorize sources from rooted declarations or installed self-replacement."""
        if choice.source_key is None:
            return True

        constraint = self.collected.constraints.get(choice.base)
        if (
            constraint is not None
            and constraint.links
            and constraint.is_satisfied_by(pip_candidate)
        ):
            return True

        for requirement in rooted_declarations:
            subject = (
                pip_candidate.base
                if isinstance(pip_candidate, ExtrasCandidate)
                and requirement.name == pip_candidate.base.name
                else pip_candidate
            )
            required, _ = requirement.get_candidate_lookup()
            if required is not None and self.requirement_is_satisfied_by(
                requirement, subject
            ):
                return True

        if (
            choice.source_key not in self.factory.observed_self_sources
            or not rooted_declarations
        ):
            return False

        # The replacement's own metadata cannot disqualify its installed subject.
        info = self.factory.installed_candidate_info(
            choice.base, self.preparation_template(choice.base)
        )
        if info is None:
            return False

        installed_base = as_base_candidate(info[1]())
        assert installed_base is not None
        installed = (
            self.factory.make_extras_candidate(installed_base, pip_candidate.extras)
            if isinstance(pip_candidate, ExtrasCandidate)
            else installed_base
        )
        if constraint is not None and not constraint.is_satisfied_by(installed_base):
            return False

        for requirement in rooted_declarations:
            subject = (
                installed_base if requirement.name == installed_base.name else installed
            )
            if not self.requirement_is_satisfied_by(requirement, subject):
                return False

        return True

    def record_metadata(
        self,
        candidate: CatalogueCandidate,
        pip_candidate: PipCandidate,
        requirements: tuple[Requirement, ...],
    ) -> CandidateMetadata:
        """Retain one prepared identity and its original dependency declarations."""
        ranges = self.ranges(
            requirement
            for requirement in requirements
            if not isinstance(pip_candidate, ExtrasCandidate)
            or requirement.get_candidate_lookup()[0] is not pip_candidate.base
        )
        if isinstance(pip_candidate, ExtrasCandidate):
            ranges[pip_candidate.base.name] = VersionRange.singleton(
                pip_candidate.version
            )
        pins = []
        for requirement in requirements:
            _, ireq = requirement.get_candidate_lookup()
            if ireq is not None and ireq.req is not None and is_pin(ireq.req):
                pins.append(ireq.req)
        data = CandidateMetadata(pip_candidate, requirements, ranges, tuple(pins))
        self.facts[candidate] = data
        if candidate.artifact is not None:
            self.reject_later_files(candidate)

        if isinstance(pip_candidate, ExtrasCandidate):
            underlying = self.base_candidate(candidate)
            if underlying not in self.facts:
                base_requirements = self.native_requirements(pip_candidate.base)
                if base_requirements is None:
                    self.facts[underlying] = None
                else:
                    self.record_metadata(
                        underlying, pip_candidate.base, base_requirements
                    )
        return data

    def reject_later_files(self, candidate: CatalogueCandidate) -> None:
        """Reject later finder files after this file's metadata succeeded."""
        group = candidate.package, candidate.label, candidate.yanked
        files = iter(self.file_groups.get(group, ()))
        for alternative in files:
            if alternative == candidate:
                break
        for alternative in files:
            if alternative not in self.unavailable:
                self.facts.setdefault(alternative, None)

    def selected_data(self, candidate: CatalogueCandidate) -> CandidateMetadata:
        data = self.facts[candidate]
        assert data is not None
        return data

    def exact_dependencies(
        self, candidate: CatalogueCandidate
    ) -> tuple[CatalogueCandidate, ...]:
        """Map pip's cached bindings to exact candidate identities."""
        data = self.selected_data(candidate)
        dependencies = []
        for requirement in data.requirements:
            required, _ = requirement.get_candidate_lookup()
            if required is None:
                continue

            # Preserve the finder identity for self edges and extra-to-base edges.
            if required is data.pip_candidate:
                dependencies.append(candidate)
            elif (
                isinstance(data.pip_candidate, ExtrasCandidate)
                and required is data.pip_candidate.base
            ):
                dependencies.append(self.base_candidate(candidate))
            elif required is self.factory.python_candidate:
                # The interpreter has one candidate at the target version, already
                # present in the dependency ranges.
                continue
            else:
                dependencies.append(self.source_candidate(required.name, required))
        return tuple(dependencies)

    def preferred_candidate(self, package: str) -> CatalogueCandidate | None:
        """Prefer a fixed input, an installed choice, or its requested replacement."""
        if package == self.python_choice.package:
            return self.python_choice

        base = self.base_name(package)
        explicit = self._explicit_inputs.get(base)
        if explicit is not None:
            return self.source_candidate(package, explicit[0])

        constraint = self.collected.constraints.get(base)
        if constraint is not None and constraint.links:
            return None

        installed = self.installed_version(package)
        if installed is None or self.eligible_for_upgrade(package):
            return None

        if package in self.roots:
            allowed = self.input_bounds(package)
            if installed not in allowed:
                # Validate one replacement alongside the installed dependencies
                # before opening their index listings.
                return next(
                    (
                        choice
                        for choice in self.ordered(package, allowed)
                        if not choice.yanked
                    ),
                    None,
                )

        return CatalogueCandidate(package, installed, yanked=False)

    def solve(
        self,
        reporter: PipDebuggingReporter | None = None,
        *,
        max_rounds: int | None = None,
        on_candidate_considered: Callable[[CatalogueCandidate], None] | None = None,
        try_live: bool = False,
    ) -> CandidateSelection[CatalogueCandidate]:
        if reporter is not None:
            reporter.starting()

        for package, allowed in self.roots.items():
            if (allowed & self.constraints.get(package, VersionRange.full())).is_empty:
                self.reject_input(package.partition("[")[0])

        declarations = []
        for requirement in self.collected.requirements:
            _, ireq = requirement.get_candidate_lookup()
            if ireq is not None and ireq.req is not None:
                declarations.append(ireq.req)
        declarations.extend(
            get_requirement(name + str(constraint.specifier))
            for name, constraint in self.collected.constraints.items()
        )

        session = PythonFileResolution.from_catalogue(
            self,
            self.roots,
            tuple(req for req in declarations if is_pin(req)),
            self.constraints,
            refresh_incomplete=True,
            selection_policy=self.selection_is_admitted,
            preferred_candidate=self.preferred_candidate,
            max_rounds=max_rounds,
            on_candidate_considered=on_candidate_considered,
            exact_dependencies=self.exact_dependencies,
            try_live=try_live,
        )
        try:
            result = session.solve()
        except (ResolutionTerminatedError, IncompleteAdmissionError):
            raise
        except ResolutionError as error:
            # Only a failed search needs to translate proof clauses for pip.
            from pip._internal.resolution.nab.errors import catalogue_installation_error

            raise catalogue_installation_error(error, session.provider, self) from error
        finally:
            self.remaining_rounds = session.remaining_rounds

        if reporter is not None:
            for choice in result.candidates.values():
                reporter.pinning(self.selected_data(choice).pip_candidate)
        return result

    def iter_requirements(
        self, selected: Iterable[CatalogueCandidate]
    ) -> Iterator[Requirement]:
        """Yield original requirements, including each extra's base requirement."""
        yield from self.collected.requirements
        for choice in selected:
            yield from self.selected_data(choice).requirements
