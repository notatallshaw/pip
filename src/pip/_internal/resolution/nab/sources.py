"""Reuse ranked files and discovered URLs when a new source restarts the search."""

from __future__ import annotations

from pip._vendor.packaging.specifiers import SpecifierSet
from pip._vendor.packaging.utils import canonicalize_name

from pip._internal.models.candidate import InstallationCandidate
from pip._internal.models.link import Link, links_equivalent

from ..candidates import (
    EditableCandidate,
    ExtrasCandidate,
    LinkCandidate,
    SourceCandidate,
)
from ..factory import CollectedRootRequirements, Factory
from ..models import Candidate as PipCandidate
from ..requirements import ExplicitRequirement

SourceKey = tuple[Link, bool, bool]


class CandidateSourcesChanged(Exception):
    """A newly discovered URL invalidates the current search."""


def source_key(candidate: PipCandidate) -> SourceKey | None:
    if isinstance(candidate, ExtrasCandidate):
        candidate = candidate.base
    if isinstance(candidate, (LinkCandidate, EditableCandidate)):
        return (
            candidate.source_link,
            candidate.is_editable,
            candidate.get_install_requirement().is_direct,
        )

    return None


class CandidateSources:
    """Files known to pip for one resolution."""

    def __init__(self, factory: Factory, collected: CollectedRootRequirements) -> None:
        self.factory = factory
        self.collected = collected
        self.files: dict[str, list[InstallationCandidate]] = {}
        self.urls: dict[str, dict[SourceKey, SourceCandidate]] = {}
        self.replacements: set[SourceKey] = set()

        # Preserve prepared input identities before binding any dependencies.
        self.fixed: dict[str, list[PipCandidate]] = {}
        for requirement in collected.requirements:
            candidate, _ = requirement.get_candidate_lookup()
            if candidate is not None:
                self.fixed.setdefault(requirement.project_name, []).append(candidate)

    def index_candidates(self, package: str) -> list[InstallationCandidate]:
        """Rank all files once per project. Search bounds may widen on backtracking."""
        name = canonicalize_name(package.partition("[")[0])
        if name in self.files:
            return self.files[name]

        options = self.factory.input_options.get(name)
        finder = self.factory.finder
        evaluator = finder.make_candidate_evaluator(
            project_name=name,
            specifier=SpecifierSet(prereleases=True),
            hashes=options.hashes if options is not None else None,
        )
        candidates = evaluator.get_applicable_candidates(
            finder.find_all_candidates(name)
        )
        candidates.reverse()
        self.files[name] = candidates
        return candidates

    def record_source(
        self, parent: PipCandidate, requirement: ExplicitRequirement
    ) -> ExplicitRequirement:
        """Restart only for a URL that expands the available choices."""
        candidate = requirement.candidate
        base = candidate.base if isinstance(candidate, ExtrasCandidate) else candidate
        if not isinstance(base, (LinkCandidate, EditableCandidate)):
            return requirement

        name = base.project_name
        constraint = self.collected.constraints.get(name)
        if name in self.fixed or (constraint and constraint.links):
            return requirement

        # A file that depends on its own URL is still the original index file.
        subject = parent.base if isinstance(parent, ExtrasCandidate) else parent
        if (
            isinstance(subject, LinkCandidate)
            and subject.project_name == name
            and not subject.get_install_requirement().is_direct
            and links_equivalent(
                subject.source_link, base.source_link, ignore_hashes=True
            )
        ):
            if isinstance(candidate, ExtrasCandidate):
                return ExplicitRequirement(
                    self.factory.make_extras_candidate(subject, candidate.extras)
                )

            return ExplicitRequirement(subject)

        key = source_key(base)
        assert key is not None
        sources = self.urls.setdefault(name, {})
        if key in sources:
            return requirement

        sources[key] = base
        if subject.is_installed and subject.project_name == name:
            self.replacements.add(key)

        raise CandidateSourcesChanged(f"Found a new source for {name}")
