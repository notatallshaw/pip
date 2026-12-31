"""Support functions for working with wheel files."""

import logging
import sys
import zlib
from collections.abc import Iterator
from contextlib import suppress
from email.message import Message
from email.parser import Parser
from typing import NamedTuple
from zipfile import BadZipFile, ZipFile, ZipInfo

from pip._vendor.packaging.utils import canonicalize_name

from pip._internal.exceptions import UnsupportedWheel

VERSION_COMPATIBLE = (1, 0)

# zipfile can raise decoder errors directly. A CPython build with zlib but
# without liblzma or libzstd can still read deflated wheels.
WHEEL_READ_ERRORS: tuple[type[Exception], ...] = (BadZipFile, EOFError, zlib.error)
with suppress(ImportError):
    import lzma

    WHEEL_READ_ERRORS += (lzma.LZMAError,)

if sys.version_info >= (3, 14):
    with suppress(ImportError):
        from compression import zstd

        WHEEL_READ_ERRORS += (zstd.ZstdError,)

_METADATA_READ_ERRORS = WHEEL_READ_ERRORS + (KeyError, RuntimeError)

logger = logging.getLogger(__name__)


class WheelMetadata(NamedTuple):
    info_dir: str
    metadata: Message
    files: dict[str, bytes]


def parse_wheel(wheel_zip: ZipFile, name: str) -> WheelMetadata:
    """Load .dist-info once, skipping RECORD, which pip writes at install time."""
    try:
        info_dir = wheel_dist_info_dir(wheel_zip, name)
        files = {}
        for member, _, path in _dist_info_members(wheel_zip):
            if member.is_dir() or path == "RECORD":
                continue

            files[path] = read_wheel_metadata_file(wheel_zip, member)

        metadata = wheel_metadata(files, info_dir)
        version = wheel_version(metadata)
        if "METADATA" not in files:
            raise UnsupportedWheel(f"{info_dir}/METADATA is missing")
    except UnsupportedWheel as e:
        raise UnsupportedWheel(f"{name} has an invalid wheel, {e}") from e

    check_compatibility(version, name)
    return WheelMetadata(info_dir, metadata, files)


def wheel_member_parts(source: ZipFile, member: ZipInfo) -> list[str]:
    """Split a wheel path using POSIX separators on all hosts."""
    parts = member.filename.split("/")
    if "" in parts or "." in parts:
        parts = [part for part in parts if part and part != "."]

    # Resolving ".." could move a file into a different installation scheme.
    if not parts or member.filename.startswith("/") or ".." in parts:
        raise UnsupportedWheel(
            f"The wheel {source.filename!r} contains an invalid path: "
            f"{member.filename!r}"
        )

    return parts


def _dist_info_members(source: ZipFile) -> Iterator[tuple[ZipInfo, str, str]]:
    for member in source.infolist():
        if ".dist-info" not in member.filename:
            continue

        parts = wheel_member_parts(source, member)
        if parts[0].endswith(".dist-info"):
            yield member, parts[0], "/".join(parts[1:])


def wheel_dist_info_dir(source: ZipFile, name: str) -> str:
    """Returns the name of the contained .dist-info directory.

    Raises AssertionError or UnsupportedWheel if not found, >1 found, or
    it doesn't match the provided name.
    """
    info_dirs = sorted({directory for _, directory, _ in _dist_info_members(source)})

    if not info_dirs:
        raise UnsupportedWheel(".dist-info directory not found")

    if len(info_dirs) > 1:
        raise UnsupportedWheel(
            "multiple .dist-info directories found: {}".format(", ".join(info_dirs))
        )

    info_dir = info_dirs[0]

    info_dir_name = canonicalize_name(info_dir)
    canonical_name = canonicalize_name(name)
    if not info_dir_name.startswith(canonical_name):
        raise UnsupportedWheel(
            f".dist-info directory {info_dir!r} does not start with {canonical_name!r}"
        )

    return info_dir


def read_wheel_metadata_file(source: ZipFile, member: ZipInfo) -> bytes:
    try:
        return source.read(member)
    except _METADATA_READ_ERRORS as e:
        raise UnsupportedWheel(f"could not read {member.filename!r} file: {e!r}") from e


def wheel_metadata(files: dict[str, bytes], dist_info_dir: str) -> Message:
    path = f"{dist_info_dir}/WHEEL"
    try:
        wheel_text = files["WHEEL"].decode()
    except KeyError as e:
        raise UnsupportedWheel(f"could not read {path!r} file") from e
    except UnicodeDecodeError as e:
        raise UnsupportedWheel(f"error decoding {path!r}: {e!r}") from e

    # FeedParser (used by Parser) does not raise any exceptions. The returned
    # message may have .defects populated, but for backwards-compatibility we
    # currently ignore them.
    return Parser().parsestr(wheel_text)


def wheel_version(wheel_data: Message) -> tuple[int, ...]:
    """Given WHEEL metadata, return the parsed Wheel-Version.
    Otherwise, raise UnsupportedWheel.
    """
    version_text = wheel_data["Wheel-Version"]
    if version_text is None:
        raise UnsupportedWheel("WHEEL is missing Wheel-Version")

    version = version_text.strip()

    try:
        return tuple(map(int, version.split(".")))
    except ValueError:
        raise UnsupportedWheel(f"invalid Wheel-Version: {version!r}")


def check_compatibility(version: tuple[int, ...], name: str) -> None:
    """Raises errors or warns if called with an incompatible Wheel-Version.

    pip should refuse to install a Wheel-Version that's a major series
    ahead of what it's compatible with (e.g 2.0 > 1.1); and warn when
    installing a version only minor version ahead (e.g 1.2 > 1.1).

    version: a 2-tuple representing a Wheel-Version (Major, Minor)
    name: name of wheel or package to raise exception about

    :raises UnsupportedWheel: when an incompatible Wheel-Version is given
    """
    if version[0] > VERSION_COMPATIBLE[0]:
        raise UnsupportedWheel(
            "{}'s Wheel-Version ({}) is not compatible with this version "
            "of pip".format(name, ".".join(map(str, version)))
        )
    elif version > VERSION_COMPATIBLE:
        logger.warning(
            "Installing from a newer Wheel-Version (%s)",
            ".".join(map(str, version)),
        )
