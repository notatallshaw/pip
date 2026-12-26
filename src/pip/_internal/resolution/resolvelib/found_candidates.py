"""Utilities to lazily create and visit candidates found.

Creating and visiting a candidate is a *very* costly operation. It involves
fetching, extracting, potentially building modules from source, and verifying
distribution metadata. It is therefore crucial for performance to keep
everything here lazy all the way down, so we only touch candidates that we
absolutely need, and not "download the world" when we only need one version of
something.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import Any

from pip._vendor.packaging.requirements import InvalidRequirement
from pip._vendor.packaging.specifiers import SpecifierSet
from pip._vendor.packaging.utils import canonicalize_name
from pip._vendor.packaging.version import _BaseVersion

from pip._internal.exceptions import (
    UnsupportedWheel,
)
from pip._internal.req.req_install import InstallRequirement
from pip._internal.utils.hashes import Hashes
from pip._internal.utils.packaging import get_requirement

from ..candidates import as_base_candidate
from ..factory import Factory
from ..models import Candidate, Constraint, Requirement
from ..requirements import UnsatisfiableRequirement

IndexCandidateInfo = tuple[_BaseVersion, Callable[[], Candidate | None]]


def _iter_built(
    infos: Iterator[IndexCandidateInfo],
    installed: Candidate | None,
    prefers_installed: bool,
) -> Iterator[Candidate]:
    """Yield the installed distribution once, first or in version order."""
    # If the installed copy conflicts, an index file at the same version
    # may still have compatible dependencies.
    versions_found: set[_BaseVersion] = set()
    if installed is not None and prefers_installed:
        yield installed
        installed = None

    for version, build in infos:
        if installed is not None and installed.version >= version:
            yield installed
            installed = None

        if version in versions_found:
            continue

        candidate = build()
        if candidate is not None:
            yield candidate
            versions_found.add(version)

    if installed is not None:
        yield installed


class FoundCandidates(Sequence[Candidate]):
    """A lazy sequence to provide candidates to the resolver.

    The intended usage is to return this from `find_matches()` so the resolver
    can iterate through the sequence multiple times, but only access the index
    page when remote packages are actually needed. This improve performances
    when suitable candidates are already installed on disk.
    """

    def __init__(
        self,
        get_infos: Callable[[], Iterator[IndexCandidateInfo]],
        installed: Candidate | None,
        prefers_installed: bool,
        incompatible_ids: set[int],
    ):
        self._get_infos = get_infos
        self._installed = installed
        self._prefers_installed = prefers_installed
        self._incompatible_ids = incompatible_ids
        self._bool: bool | None = None

    def __getitem__(self, index: Any) -> Any:
        # Implemented to satisfy the ABC check. This is not needed by the
        # resolver, and should not be used by the provider either (for
        # performance reasons).
        raise NotImplementedError("don't do this")

    def __iter__(self) -> Iterator[Candidate]:
        iterator = _iter_built(
            self._get_infos(), self._installed, self._prefers_installed
        )
        return (c for c in iterator if id(c) not in self._incompatible_ids)

    def __len__(self) -> int:
        # Implemented to satisfy the ABC check. This is not needed by the
        # resolver, and should not be used by the provider either (for
        # performance reasons).
        raise NotImplementedError("don't do this")

    def __bool__(self) -> bool:
        if self._bool is not None:
            return self._bool

        if self._prefers_installed and self._installed:
            self._bool = True
            return True

        self._bool = any(self)
        return self._bool


def _iter_found_candidates(
    factory: Factory,
    ireqs: Sequence[InstallRequirement],
    specifier: SpecifierSet,
    prefers_installed: bool,
    incompatible_ids: set[int],
) -> Iterable[Candidate]:
    if not ireqs:
        return ()

    # Use the first requirement for preparation options and provenance.
    template = ireqs[0]
    assert template.req, "Candidates found on index must be PEP 508"
    name = canonicalize_name(template.req.name)

    extras: frozenset[str] = frozenset()
    for ireq in ireqs:
        assert ireq.req, "Candidates found on index must be PEP 508"
        specifier &= ireq.req.specifier
        extras |= frozenset(ireq.extras)

    installed = None
    version = factory.get_installed_version(name)
    if version is not None and specifier.contains(version, prereleases=True):
        candidate = factory.make_candidate_from_dist(
            factory.installed_dists[name], extras, template
        )
        if id(candidate) not in incompatible_ids:
            installed = candidate

    def iter_index_candidate_infos() -> Iterator[IndexCandidateInfo]:
        options = factory.input_options.get(name)
        result = factory.finder.find_best_candidate(
            project_name=name,
            specifier=specifier,
            hashes=options.hashes if options is not None else Hashes(),
        )
        icans = result.applicable_candidates

        # PEP 592: Yanked releases are ignored unless the specifier
        # explicitly pins a version (via '==' or '===') that can be
        # solely satisfied by a yanked release.
        all_yanked = all(ican.link.is_yanked for ican in icans)

        pinned = any(
            sp.operator == "==="
            or (sp.operator == "==" and not sp.version.endswith(".*"))
            for sp in specifier
        )

        # PackageFinder returns earlier versions first, so we reverse.
        for ican in reversed(icans):
            if not (all_yanked and pinned) and ican.link.is_yanked:
                continue

            func = functools.partial(
                factory.prepare_index_candidate,
                link=ican.link,
                extras=extras,
                template=template,
                name=name,
                version=ican.version,
            )
            yield ican.version, func

    return FoundCandidates(
        iter_index_candidate_infos,
        installed,
        prefers_installed,
        incompatible_ids,
    )


def find_candidates(
    factory: Factory,
    identifier: str,
    requirements: Mapping[str, Iterable[Requirement]],
    incompatibilities: Mapping[str, Iterator[Candidate]],
    constraint: Constraint,
    prefers_installed: bool,
    is_satisfied_by: Callable[[Requirement, Candidate], bool],
) -> Iterable[Candidate]:
    # Collect basic lookup information from the requirements.
    explicit_candidates: set[Candidate] = set()
    ireqs: list[InstallRequirement] = []
    for req in requirements[identifier]:
        if isinstance(req, UnsatisfiableRequirement):
            return ()

        cand, ireq = req.get_candidate_lookup()
        if cand is not None:
            explicit_candidates.add(cand)
        if ireq is not None:
            ireqs.append(ireq)

    # An extra also inherits the base package's sources and version bounds.
    try:
        parsed = get_requirement(identifier)
    except InvalidRequirement:
        # Requires-Python has a synthetic identifier.
        parsed = None

    if parsed is not None and parsed.extras:
        for req in requirements.get(parsed.name, ()):
            candidate, ireq = req.get_candidate_lookup()
            if candidate is not None:
                base = as_base_candidate(candidate)
                assert base is not None
                explicit_candidates.add(
                    factory.make_extras_candidate(base, frozenset(parsed.extras))
                )
            if ireq is not None:
                ireqs.append(ireq)

    # An explicit requirement already supplies its own file.
    if ireqs and constraint.links:
        try:
            explicit_candidates.update(
                factory.candidates_from_constraints(
                    identifier,
                    constraint,
                    template=ireqs[0],
                ),
            )
        except UnsupportedWheel:
            # If we're constrained to install a wheel incompatible with the
            # target architecture, no candidates will ever be valid.
            return ()

    # Since we cache all the candidates, incompatibility identification
    # can be made quicker by comparing only the id() values.
    incompat_ids = {id(c) for c in incompatibilities.get(identifier, ())}

    if not explicit_candidates:
        # A rejected URL constraint never permits a different index file.
        if constraint.links:
            return ()

        return _iter_found_candidates(
            factory,
            ireqs,
            constraint.specifier,
            prefers_installed,
            incompat_ids,
        )

    return (
        c
        for c in explicit_candidates
        if id(c) not in incompat_ids
        and constraint.is_satisfied_by(c)
        and all(is_satisfied_by(req, c) for req in requirements[identifier])
    )
