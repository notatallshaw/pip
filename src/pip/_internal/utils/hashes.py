from __future__ import annotations

import hashlib
from collections.abc import Iterable
from typing import TYPE_CHECKING, BinaryIO, NoReturn

from pip._internal.exceptions import HashMismatch, HashMissing, InstallationError
from pip._internal.utils.misc import read_chunks

if TYPE_CHECKING:
    from collections.abc import Mapping
    from hashlib import _Hash

# The recommended hash algo of the moment. Change this whenever the state of
# the art changes; it won't hurt backward compatibility.
FAVORITE_HASH = "sha256"


# Names of hashlib algorithms allowed by the --hash option and ``pip hash``
# Currently, those are the ones at least as collision-resistant as sha256.
STRONG_HASHES = ["sha256", "sha384", "sha512"]


class Hashes:
    """Accept any digest on one input line and require a match for every line."""

    def __init__(self, hashes: dict[str, list[str]] | None = None) -> None:
        self._groups: tuple[dict[str, list[str]], ...] = ()
        if hashes:
            allowed = {
                algorithm: sorted(value.lower() for value in values)
                for algorithm, values in hashes.items()
            }
            self._groups = (allowed,)

    def __and__(self, other: Hashes) -> Hashes:
        if not isinstance(other, Hashes):
            return NotImplemented
        if not other:
            return self
        if not self:
            return other

        # Keep each set of alternatives once. Repeating a line must not
        # give its matching files a higher priority.
        combined = Hashes()
        combined._groups = self._groups + tuple(
            group for group in other._groups if group not in self._groups
        )
        return combined

    @property
    def digest_count(self) -> int:
        """Count the remaining candidate digests per algorithm."""
        if len(self._groups) == 1:
            return sum(map(len, self._groups[0].values()))

        allowed: dict[str, set[str]] = {}
        for group in self._groups:
            for name, values in group.items():
                if name in allowed:
                    allowed[name].intersection_update(values)
                else:
                    allowed[name] = set(values)

        return sum(map(len, allowed.values()))

    def is_hash_allowed(self, hash_name: str, hex_digest: str) -> bool:
        return bool(self) and all(
            hex_digest in group.get(hash_name, ()) for group in self._groups
        )

    def check_against_chunks(self, chunks: Iterable[bytes]) -> None:
        """Read the archive once, computing each requested digest once."""
        gots = {}
        for group in self._groups:
            for algorithm in group:
                if algorithm in gots:
                    continue

                try:
                    gots[algorithm] = hashlib.new(algorithm)
                except (ValueError, TypeError):
                    raise InstallationError(f"Unknown hash name: {algorithm}")

        for chunk in chunks:
            for digest in gots.values():
                digest.update(chunk)

        for group in self._groups:
            if not any(
                gots[name].hexdigest() in values for name, values in group.items()
            ):
                self._raise(group, gots)

    def _raise(self, allowed: dict[str, list[str]], gots: dict[str, _Hash]) -> NoReturn:
        raise HashMismatch(allowed, gots)

    def check_against_file(self, file: BinaryIO) -> None:
        """Check good hashes against a file-like object

        Raise HashMismatch if none match.

        """
        return self.check_against_chunks(read_chunks(file))

    def check_against_path(self, path: str) -> None:
        with open(path, "rb") as file:
            return self.check_against_file(file)

    def match_count(self, hashes: Mapping[str, str]) -> int:
        """Count distinct matching lines, giving no preference to a known mismatch."""
        matches = 0
        for group in self._groups:
            if any(hashes.get(name) in values for name, values in group.items()):
                matches += 1
            elif group.keys() <= hashes.keys():
                # The index lists every algorithm on this line and none match.
                return 0

        return matches

    def has_one_of(self, hashes: Mapping[str, str]) -> bool:
        """A cached archive needs a matching digest on every input line."""
        return bool(self) and self.match_count(hashes) == len(self._groups)

    def __bool__(self) -> bool:
        return bool(self._groups)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Hashes):
            return NotImplemented

        return self._groups == other._groups

    def __hash__(self) -> int:
        if not self._groups:
            return hash(())

        return hash(
            tuple(
                tuple((name, tuple(values)) for name, values in sorted(group.items()))
                for group in self._groups
            )
        )


class MissingHashes(Hashes):
    """A workalike for Hashes used when we're missing a hash for a requirement

    It computes the actual hash of the requirement and raises a HashMissing
    exception showing it to the user.

    """

    def __init__(self) -> None:
        """Don't offer the ``hashes`` kwarg."""
        # Pass our favorite hash in to generate a "gotten hash". With the
        # empty list, it will never match, so an error will always raise.
        super().__init__(hashes={FAVORITE_HASH: []})

    def _raise(self, allowed: dict[str, list[str]], gots: dict[str, _Hash]) -> NoReturn:
        raise HashMissing(gots[FAVORITE_HASH].hexdigest())
