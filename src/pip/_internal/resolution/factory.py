from __future__ import annotations

import contextlib
import logging
from collections.abc import Collection, Iterable, Iterator, Sequence
from typing import NamedTuple

from pip._vendor.packaging.requirements import InvalidRequirement
from pip._vendor.packaging.specifiers import SpecifierSet
from pip._vendor.packaging.utils import NormalizedName, canonicalize_name
from pip._vendor.packaging.version import InvalidVersion, Version
from pip._vendor.rich.markup import escape

from pip._internal.cache import CacheEntry, WheelCache
from pip._internal.exceptions import (
    DistributionNotFound,
    HashError,
    InstallationError,
    InvalidInstalledPackage,
    MetadataInconsistent,
    MetadataInvalid,
    UnsupportedPythonVersion,
    UnsupportedWheel,
)
from pip._internal.index.package_finder import PackageFinder
from pip._internal.metadata import BaseDistribution, get_default_environment
from pip._internal.models.link import Link, links_equivalent
from pip._internal.models.wheel import Wheel
from pip._internal.operations.prepare import RequirementPreparer
from pip._internal.req.constructors import (
    install_req_drop_extras,
    install_req_from_link_and_ireq,
)
from pip._internal.req.req_install import (
    InstallRequirement,
    check_invalid_constraint_type,
)
from pip._internal.resolution.base import InstallRequirementProvider
from pip._internal.utils.compatibility_tags import get_supported
from pip._internal.utils.hashes import Hashes
from pip._internal.utils.packaging import get_requirement, requirement_without_marker
from pip._internal.utils.virtualenv import running_under_virtualenv

from .candidates import (
    AlreadyInstalledCandidate,
    BaseCandidate,
    EditableCandidate,
    ExtrasCandidate,
    LinkCandidate,
    RequiresPythonCandidate,
    SourceCandidate,
)
from .models import Candidate, Constraint, Requirement
from .requirements import (
    ExplicitRequirement,
    RequiresPythonRequirement,
    SpecifierRequirement,
    SpecifierWithoutExtrasRequirement,
    UnsatisfiableRequirement,
)

logger = logging.getLogger(__name__)


class CollectedRootRequirements(NamedTuple):
    requirements: list[Requirement]
    constraints: dict[str, Constraint]
    user_requested: dict[str, int]


class Factory:
    def __init__(
        self,
        finder: PackageFinder,
        preparer: RequirementPreparer,
        make_install_req: InstallRequirementProvider,
        wheel_cache: WheelCache | None,
        use_user_site: bool,
        force_reinstall: bool,
        ignore_installed: bool,
        ignore_requires_python: bool,
        py_version_info: tuple[int, ...] | None = None,
    ) -> None:
        self.finder = finder
        self.preparer = preparer
        self._wheel_cache = wheel_cache
        self.python_candidate = RequiresPythonCandidate(py_version_info)
        self.make_install_req_from_spec = make_install_req
        self._use_user_site = use_user_site
        self.force_reinstall = force_reinstall
        self._ignore_requires_python = ignore_requires_python

        self.input_options: dict[str, Constraint] = {}
        self._invalid_versions: set[tuple[NormalizedName, Version, bool]] = set()
        self._build_failures: dict[Link, InstallationError] = {}
        self._source_candidates: dict[tuple[Link, bool, bool], SourceCandidate] = {}
        self.input_sources: dict[NormalizedName, SourceCandidate] = {}
        self._installed_candidate_cache: dict[str, AlreadyInstalledCandidate] = {}
        self._extras_candidate_cache: dict[
            tuple[int, frozenset[NormalizedName]], ExtrasCandidate
        ] = {}
        self._supported_tags_cache = get_supported()

        if not ignore_installed:
            env = get_default_environment()
            self.installed_dists: dict[NormalizedName, BaseDistribution] = {
                dist.canonical_name: dist
                for dist in env.iter_installed_distributions(local_only=False)
            }
        else:
            self.installed_dists = {}

    def _fail_if_link_is_unsupported_wheel(self, link: Link) -> None:
        if not link.is_wheel:
            return

        wheel = Wheel(link.filename)
        if wheel.supported(self.finder.target_python.get_unsorted_tags()):
            return

        msg = f"{link.filename} is not a supported wheel on this platform."
        raise UnsupportedWheel(msg)

    def make_extras_candidate(
        self,
        base: BaseCandidate,
        extras: frozenset[str],
        *,
        comes_from: InstallRequirement | None = None,
    ) -> ExtrasCandidate:
        cache_key = (id(base), frozenset(canonicalize_name(e) for e in extras))
        try:
            candidate = self._extras_candidate_cache[cache_key]
        except KeyError:
            candidate = ExtrasCandidate(base, extras, comes_from=comes_from)
            self._extras_candidate_cache[cache_key] = candidate
        return candidate

    def get_installed_version(self, name: NormalizedName) -> Version | None:
        """Ignore installed distributions when the user requests a reinstall."""
        if self.force_reinstall or name not in self.installed_dists:
            return None

        dist = self.installed_dists[name]
        try:
            return dist.version
        except InvalidVersion as error:
            raise InvalidInstalledPackage(dist=dist, invalid_exc=error)

    def make_candidate_from_dist(
        self,
        dist: BaseDistribution,
        extras: frozenset[str],
        template: InstallRequirement,
    ) -> Candidate:
        try:
            base = self._installed_candidate_cache[dist.canonical_name]
        except KeyError:
            base = AlreadyInstalledCandidate(dist, template, factory=self)
            self._installed_candidate_cache[dist.canonical_name] = base
        if not extras:
            return base

        return self.make_extras_candidate(base, extras, comes_from=template)

    def prepare_index_candidate(
        self,
        link: Link,
        extras: frozenset[str],
        template: InstallRequirement,
        name: NormalizedName,
        version: Version,
    ) -> Candidate | None:
        # Invalid release metadata rules out sibling files and extra views.
        # Inconsistent filenames still allow another file for the same version.
        key = name, version, link.is_yanked
        if key in self._invalid_versions:
            return None

        try:
            base = self.make_base_candidate_from_link(link, template, name, version)
        except MetadataInvalid as e:
            logger.warning(
                "Ignoring version %s of %s since it has invalid metadata:\n"
                "%s\n"
                "Please use pip<24.1 if you need to use this version.",
                version,
                e.ireq.name,
                e,
            )
            self._invalid_versions.add(key)
            return None

        if not extras or base is None:
            return base

        return self.make_extras_candidate(base, extras, comes_from=template)

    def input_hashes(
        self, name: NormalizedName | None, link: Link, template: InstallRequirement
    ) -> Hashes | None:
        """Combine hashes declared for this source before preparing the distribution."""
        if name is not None:
            policy = self.input_options.get(name)
        else:
            # An unnamed archive may be named by a matching URL constraint.
            policies = [
                value
                for value in self.input_options.values()
                if value.links and value.allows_link(link)
            ]
            if len(policies) != 1:
                return None

            policy = policies[0]

        if policy is None or not policy.hashes or not policy.allows_link(link):
            return None

        # Named inputs already participated in the intersection.
        if template.name is not None:
            return policy.hashes

        return policy.hashes & template.hashes(trust_internet=False)

    def check_source_hashes(
        self, candidate: LinkCandidate, requirement: InstallRequirement
    ) -> None:
        """Check hashes learned after choosing the archive for preparation."""
        link = requirement.link
        if link is None or link.is_vcs or link.is_existing_dir():
            return

        prepared = candidate.get_install_requirement()
        if requirement.name is None:
            # Metadata can reveal a constraint on an initially unnamed archive.
            hashes = self.input_hashes(candidate.project_name, link, requirement)
            if not hashes or hashes == prepared.input_hashes:
                return
        elif not requirement.user_supplied and link.hash:
            # Dependency URLs can supply another digest of the same file.
            hashes = link.as_hashes()
            if prepared.input_hashes == hashes or (
                prepared.input_hashes is None and link == candidate.source_link
            ):
                return
        else:
            return

        if prepared.needs_more_preparation:
            self.preparer.prepare_linked_requirements_more([prepared])
            prepared.needs_more_preparation = False

        if prepared.is_wheel_from_cache:
            info = prepared.download_info
            if (
                info
                and info.archive_info
                and info.archive_info.hashes
                and hashes.has_one_of(info.archive_info.hashes)
            ):
                return

            raise InstallationError(f"Could not verify the source archive for {link}")

        if prepared.local_file_path is None:
            raise InstallationError(f"No archive available to verify hashes for {link}")

        try:
            hashes.check_against_path(prepared.local_file_path)
        except HashError as error:
            error.req = requirement
            raise

    def make_base_candidate_from_link(
        self,
        link: Link,
        template: InstallRequirement,
        name: NormalizedName | None,
        version: Version | None,
    ) -> SourceCandidate | None:
        if link in self._build_failures:
            return None

        # A direct URL and a finder result can share a file but have different
        # installation provenance. An editable is always a distinct preparation.
        key = link, template.editable, template.is_direct
        candidate = self._source_candidates.get(key)
        if candidate is None:
            build = EditableCandidate if template.editable else LinkCandidate
            try:
                candidate = build(
                    link, template, factory=self, name=name, version=version
                )
            except (MetadataInconsistent, MetadataInvalid) as error:
                if isinstance(error, MetadataInvalid) and not template.editable:
                    raise

                logger.info(
                    "Discarding [blue underline]%s[/]: [yellow]%s[reset]",
                    escape(str(link)),
                    escape(str(error)),
                    extra={"markup": True},
                )
                self._build_failures[link] = error
                return None

            self._source_candidates[key] = candidate

        if isinstance(candidate, LinkCandidate) and template.is_direct:
            self.check_source_hashes(candidate, template)

        return candidate

    def candidates_from_constraints(
        self,
        identifier: str,
        constraint: Constraint,
        template: InstallRequirement,
    ) -> Iterator[Candidate]:
        """Produce explicit candidates from constraints.

        This creates "fake" InstallRequirement objects that are basically clones
        of what "should" be the template, but with original_link set to link.
        """
        extras: frozenset[str] = frozenset()
        base_identifier = identifier
        with contextlib.suppress(InvalidRequirement):
            parsed_requirement = get_requirement(identifier)
            if parsed_requirement.name != identifier:
                base_identifier = canonicalize_name(parsed_requirement.name)
                extras = frozenset(parsed_requirement.extras)

        for link in constraint.links:
            self._fail_if_link_is_unsupported_wheel(link)
            base_candidate = self.make_base_candidate_from_link(
                link,
                template=install_req_from_link_and_ireq(link, template),
                name=canonicalize_name(base_identifier),
                version=None,
            )
            if base_candidate is None:
                continue
            if extras:
                yield self.make_extras_candidate(base_candidate, extras)
            else:
                yield base_candidate

    def _make_requirements_from_install_req(
        self, ireq: InstallRequirement, requested_extras: Iterable[str]
    ) -> Iterator[Requirement]:
        """Skip inactive markers and separate base restrictions from extras."""
        if not ireq.match_markers(requested_extras):
            logger.info(
                "Ignoring %s: markers '%s' don't match your environment",
                ireq.name,
                ireq.markers,
            )
            return

        link = ireq.link
        if link is None:
            if ireq.extras and ireq.req is not None and ireq.req.specifier:
                yield SpecifierWithoutExtrasRequirement(ireq)
            yield SpecifierRequirement(ireq)
            return

        name = canonicalize_name(ireq.name) if ireq.name else None
        candidate = None
        if name is not None and not ireq.user_supplied:
            options = self.input_options.get(name)
            candidate = self.input_sources.get(name)
            if (options is not None and not options.allows_link(link)) or (
                candidate is not None
                and not links_equivalent(
                    candidate.source_link, link, ignore_hashes=True
                )
            ):
                yield UnsatisfiableRequirement(name, ireq.req)
                return

        self._fail_if_link_is_unsupported_wheel(link)
        if candidate is not None:
            # A dependency on a requested editable must retain its editable mode.
            if isinstance(candidate, LinkCandidate):
                self.check_source_hashes(candidate, ireq)
        else:
            candidate = self.make_base_candidate_from_link(
                link,
                template=install_req_drop_extras(ireq) if ireq.extras else ireq,
                name=name,
                version=None,
            )
            if candidate is None:
                # An unnamed URL is a root input. For named requirements the
                # resolver may still backtrack to another parent.
                if name is None:
                    raise self._build_failures[link]

                yield UnsatisfiableRequirement(name)
                return

            if ireq.user_supplied:
                self.input_sources[candidate.project_name] = candidate

        yield self.make_requirement_from_candidate(candidate)
        if ireq.extras:
            yield self.make_requirement_from_candidate(
                self.make_extras_candidate(candidate, frozenset(ireq.extras))
            )

    def collect_root_requirements(
        self, root_ireqs: list[InstallRequirement]
    ) -> CollectedRootRequirements:
        collected = CollectedRootRequirements([], {}, {})

        # All active checksums must be known before preparing a direct URL,
        # including those declared later in the same requirements file.
        for ireq in root_ireqs:
            if ireq.constraint:
                # Ensure we only accept valid constraints
                problem = check_invalid_constraint_type(ireq)
                if problem:
                    raise InstallationError(problem)
                if not ireq.match_markers():
                    continue

                assert ireq.name, "Constraint must be named"
                name = canonicalize_name(ireq.name)
                if name in collected.constraints:
                    collected.constraints[name] &= ireq
                else:
                    collected.constraints[name] = Constraint.from_ireq(ireq)

        self.input_options = collected.constraints.copy()
        for ireq in root_ireqs:
            if ireq.constraint or (ireq.link is None and not ireq.hash_options):
                continue
            if ireq.name is None or not ireq.match_markers():
                continue

            name = canonicalize_name(ireq.name)
            if name in self.input_options:
                self.input_options[name] &= ireq
            else:
                self.input_options[name] = Constraint.from_ireq(ireq)

        for i, ireq in enumerate(root_ireqs):
            if ireq.constraint:
                continue

            reqs = list(
                self._make_requirements_from_install_req(ireq, requested_extras=())
            )
            if not reqs:
                continue

            template = reqs[0]
            if ireq.user_supplied and template.name not in collected.user_requested:
                collected.user_requested[template.name] = i
            collected.requirements.extend(reqs)

        # Process base requirements first so their constraints narrow the
        # choices for extras. Stable sorting preserves order within each group.
        collected.requirements.sort(key=lambda r: r.name != r.project_name)
        return collected

    def make_requirement_from_candidate(
        self, candidate: Candidate
    ) -> ExplicitRequirement:
        return ExplicitRequirement(candidate)

    def make_requirements_from_spec(
        self,
        specifier: str,
        comes_from: InstallRequirement | None,
        requested_extras: Iterable[str] = (),
    ) -> Iterator[Requirement]:
        """Parse a dependency in the context of its parent requirement."""
        ireq = self.make_install_req_from_spec(specifier, comes_from)
        return self._make_requirements_from_install_req(ireq, requested_extras)

    def make_requires_python_requirement(
        self,
        specifier: SpecifierSet,
    ) -> Requirement | None:
        if self._ignore_requires_python or not str(specifier):
            return None

        return RequiresPythonRequirement(specifier, self.python_candidate)

    def get_wheel_cache_entry(self, link: Link, name: str | None) -> CacheEntry | None:
        """Look up the cached wheel. The preparer checks its source hashes."""
        if self._wheel_cache is None:
            return None

        return self._wheel_cache.get_cache_entry(
            link=link,
            package_name=name,
            supported_tags=self._supported_tags_cache,
        )

    def get_dist_to_uninstall(self, candidate: Candidate) -> BaseDistribution | None:
        dist = self.installed_dists.get(candidate.project_name)
        if dist is None:  # Not installed, no uninstallation required.
            return None

        # We're installing into global site. The current installation must
        # be uninstalled, no matter it's in global or user site, because the
        # user site installation has precedence over global.
        if not self._use_user_site:
            return dist

        # We're installing into user site. Remove the user site installation.
        if dist.in_usersite:
            return dist

        # We're installing into user site, but the installed incompatible
        # package is in global site. We can't uninstall that, and would let
        # the new user installation to "shadow" it. But shadowing won't work
        # in virtual environments, so we error out.
        if running_under_virtualenv() and dist.in_site_packages:
            message = (
                f"Will not install to the user site because it will lack "
                f"sys.path precedence to {dist.raw_name} in {dist.location}"
            )
            raise InstallationError(message)

        return None

    def _report_requires_python_error(
        self, causes: Sequence[tuple[RequiresPythonRequirement, Candidate]]
    ) -> UnsupportedPythonVersion:
        assert causes, "Requires-Python error reported with no cause"

        version = self.python_candidate.version

        if len(causes) == 1:
            requirement, parent = causes[0]
            specifier = str(requirement.specifier)
            message = (
                f"Package {parent.name!r} requires a different "
                f"Python: {version} not in {specifier!r}"
            )
            return UnsupportedPythonVersion(message)

        message = f"Packages require a different Python. {version} not in:"
        for requirement, parent in causes:
            package = parent.format_for_error()
            specifier = str(requirement.specifier)
            message += f"\n{specifier!r} (required by {package})"
        return UnsupportedPythonVersion(message)

    def _report_single_requirement_conflict(
        self, req: Requirement, parent: Candidate | None
    ) -> DistributionNotFound:
        _, ireq = req.get_candidate_lookup()
        if ireq is not None and ireq.req is not None:
            req_str = str(requirement_without_marker(ireq.req))
        else:
            req_str = str(req)
        req_disp = req_str if parent is None else f"{req_str} (from {parent.name})"
        cands = self.finder.find_all_candidates(req.project_name)
        skipped_by_requires_python = self.finder.requires_python_skipped_reasons()

        versions_set: set[Version] = set()
        yanked_versions_set: set[Version] = set()
        for c in cands:
            is_yanked = c.link.is_yanked if c.link else False
            if is_yanked:
                yanked_versions_set.add(c.version)
            else:
                versions_set.add(c.version)

        versions = [str(v) for v in sorted(versions_set)]
        yanked_versions = [str(v) for v in sorted(yanked_versions_set)]

        if yanked_versions:
            # Saying "version X is yanked" isn't entirely accurate.
            # https://github.com/pypa/pip/issues/11745#issuecomment-1402805842
            logger.critical(
                "Ignored the following yanked versions: %s",
                ", ".join(yanked_versions) or "none",
            )
        if skipped_by_requires_python:
            logger.critical(
                "Ignored the following versions that require a different python "
                "version: %s",
                "; ".join(skipped_by_requires_python) or "none",
            )

        # Check if only final releases are allowed for this package
        version_type = "version"
        allows_pre = None
        if self.finder.release_control is not None:
            allows_pre = self.finder.release_control.allows_prereleases(
                canonicalize_name(req.project_name)
            )
            if allows_pre is False:
                version_type = "final version"

        if len(cands) == 1 and cands[0].locked:
            # The package finder ensures that requirements from pylock files
            # have exactly one candidate. So we can provide a specific error
            # message in this case.
            if cands[0].version.is_prerelease and allows_pre is False:
                logger.critical(
                    "A pre-release version %s is specified in a provided lock file "
                    "for %s but only final versions are allowed",
                    cands[0].version,
                    cands[0].name,
                )
            else:
                logger.critical(
                    "The requirement %s is not compatible with "
                    "version %s specified in a provided lock file",
                    req_disp,
                    ", ".join(versions),
                )
        else:
            logger.critical(
                "Could not find a %s that satisfies the requirement %s "
                "(from versions: %s)",
                version_type,
                req_disp,
                ", ".join(versions) or "none",
            )
        if str(req) == "requirements.txt":
            logger.info(
                "HINT: You are attempting to install a package literally "
                'named "requirements.txt" (which cannot exist). Consider '
                "using the '-r' flag to install the packages listed in "
                "requirements.txt"
            )
        return DistributionNotFound(f"No matching distribution found for {req_disp}")

    def get_installation_error(
        self,
        causes: Collection[tuple[Requirement, Candidate | None]],
        constraints: dict[str, Constraint],
    ) -> InstallationError:
        assert causes, "Installation error reported with no cause"

        # If one of the things we can't solve is "we need Python X.Y",
        # that is what we report.
        requires_python_causes = [
            (req, parent)
            for req, parent in causes
            if isinstance(req, RequiresPythonRequirement)
            and parent is not None
            and not req.is_satisfied_by(self.python_candidate)
        ]
        if requires_python_causes:
            return self._report_requires_python_error(requires_python_causes)

        # Otherwise, we have a set of causes which can't all be satisfied
        # at once.

        # The simplest case is when we have *one* cause that can't be
        # satisfied. We just report that case.
        if len(causes) == 1:
            req, parent = next(iter(causes))
            if req.project_name not in constraints:
                return self._report_single_requirement_conflict(req, parent)

        # OK, we now have a list of requirements that can't all be
        # satisfied at once.

        # A couple of formatting helpers
        def text_join(parts: list[str]) -> str:
            if len(parts) == 1:
                return parts[0]

            return ", ".join(parts[:-1]) + " and " + parts[-1]

        def describe_trigger(parent: Candidate) -> str:
            ireq = parent.get_install_requirement()
            if not ireq or not ireq.comes_from:
                return f"{parent.name}=={parent.version}"
            if isinstance(ireq.comes_from, InstallRequirement):
                return str(ireq.comes_from.name)

            return str(ireq.comes_from)

        triggers = set()
        for req, parent in causes:
            if parent is None:
                # This is a root requirement, so we can report it directly
                trigger = req.format_for_error()
            else:
                trigger = describe_trigger(parent)
            triggers.add(trigger)

        if triggers:
            info = text_join(sorted(triggers))
        else:
            info = "the requested packages"

        msg = (
            f"Cannot install {info} because these package versions "
            "have conflicting dependencies."
        )
        logger.critical(msg)
        msg = "\nThe conflict is caused by:"

        projects = {req.project_name for req, _ in causes}
        for req, parent in causes:
            msg = msg + "\n    "
            if parent:
                msg = msg + f"{parent.name} {parent.version} depends on "
            else:
                msg = msg + "The user requested "
            msg = msg + req.format_for_error()

        for key in sorted(projects & constraints.keys()):
            constraint_text = f"{key}{constraints[key].format_for_error()}"
            msg += f"\n    The user requested (constraint) {constraint_text}"

        no_candidates = {
            name
            for name in projects
            if name not in self.installed_dists
            and name not in self.input_sources
            and self.finder.found_no_candidates(name)
        }
        if no_candidates:
            msg = (
                msg
                + "\n\n"
                + "Additionally, some packages in these conflicts have no "
                + "matching distributions available for your environment:"
                + "\n    "
                + "\n    ".join(sorted(no_candidates))
            )

        msg = (
            msg
            + "\n\n"
            + "To fix this you could try to:\n"
            + "1. loosen the range of package versions you've specified\n"
            + "2. remove package versions to allow pip to attempt to solve "
            + "the dependency conflict\n"
        )

        logger.info(msg)

        return DistributionNotFound(
            "ResolutionImpossible: for help visit "
            "https://pip.pypa.io/en/latest/topics/dependency-resolution/"
            "#dealing-with-dependency-conflicts"
        )
