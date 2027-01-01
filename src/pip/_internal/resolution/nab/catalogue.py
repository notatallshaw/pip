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

from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, NoReturn, overload

from pip._vendor.nab_candidates.admission import (
    IncompleteAdmissionError,
    dependency_names,
)
from pip._vendor.nab_candidates.records import record_fields, replace_record
from pip._vendor.nab_candidates.release_search import PythonFileResolution
from pip._vendor.nab_candidates.versions import (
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
    InstallationError,
    UnsupportedWheel,
)
from pip._internal.models.candidate import InstallationCandidate
from pip._internal.models.link import links_equivalent
from pip._internal.req.constructors import install_req_extend_extras
from pip._internal.req.req_install import InstallRequirement
from pip._internal.utils.packaging import get_requirement

from ..candidates import ExtrasCandidate, as_base_candidate
from ..models import Candidate as PipCandidate
from ..models import Constraint, Requirement
from ..requirements import (
    ExplicitRequirement,
    RequiresPythonRequirement,
    SpecifierWithoutExtrasRequirement,
)
from .sources import CandidateSources, SourceKey, source_key

if TYPE_CHECKING:
    from pip._vendor.nab_candidates.resolution import CandidateSelection
    from pip._vendor.packaging.requirements import Requirement as PinDeclaration

    from ..candidates import BaseCandidate


class CatalogueCandidate(VersionCandidate):
    """Keep concrete finder files distinct at the same version."""

    __slots__ = ("artifact", "origin", "source_key")
    __record_fields__ = (*record_fields(VersionCandidate), "artifact", "source_key")
    __record_init_fields__ = (
        "package",
        "version",
        "yanked",
        "artifact",
        "origin",
    )

    artifact: Final[InstallationCandidate | None]
    origin: BaseCandidate | None
    source_key: Final[SourceKey | None]

    def __init__(
        self,
        package: str,
        version: Version,
        *,
        yanked: bool,
        artifact: InstallationCandidate | None = None,
        origin: BaseCandidate | None = None,
    ) -> None:
        super().__init__(package, version, yanked=yanked)
        self.artifact = artifact
        self.origin = origin
        self.source_key = source_key(origin) if origin is not None else None

    def _comparison_values(self) -> tuple[object, ...]:
        """Include both the release label and the concrete file identity."""
        return (
            self.package,
            self.label,
            self.yanked,
            self.artifact,
            self.source_key,
        )


class _ExtraChoices(Sequence[CatalogueCandidate]):
    """Count and visit the base files in finder order, naming the requested extra."""

    def __init__(self, package: str, files: Sequence[CatalogueCandidate]) -> None:
        self.package = package
        self.files = files

    def __len__(self) -> int:
        return len(self.files)

    @overload
    def __getitem__(self, index: int) -> CatalogueCandidate: ...

    @overload
    def __getitem__(self, index: slice) -> _ExtraChoices: ...

    def __getitem__(self, index: int | slice) -> CatalogueCandidate | _ExtraChoices:
        if isinstance(index, slice):
            return _ExtraChoices(self.package, self.files[index])

        return replace_record(self.files[index], package=self.package)


@dataclass(slots=True)
class CandidateMetadata:
    """Keep the selected pip candidate and its original dependency declarations."""

    pip_candidate: PipCandidate
    requirements: tuple[Requirement, ...]
    dependencies: dict[str, VersionRange]
    pins: tuple[PinDeclaration, ...]


def pinned(requirements: Iterable[Requirement]) -> Iterator[PinDeclaration]:
    """Only original exact pins may authorize a yanked release."""
    for requirement in requirements:
        _, ireq = requirement.get_candidate_lookup()
        if ireq is not None and ireq.req is not None and is_pin(ireq.req):
            yield ireq.req


class PipCandidateCatalogue(
    VersionCandidateCatalogue[CatalogueCandidate, CandidateMetadata]
):
    """Adapt pip candidates to nab's prepared solver."""

    def __init__(
        self,
        sources: CandidateSources,
        *,
        ignore_dependencies: bool,
        upgrade_strategy: str,
    ) -> None:
        super().__init__(unavailable_reason="required metadata is unavailable")
        self.sources = sources
        self.factory = sources.factory
        self.collected = sources.collected
        self.ignore_dependencies = ignore_dependencies
        self.upgrade_all = upgrade_strategy == "eager"
        self.upgrade_projects = (
            {name.partition("[")[0] for name in self.collected.user_requested}
            if upgrade_strategy == "only-if-needed"
            else set()
        )

        python = self.factory.python_candidate
        self.python_choice = CatalogueCandidate(
            python.name, python.version, yanked=False
        )
        self.templates: dict[str, InstallRequirement] = {}
        self.file_groups: dict[tuple[str, str, bool], list[CatalogueCandidate]] = {}

        self.constraints = {
            package: constraint.specifier.to_range()
            for package, constraint in self.collected.constraints.items()
        }
        self.roots = self.ranges(self.collected.requirements, roots=True)

    def eligible_for_upgrade(self, package: str) -> bool:
        return self.upgrade_all or self.base_name(package) in self.upgrade_projects

    def input_sources(self, package: str) -> list[PipCandidate] | None:
        """Read sources declared in requirements and constraints."""
        base = self.base_name(package)
        explicit = self.sources.fixed.get(base)
        constraint = self.collected.constraints.get(base)
        if explicit is not None:
            return [
                candidate
                for candidate in explicit
                if constraint is None or constraint.is_satisfied_by(candidate)
            ]
        if constraint is None or not constraint.links:
            return None

        template = self.preparation_template(package)
        try:
            candidates = self.factory.candidates_from_constraints(
                package, constraint, template
            )
            return [
                candidate
                for candidate in candidates
                if constraint.is_satisfied_by(candidate)
            ]
        except UnsupportedWheel:
            return []

    @staticmethod
    def source_candidate(
        package: str, pip_candidate: PipCandidate
    ) -> CatalogueCandidate:
        """Keep a known source optional until its original declaration is active."""
        base = (
            pip_candidate.base
            if isinstance(pip_candidate, ExtrasCandidate)
            else as_base_candidate(pip_candidate)
        )
        if base is None:
            raise InstallationError(
                f"Could not use {pip_candidate.format_for_error()} "
                "as an installation source"
            )

        return CatalogueCandidate(
            package,
            base.version,
            yanked=False,
            origin=base,
        )

    def reject_input(self, package: str) -> NoReturn:
        """Report conflicting inputs supplied by the user."""
        causes = [
            (req, None)
            for req in self.collected.requirements
            if req.project_name == package
        ]
        if self.factory.finder.has_locked_link(package):
            files = self.factory.finder.find_all_candidates(package)
            if len(files) == 1:
                for req, parent in causes:
                    _, ireq = req.get_candidate_lookup()
                    if ireq is not None and not ireq.specifier.contains(
                        files[0].version, prereleases=True
                    ):
                        # Keep the more specific diagnostic for a locked file.
                        raise self.factory.get_installation_error([(req, parent)], {})

        if causes:
            raise self.factory.get_installation_error(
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
                constraint = self.constraints.get(requirement.project_name)
                if constraint is not None:
                    allowed &= constraint

            previous = ranges.get(name)
            ranges[name] = allowed if previous is None else previous & allowed
        return ranges

    def preparation_template(
        self, package: str, version: Version | None = None
    ) -> InstallRequirement:
        """Combine base provenance with the identifier's extras for preparation."""
        base, bracket, _ = package.partition("[")
        template = self.templates.get(base, self.templates.get(package))
        # A rejected parent may have pinned a different version. Reusing
        # that pin would make a valid source build look like a version mismatch.
        if template is None or (
            version is not None
            and not template.user_supplied
            and template.specifier
            and not template.specifier.contains(version, prereleases=True)
        ):
            return self.factory.make_install_req_from_spec(package, None)

        if bracket:
            return install_req_extend_extras(template, get_requirement(package).extras)

        return template

    def installed_version(self, package: str) -> Version | None:
        if not self.factory.installed_dists:
            return None

        return self.factory.get_installed_version(
            canonicalize_name(self.base_name(package))
        )

    def installed_candidate(self, package: str) -> PipCandidate:
        req = get_requirement(package)
        dist = self.factory.installed_dists[canonicalize_name(req.name)]
        template = self.preparation_template(package)

        return self.factory.make_candidate_from_dist(
            dist, frozenset(req.extras), template
        )

    def input_bounds(self, package: str) -> VersionRange:
        """Intersect immutable base, extras and constraint version declarations."""
        base = self.base_name(package)
        allowed = self.roots.get(base, self.full_range())
        if package != base:
            allowed &= self.roots.get(package, self.full_range())
        return allowed & self.constraints.get(base, self.full_range())

    def read_choices(self, package: str) -> tuple[CatalogueCandidate, ...]:
        """List inputs, installed choices and finder files without index metadata."""
        if package == self.python_choice.package:
            return (self.python_choice,)

        inputs = self.input_sources(package)
        if inputs is not None:
            return tuple(
                self.source_candidate(package, candidate) for candidate in inputs
            )

        available = []
        groups: dict[tuple[str, bool], list[CatalogueCandidate]] = defaultdict(list)
        for file in self.sources.index_candidates(package):
            candidate = CatalogueCandidate(
                package, file.version, yanked=file.link.is_yanked, artifact=file
            )
            available.append(candidate)
            groups[candidate.label, candidate.yanked].append(candidate)

        # Pop rejected files from the end in finder order.
        for (label, yanked), siblings in groups.items():
            if len(siblings) > 1:
                siblings.reverse()
                self.file_groups[package, label, yanked] = siblings

        installed = self.installed_version(package)
        if installed is not None:
            available.insert(0, CatalogueCandidate(package, installed, yanked=False))

        preferred = []
        for key, source in self.sources.urls.get(self.base_name(package), {}).items():
            choice = self.source_candidate(package, source)
            if key in self.sources.replacements and not self.eligible_for_upgrade(
                package
            ):
                preferred.append(choice)
            else:
                available.append(choice)

        return tuple(preferred + available)

    def ordered(
        self, package: str, allowed: VersionRange, /
    ) -> Sequence[CatalogueCandidate]:
        base = self.base_name(package)
        if base != package and self.cached_choices(package) is None:
            # Link constraints prepare a template for the requested extras.
            # Other files have the same order as their base candidates.
            constraint = self.collected.constraints.get(base)
            if constraint is None or not constraint.links:
                choices = super().ordered(base, allowed)
                if choices:
                    return _ExtraChoices(package, choices)

        # An empty order needs the original listing to explain a conflict.
        return super().ordered(package, allowed)

    def order_candidates(
        self,
        package: str,
        allowed: VersionRange,
        choices: Sequence[CatalogueCandidate],
    ) -> list[CatalogueCandidate]:
        """Apply pip's installed and direct-source preferences to finder order."""
        installed = self.installed_version(package)
        result = super().order_candidates(package, allowed, choices)

        # --only-final filters finder results. A named wheel can also satisfy
        # an ordinary dependency once a selected requirement authorizes its URL.
        if self.candidate_prereleases(package) is False:
            result.extend(
                item
                for item in choices
                if item.origin is not None
                and item.version.is_prerelease
                and item.version in allowed
            )

        if installed is None:
            return result

        # A compatible installed prerelease stays eligible even if the
        # finder only offers final releases. Never add an excluded choice.
        for item in choices:
            if (
                item.origin is None
                and item.artifact is None
                and item.version in allowed
            ):
                break
        else:
            return result

        if item in result:
            result.remove(item)
        position = 0
        if self.eligible_for_upgrade(package):
            while position < len(result):
                other = result[position]
                if other.yanked or other.version <= installed:
                    break

                position += 1

        result.insert(position, item)
        return result

    def candidate_prereleases(self, package: str) -> bool | None:
        control = self.factory.finder.release_control
        if control is None or package == self.python_choice.package:
            return None

        return control.allows_prereleases(canonicalize_name(self.base_name(package)))

    def allows_metadata_lookahead(self, candidate: CatalogueCandidate) -> bool:
        """Check whether a finder artifact can supply metadata without a build."""
        artifact = candidate.artifact
        if artifact is None or artifact.link.is_wheel:
            return True

        return (
            artifact.link.metadata_file_data is not None
            and not self.factory.preparer.require_hashes
        )

    def order_candidate_batch(
        self, package: str, candidates: Sequence[CatalogueCandidate]
    ) -> list[CatalogueCandidate]:
        # Finder order includes file-format preference, not only version precedence.
        return list(candidates)

    def read_candidate(self, candidate: CatalogueCandidate) -> CandidateMetadata | None:
        """Prepare metadata after the provider admits this candidate."""
        siblings = None
        if candidate.artifact is not None:
            key = candidate.package, candidate.label, candidate.yanked
            siblings = self.file_groups.get(key)
            while siblings and siblings[-1] != candidate:
                if self.prepare(siblings[-1]) is not None:
                    return None

                # A rejected file never needs another check in this search.
                siblings.pop()

        # Extras belong to one particular file, even at equal versions.
        base = self.base_candidate(candidate)
        if base is not candidate and self.prepare(base) is None:
            return None

        native = self.prepare_candidate(candidate)
        if native is None:
            return None

        requirements = self.native_requirements(native)
        if requirements is None:
            return None

        # Remove the chosen file before ruling out the rest. Otherwise nab
        # may restart the search to try a file pip would never use.
        if siblings:
            siblings.pop()
            while siblings:
                self.facts[siblings.pop()] = None

        return CandidateMetadata(
            native, requirements, self.ranges(requirements), tuple(pinned(requirements))
        )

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
                return (python_requirement,)

        requirements: list[Requirement] = []
        for requirement in candidate.iter_dependencies(not self.ignore_dependencies):
            if requirement is None:
                continue

            if (
                isinstance(requirement, RequiresPythonRequirement)
                and requirement.get_candidate_lookup()[0] is None
            ):
                # Keep the Python conflict without reading irrelevant dependencies.
                requirements.append(requirement)
                break

            if isinstance(requirement, ExplicitRequirement):
                requirement = self.sources.record_source(candidate, requirement)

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
        package = candidate.package
        if package == self.python_choice.package:
            return self.factory.python_candidate

        if (base := candidate.origin) is not None:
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

        artifact = candidate.artifact
        if artifact is None:
            return self.installed_candidate(package)

        return self.factory.prepare_index_candidate(
            artifact.link,
            frozenset(get_requirement(package).extras),
            self.preparation_template(package, artifact.version),
            canonicalize_name(candidate.base),
            artifact.version,
        )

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
                and not self.prerelease_admitted(
                    pip_candidate, requirements, constraint or Constraint.empty()
                )
            ):
                return False

        return self.sources_are_admitted(selected)

    def prerelease_admitted(
        self,
        candidate: PipCandidate,
        requirements: Mapping[str, Iterable[Requirement]],
        constraint: Constraint,
    ) -> bool:
        """Check prerelease admission without synthetic validation pins."""
        if candidate.source_link is None:
            return True

        declarations = list(requirements[candidate.name])
        if candidate.name != candidate.project_name:
            declarations.extend(requirements.get(candidate.project_name, ()))
        specifier = constraint.specifier
        for requirement in declarations:
            _, ireq = requirement.get_candidate_lookup()
            if ireq is not None:
                specifier &= ireq.specifier
        # A matching withdrawn release keeps live prerelease fallback available.
        if self.candidate_prereleases(candidate.name) is not False and any(
            artifact.link.is_yanked
            and specifier.contains(artifact.version, prereleases=True)
            for artifact in self.sources.index_candidates(candidate.project_name)
        ):
            return True

        result = self.factory.finder.find_best_candidate(
            project_name=candidate.project_name,
            specifier=specifier,
            hashes=constraint.hashes,
        )
        return any(
            links_equivalent(item.link, candidate.source_link)
            for item in result.applicable_candidates
        )

    @staticmethod
    def requirement_is_satisfied_by(
        requirement: Requirement, pip_candidate: PipCandidate
    ) -> bool:
        if requirement.name != pip_candidate.name or not requirement.is_satisfied_by(
            pip_candidate
        ):
            return False

        required, _ = requirement.get_candidate_lookup()
        if required is None or required.source_link is None:
            return True

        # Native link equality does not distinguish index and direct provenance.
        return source_key(required) == source_key(pip_candidate)

    def sources_are_admitted(self, selected: Mapping[str, CatalogueCandidate]) -> bool:
        """Prove that each discovered URL follows from the selected parents."""
        if not self.sources.urls:
            return True

        # An unselected parent cannot supply a URL. Delay walking a discovered
        # file until a reachable requirement authorizes it, so a cycle cannot
        # authorize itself.
        allowed = set(self.sources.fixed)
        allowed.update(
            name
            for name, constraint in self.collected.constraints.items()
            if constraint.links
        )
        incoming: dict[str, list[Requirement]] = defaultdict(list)
        for req in self.collected.requirements:
            incoming[req.name].append(req)

        pending = deque(incoming)
        visited = set()
        waiting: dict[str, set[str]] = defaultdict(set)
        while pending:
            name = pending.popleft()
            if name in visited:
                continue

            choice = selected[name]
            base = choice.base
            if choice.origin is not None and base not in allowed:
                if (
                    choice.source_key not in self.sources.replacements
                    or not self.can_replace_installed(base, incoming[base])
                ):
                    waiting[base].add(name)
                    continue

                allowed.add(base)
                pending.extend(waiting.pop(base, ()))

            visited.add(name)
            data = self.selected_data(choice)
            for req in data.requirements:
                incoming[req.name].append(req)
                if isinstance(req, ExplicitRequirement):
                    # selection_is_admitted already checked the exact file.
                    allowed.add(req.project_name)
                    pending.extend(waiting.pop(req.project_name, ()))

            pending.extend(dependency_names(name, base, data.dependencies))

        return len(visited) == len(selected)

    def can_replace_installed(self, name: str, incoming: list[Requirement]) -> bool:
        """Only a reachable installed package may nominate its own replacement."""
        if not incoming:
            return False

        installed = self.installed_candidate(name)
        constraint = self.collected.constraints.get(name)
        return (constraint is None or constraint.is_satisfied_by(installed)) and all(
            req.is_satisfied_by(installed) for req in incoming
        )

    def selected_data(self, candidate: CatalogueCandidate) -> CandidateMetadata:
        data = self.facts.get(candidate)
        if data is None:
            raise InstallationError(
                f"Could not read the selected metadata for {candidate.package} "
                f"{candidate.label}"
            )

        return data

    def exact_dependencies(
        self, candidate: CatalogueCandidate
    ) -> tuple[CatalogueCandidate, ...]:
        """Map pip's cached bindings to exact candidate identities."""
        data = self.selected_data(candidate)
        dependencies = []
        for requirement in data.requirements:
            required, _ = requirement.get_candidate_lookup()
            # The interpreter's exact version is already in the dependency ranges.
            if required is None or required is self.factory.python_candidate:
                continue

            # Explicit self-dependencies retain the finder identity.
            if required is data.pip_candidate:
                dependencies.append(candidate)
            elif (
                isinstance(data.pip_candidate, ExtrasCandidate)
                and required is data.pip_candidate.base
            ):
                dependencies.append(self.base_candidate(candidate))
            else:
                dependencies.append(self.source_candidate(required.name, required))
        return tuple(dependencies)

    def preferred_candidate(self, package: str) -> CatalogueCandidate | None:
        """Prefer a fixed input, an installed choice, or its requested replacement."""
        if package == self.python_choice.package:
            return self.python_choice

        base = self.base_name(package)
        explicit = self.sources.fixed.get(base)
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
        *,
        max_rounds: int | None = None,
        on_candidate_considered: Callable[[CatalogueCandidate], None] | None = None,
        try_live: bool = False,
    ) -> CandidateSelection[CatalogueCandidate]:
        for package, allowed in self.roots.items():
            if package in self.constraints:
                allowed &= self.constraints[package]
            if allowed.is_empty:
                self.reject_input(package.partition("[")[0])

        pins = list(pinned(self.collected.requirements))
        for name, constraint in self.collected.constraints.items():
            requirement = get_requirement(name + str(constraint.specifier))
            if is_pin(requirement):
                pins.append(requirement)

        session = PythonFileResolution[CatalogueCandidate].from_catalogue(
            self,
            self.roots,
            pins,
            self.constraints,
            refresh_incomplete=True,
            # Pip rebuilds the finder snapshot when it learns a direct source.
            extend_exact_listings=False,
            selection_policy=self.selection_is_admitted,
            preferred_candidate=self.preferred_candidate,
            max_rounds=max_rounds,
            on_candidate_considered=on_candidate_considered,
            exact_dependencies=self.exact_dependencies,
            try_live=try_live,
        )
        try:
            return session.solve()
        except (ResolutionTerminatedError, IncompleteAdmissionError):
            raise
        except ResolutionError as error:
            # Only a failed search needs to translate proof clauses for pip.
            from .errors import catalogue_installation_error

            raise catalogue_installation_error(error, session.provider, self) from error
        finally:
            self.remaining_rounds = session.remaining_rounds

    def iter_requirements(
        self, selected: Iterable[CatalogueCandidate]
    ) -> Iterator[Requirement]:
        """Yield the original root and dependency declarations."""
        yield from self.collected.requirements
        for choice in selected:
            yield from self.selected_data(choice).requirements
