import ctypes
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from pip._internal.commands.install import InstallCommand
from pip._internal.locations import get_scheme

if sys.platform == "win32":
    from pip._internal.operations.install import windows
else:
    pytest.skip("Windows permissions", allow_module_level=True)

assert sys.platform == "win32"


def _dacl(path: Path) -> bytes:
    # A self-relative security descriptor containing just the DACL.
    get_security = ctypes.WinDLL("advapi32").GetFileSecurityW
    size = ctypes.c_ulong()
    get_security(str(path), 4, None, 0, ctypes.byref(size))
    data = ctypes.create_string_buffer(size.value)
    if not get_security(str(path), 4, data, len(data), ctypes.byref(size)):
        raise ctypes.WinError()
    return data.raw


def _populate(root: Path, name: str) -> None:
    (root / name / "sub").mkdir(parents=True)
    (root / name / "sub/mod.py").write_text("new")
    (root / f"{name}.py").write_text("new")


@pytest.mark.parametrize("upgrade", [False, True])
@pytest.mark.parametrize("permissions", ["recursive", "immediate", "private", "none"])
def test_target_inherits_permissions(
    tmp_path: Path, upgrade: bool, permissions: str
) -> None:
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    if permissions == "none":
        # Owner rights on this directory only. New children get default ACLs.
        subprocess.run(
            ["icacls", str(target), "/inheritance:r", "/grant:r", "*S-1-3-4:F"],
            check=True,
        )
    elif permissions != "private":
        flags = "(OI)(CI)" if permissions == "recursive" else "(OI)(CI)(NP)"
        subprocess.run(
            ["icacls", str(target), "/grant", f"*S-1-1-0:{flags}RX"], check=True
        )
    _populate(target, "control")
    if upgrade:
        (target / "pkg").mkdir()
        (target / "pkg/old.py").touch()
        (target / "pkg.py").write_text("old")

    with windows.target_home(str(target)) as (home, copy):
        assert not copy
        scheme = get_scheme("", home=home)
        _populate(Path(scheme.purelib), "pkg")
        _populate(Path(scheme.data), "assets")
        with mock.patch.object(shutil, "copytree", side_effect=AssertionError):
            InstallCommand("install", "")._handle_target_dir(str(target), home, upgrade)

    for name in ["pkg", "assets"]:
        for suffix in ["", "/sub", "/sub/mod.py", ".py"]:
            assert _dacl(target / f"{name}{suffix}") == _dacl(
                target / f"control{suffix}"
            )
        assert (target / f"{name}.py").read_text() == "new"
        assert (target / name / "sub/mod.py").read_text() == "new"
    assert not (target / "pkg/old.py").exists()
    assert not list(target.glob(".pip-*"))


def test_missing_target(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    subprocess.run(
        ["icacls", str(parent), "/grant", "*S-1-1-0:(OI)(CI)(NP)RX"], check=True
    )
    target = parent / "missing" / "target"

    with windows.target_home(str(target)) as (home, copy):
        assert not copy
        _populate(Path(get_scheme("", home=home).purelib), "pkg")
        assert not (parent / "missing").exists()
        InstallCommand("install", "")._handle_target_dir(
            str(target), home, upgrade=False
        )

    _populate(target, "control")
    assert _dacl(target / "pkg") == _dacl(target / "control")
    assert _dacl(target / "pkg.py") == _dacl(target / "control.py")


def test_inherited_creator_owner(tmp_path: Path) -> None:
    # Reproduce a legacy volume ACL. icacls would also enable automatic
    # inheritance, changing how the CREATOR OWNER entry propagates.
    parent = tmp_path / "parent"
    parent.mkdir()
    advapi = ctypes.WinDLL("advapi32")
    descriptor = ctypes.c_void_p()
    assert advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        "D:(A;OICI;FA;;;OW)(A;OICIIO;GA;;;CO)", 1, ctypes.byref(descriptor), None
    )
    try:
        assert advapi.SetFileSecurityW(str(parent), 4, descriptor)
    finally:
        ctypes.WinDLL("kernel32").LocalFree(descriptor)

    target = parent / "target"
    target.mkdir()
    _populate(target, "control")
    with windows.target_home(str(target)) as (home, copy):
        assert not copy
        _populate(Path(get_scheme("", home=home).purelib), "pkg")
        InstallCommand("install", "")._handle_target_dir(
            str(target), home, upgrade=False
        )

    assert _dacl(target / "pkg") == _dacl(target / "control")
    assert _dacl(target / "pkg/sub") == _dacl(target / "control/sub")


@pytest.mark.parametrize("directory", [False, True])
def test_target_rollback_after_rename_failure(tmp_path: Path, directory: bool) -> None:
    source = tmp_path / "staged"
    dest = tmp_path / "installed"
    for path, content in [(source, "new"), (dest, "old")]:
        if directory:
            path.mkdir()
            path = path / "module.py"
        path.write_text(content)

    # An open file prevents Windows from renaming the item containing it.
    file = source / "module.py" if directory else source
    with file.open("rb"), pytest.raises(PermissionError):
        windows.move_target_item(str(source), str(dest), replace=True, copy=False)

    assert (dest / "module.py" if directory else dest).read_text() == "old"
    assert not list(tmp_path.glob(".pip-*"))


def test_copy_fallback(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    subprocess.run(["icacls", str(target), "/grant", "*S-1-1-0:(OI)(CI)RX"], check=True)
    _populate(target, "control")

    # If the staged descriptor does not match the original after applying
    # it, the incomplete staging layout must be discarded.
    with mock.patch.object(windows, "_read_dacl", side_effect=[_dacl(target), None]):
        with windows.target_home(str(target)) as (home, copy):
            assert copy
            _populate(Path(get_scheme("", home=home).purelib), "pkg")
            InstallCommand("install", "")._handle_target_dir(
                str(target), home, upgrade=False, copy_items=copy
            )

    assert _dacl(target / "pkg/sub/mod.py") == _dacl(target / "control/sub/mod.py")
    assert _dacl(target / "pkg.py") == _dacl(target / "control.py")
    assert not (target / "t").exists()


def test_copy_failure_preserves_existing_item(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    dest = tmp_path / "installed"
    dest.mkdir()
    (dest / "old").touch()

    with mock.patch.object(shutil, "copytree", side_effect=OSError("failed")):
        with pytest.raises(OSError, match="failed"):
            windows.move_target_item(str(source), str(dest), replace=True, copy=True)

    assert list(dest.iterdir()) == [dest / "old"]
    assert not list(tmp_path.glob(".pip-*"))


def test_target_long_pending_path(tmp_path: Path) -> None:
    if len(str(tmp_path)) >= 190:
        pytest.skip("Test directory too long for a MAX_PATH control")
    source = tmp_path / "source"
    source.mkdir()
    name = "f" * 60 + ".py"
    (source / name).write_text("new")
    target = tmp_path / ("x" * (190 - len(str(tmp_path))))
    target.mkdir()
    dest = target / "pkg"
    assert len(str(dest / name)) < 260

    # The temporary basename makes the intermediate path exceed MAX_PATH.
    pending = windows._sibling(str(dest))
    assert len(os.path.join(pending, name)) > 260
    assert pending.startswith("\\\\?\\")
    windows.move_target_item(str(source), str(dest), replace=False, copy=True)

    assert (dest / name).read_text() == "new"
