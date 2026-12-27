"""Utilities to lazily create and visit candidates found.

Creating and visiting a candidate is a *very* costly operation. It involves
fetching, extracting, potentially building modules from source, and verifying
distribution metadata. It is therefore crucial for performance to keep
everything here lazy all the way down, so we only touch candidates that we
absolutely need, and not "download the world" when we only need one version of
something.
"""

from __future__ import annotations

import logging
import typing
from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING

from pip._vendor.packaging.version import Version

from pip._internal.exceptions import MetadataInvalid

from .base import Candidate

if TYPE_CHECKING:
    import sys

    if sys.version_info >= (3, 12):
        from typing import override
    else:
        from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

logger = logging.getLogger(__name__)

IndexCandidateInfo = tuple[Version, Callable[[], Candidate | None]]


def warn_invalid_metadata(version: Version, error: MetadataInvalid) -> None:
    """Report the metadata error when pip excludes a candidate version."""
    logger.warning(
        "Ignoring version %s of %s since it has invalid metadata:\n"
        "%s\n"
        "Please use pip<24.1 if you need to use this version.",
        version,
        error.ireq.name,
        error,
    )


def prepare_index_candidate(
    version: Version,
    prepare: Callable[[], Candidate | None],
    rejected: set[Version],
) -> Candidate | None:
    """Prepare one artifact, remembering invalid dependency metadata by version."""
    try:
        return prepare()
    except MetadataInvalid as error:
        warn_invalid_metadata(version, error)
        rejected.add(version)
        return None


def _iter_built(infos: Iterator[IndexCandidateInfo]) -> Iterator[Candidate]:
    """Prepare index candidates in finder order, skipping duplicate versions."""
    versions_found: set[Version] = set()
    for version, func in infos:
        if version in versions_found:
            continue

        candidate = prepare_index_candidate(version, func, versions_found)
        if candidate is None:
            continue

        yield candidate
        versions_found.add(version)


def _iter_built_with_prepended(
    installed: Candidate, infos: Iterator[IndexCandidateInfo]
) -> Iterator[Candidate]:
    """Iterator for ``FoundCandidates``.

    This iterator is used when the resolver prefers the already-installed
    candidate and NOT to upgrade. The installed candidate is therefore
    always yielded first, and candidates from index come later in their
    normal ordering, except skipped when the version is already installed.
    """
    yield installed
    versions_found: set[Version] = {installed.version}
    for version, func in infos:
        if version in versions_found:
            continue

        candidate = prepare_index_candidate(version, func, versions_found)
        if candidate is None:
            continue
        yield candidate
        versions_found.add(version)


def _iter_built_with_inserted(
    installed: Candidate, infos: Iterator[IndexCandidateInfo]
) -> Iterator[Candidate]:
    """Iterator for ``FoundCandidates``.

    This iterator is used when the resolver prefers to upgrade an
    already-installed package. Candidates from index are returned in their
    normal ordering, except replaced when the version is already installed.

    The implementation iterates through and yields other candidates, inserting
    the installed candidate exactly once before we start yielding older or
    equivalent candidates, or after all other candidates if they are all newer.
    """
    versions_found: set[Version] = set()
    for version, func in infos:
        if version in versions_found:
            continue
        # If the installed candidate is better, yield it first.
        if installed.version >= version:
            yield installed
            versions_found.add(installed.version)
        candidate = prepare_index_candidate(version, func, versions_found)
        if candidate is None:
            continue
        yield candidate
        versions_found.add(version)

    # If the installed candidate is older than all other candidates.
    if installed.version not in versions_found:
        yield installed


class FoundCandidates(Iterable[Candidate]):
    """Prepare index candidates lazily, placing installed versions by policy."""

    def __init__(
        self,
        get_infos: Callable[[], Iterator[IndexCandidateInfo]],
        installed: Candidate | None,
        prefers_installed: bool,
    ):
        self._get_infos = get_infos
        self._installed = installed
        self._prefers_installed = prefers_installed

    @override
    def __iter__(self) -> Iterator[Candidate]:
        infos = self._get_infos()
        if not self._installed:
            iterator = _iter_built(infos)
        elif self._prefers_installed:
            iterator = _iter_built_with_prepended(self._installed, infos)
        else:
            iterator = _iter_built_with_inserted(self._installed, infos)
        return iterator
