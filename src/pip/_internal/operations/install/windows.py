"""Stage Windows --target installs with the destination's inherited permissions."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pip._internal.locations import get_scheme
from pip._internal.utils.logging import getLogger
from pip._internal.utils.temp_dir import TempDirectory

assert sys.platform == "win32"

logger = getLogger(__name__)

_DACL_SECURITY_INFORMATION = 4
_SE_DACL_AUTO_INHERIT_REQ = 0x0100


def _read_dacl(path: Path) -> bytes | None:
    """Read a self-relative descriptor with just the DACL and its control flags."""
    import ctypes

    get_security = ctypes.WinDLL("advapi32").GetFileSecurityW
    size = ctypes.c_ulong()
    get_security(str(path), _DACL_SECURITY_INFORMATION, None, 0, ctypes.byref(size))
    if not size.value:
        return None
    data = ctypes.create_string_buffer(size.value)
    if not get_security(
        str(path), _DACL_SECURITY_INFORMATION, data, len(data), ctypes.byref(size)
    ):
        return None
    return data.raw[: size.value]


def _make_parent(source: Path, destination: Path) -> bool:
    """Create an empty directory whose children inherit as they would in source."""
    try:
        import ctypes
    except ImportError:
        return False

    advapi = ctypes.WinDLL("advapi32")
    if not hasattr(advapi, "GetFileSecurityW") or not hasattr(
        advapi, "SetFileSecurityW"
    ):
        return False
    original = _read_dacl(source)
    if original is None:
        return False

    # Use SetFileSecurityW here despite its legacy status. SetNamedSecurityInfo
    # recalculates inherited entries against the temporary parent. Protecting
    # the DACL instead can change how CREATOR OWNER propagates to children.
    # Request auto-inheritance to retain SE_DACL_AUTO_INHERITED when set.
    descriptor = ctypes.create_string_buffer(original)
    if not advapi.SetSecurityDescriptorControl(
        descriptor, _SE_DACL_AUTO_INHERIT_REQ, _SE_DACL_AUTO_INHERIT_REQ
    ):
        return False
    destination.mkdir()
    if not advapi.SetFileSecurityW(
        str(destination), _DACL_SECURITY_INFORMATION, descriptor
    ):
        return False
    return _read_dacl(destination) == original


@contextmanager
def target_home(target: str) -> Iterator[tuple[str, bool]]:
    """Yield the install home and whether publishing requires a copy."""
    parent = Path(target)
    depth = 0
    while not parent.is_dir() and parent != parent.parent:
        parent = parent.parent
        depth += 1

    # Keep the private temporary directory intact. Prefer the target volume
    # so even a --target on a different drive can use a rename.
    temp = os.path.realpath(tempfile.gettempdir())
    same_volume = parent.stat().st_dev == os.stat(temp).st_dev
    # On Python 3.10 sysconfig leaves forward slashes in extended paths.
    if sys.version_info >= (3, 11):
        temp = _extended_path(temp if same_volume else str(parent))
    path = tempfile.mkdtemp(prefix="pip-t-", dir=temp)
    with TempDirectory(path=path, delete=True, kind="target"):
        if sys.version_info < (3, 11) and not same_volume:
            yield path, True
            return

        try:
            home = _prepare_home(Path(path) / "t", parent, depth)
        except OSError as error:
            logger.debug("Could not stage with target permissions: %s", error)
            home = None

        if home is None:
            # A failed setup can leave an incomplete directory structure.
            # Start the copy fallback in a separate, empty install home.
            yield os.path.join(path, "copy"), True
        else:
            yield str(home), False


def _prepare_home(home: Path, parent: Path, depth: int) -> Path | None:
    if not _make_parent(parent, home):
        return None

    # Reproduce missing levels without creating the target early. An
    # inherited permission can apply only to immediate children.
    for _ in range(depth):
        home /= "t"
        home.mkdir()

    # pip flattens the home scheme into one directory. Library entries
    # must inherit as direct children of the target, just like data.
    scheme = get_scheme("", home=str(home))
    for lib in {Path(scheme.purelib), Path(scheme.platlib)} - {home}:
        if not lib.is_relative_to(home):
            return None
        lib.parent.mkdir(parents=True, exist_ok=True)
        if not _make_parent(home, lib):
            return None
    return home


def _extended_path(path: str) -> str:
    """Keep temporary names from pushing valid paths over MAX_PATH."""
    if path.startswith(("\\\\?\\", "\\\\.\\")):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def _sibling(path: str) -> str:
    return os.path.join(
        _extended_path(os.path.dirname(path)), f".pip-{uuid.uuid4().hex}"
    )


def _cleanup(path: str) -> None:
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
    except OSError as error:
        logger.warning("Failed to remove temporary item %s: %s", path, error)


def _publish(source: str, destination: str, replace: bool) -> None:
    if not replace:
        os.rename(source, destination)
        return
    if not os.path.isdir(destination) and not os.path.isdir(source):
        os.replace(source, destination)
        return

    # Windows cannot replace a directory in one operation.
    backup = _sibling(destination)
    os.rename(destination, backup)
    try:
        os.rename(source, destination)
    except BaseException:
        try:
            os.rename(backup, destination)
        except OSError as error:
            logger.error("Could not restore %s from %s: %s", destination, backup, error)
        raise
    _cleanup(backup)


def move_target_item(
    source: str, destination: str, *, replace: bool, copy: bool
) -> None:
    if not copy:
        try:
            _publish(source, destination, replace)
        except OSError as error:
            if error.winerror != 17:  # ERROR_NOT_SAME_DEVICE
                raise
        else:
            return

    # If we couldn't obtain or apply the DACL, let Windows create each
    # object under the destination before replacing an old installation.
    pending = _sibling(destination)
    created = False
    try:
        if os.path.isdir(source):
            os.mkdir(pending)
            created = True
            shutil.copytree(source, pending, symlinks=True, dirs_exist_ok=True)
        else:
            with open(pending, "xb"):
                created = True
            shutil.copy2(source, pending)
        _publish(pending, destination, replace)
    except BaseException:
        if created:
            _cleanup(pending)
        raise
