"""Utilities to lazily create and visit candidates found.

Creating and visiting a candidate is a *very* costly operation. It involves
fetching, extracting, potentially building modules from source, and verifying
distribution metadata. It is therefore crucial for performance to keep
everything here lazy all the way down, so we only touch candidates that we
absolutely need, and not "download the world" when we only need one version of
something.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from typing import Any

from pip._vendor.packaging.version import _BaseVersion

from .base import Candidate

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
