"""Tests for wheel binary packages and .dist-info."""

from __future__ import annotations

import csv
import os
import pathlib
import sys
import textwrap
from dataclasses import replace
from email import message_from_string
from importlib.util import cache_from_source
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZIP_DEFLATED, ZipExtFile, ZipFile

import pytest

from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.utils import canonicalize_name

from pip._internal.exceptions import BlockedImportError, InstallationError
from pip._internal.locations import get_scheme
from pip._internal.metadata import get_environment
from pip._internal.models.direct_url import (
    DIRECT_URL_METADATA_NAME,
    ArchiveInfo,
    DirectUrl,
)
from pip._internal.models.scheme import Scheme
from pip._internal.operations.install import wheel
from pip._internal.operations.install.wheel import get_console_script_specs
from pip._internal.utils.compat import WINDOWS
from pip._internal.utils.misc import FILE_CHUNK_SIZE, hash_file
from pip._internal.utils.unpacking import unpack_file

from tests.lib import DATA_DIR, TestData
from tests.lib.wheel import Record, digest, make_wheel, read_record


@pytest.mark.parametrize(
    "console_scripts",
    [
        "pip = pip._internal.main:pip",
        "pip:pip = pip._internal.main:pip",
        "進入點 = 套件.模組:函式",
    ],
)
def test_get_entrypoints(tmp_path: pathlib.Path, console_scripts: str) -> None:
    entry_points_text = f"""
        [console_scripts]
        {console_scripts}
        [section]
        common:one = module:func
        common:two = module:other_func
    """

    distribution = make_wheel(
        "simple",
        "0.1.0",
        extra_metadata_files={
            "entry_points.txt": entry_points_text,
        },
    ).as_distribution("simple")

    entry_point, entry_point_value = console_scripts.split(" = ")
    assert wheel.get_entrypoints(distribution) == ({entry_point: entry_point_value}, {})


def test_get_entrypoints_no_entrypoints(tmp_path: pathlib.Path) -> None:
    distribution = make_wheel("simple", "0.1.0").as_distribution("simple")

    console, gui = wheel.get_entrypoints(distribution)
    assert console == {}
    assert gui == {}


def test_install_reads_entry_points_from_open_wheel(tmp_path: Path) -> None:
    package = make_wheel("sample", "1.0", console_scripts=["tool = sample:main"])
    scheme = get_scheme("sample", home=str(tmp_path / "installed"))

    # The filename may refer to a different wheel after the archive is opened.
    path = make_wheel("sample", "1.0").save_to_dir(tmp_path)
    with patch.object(wheel, "ZipFile", return_value=package.as_zipfile()):
        wheel.install_wheel("sample", path, scheme, "sample")

    script = Path(scheme.scripts) / ("tool.exe" if WINDOWS else "tool")
    assert script.is_file()


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Root-Is-Purelib: true", True),
        ("Root-Is-Purelib: false", False),
        ("Root-Is-Purelib: hello", False),
        ("", False),
        ("root-is-purelib: true", True),
        ("root-is-purelib: True", True),
    ],
)
def test_wheel_root_is_purelib(text: str, expected: bool) -> None:
    assert wheel.wheel_root_is_purelib(message_from_string(text)) == expected


def test_dist_from_broken_wheel_fails(data: TestData) -> None:
    from pip._internal.exceptions import InvalidWheel
    from pip._internal.metadata import FilesystemWheel, get_wheel_distribution

    package = data.packages.joinpath("corruptwheel-1.0-py2.py3-none-any.whl")
    with pytest.raises(InvalidWheel):
        get_wheel_distribution(
            FilesystemWheel(os.fspath(package)), canonicalize_name("brokenwheel")
        )


class TestWheelFile:
    def test_unpack_wheel_no_flatten(self, tmpdir: Path) -> None:
        filepath = os.path.join(DATA_DIR, "packages", "meta-1.0-py2.py3-none-any.whl")
        unpack_file(filepath, os.fspath(tmpdir))
        assert os.path.isdir(os.path.join(tmpdir, "meta-1.0.dist-info"))


@pytest.mark.parametrize(
    "error",
    [BlockedImportError("Unexpected import"), ModuleNotFoundError("Unavailable")],
)
def test_wheel_compilation_import_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    path = tmp_path / "sample.py"
    path.write_text("value = 42\n")
    monkeypatch.setattr(wheel.compileall, "compile_file", Mock(side_effect=error))

    assert wheel._compile_wheel_file(str(path)) is False


def test_generated_file_does_not_remove_renamed_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        wheel.os, "unlink", Mock(side_effect=BlockedImportError("Unexpected removal"))
    )
    path = tmp_path / "INSTALLER"

    with wheel._generate_file(str(path), 0o644) as file:
        file.write(b"pip\n")

    assert path.read_bytes() == b"pip\n"


def test_record_paths_relative_to_library(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    module = lib / "sample" / "module.py"
    script = tmp_path / "bin" / "tool"

    assert wheel._fs_to_record_path(str(module), str(lib)) == "sample/module.py"
    assert wheel._fs_to_record_path(str(script), str(lib)) == "../bin/tool"


@pytest.mark.skipif(not WINDOWS, reason="Windows drive and extended-length paths")
def test_record_paths_on_windows() -> None:
    lib = r"C:\env\Lib\site-packages"
    assert wheel._fs_to_record_path(r"D:\bin\tool.exe", lib) == "D:/bin/tool.exe"

    lib = r"\\server\share\lib"
    script = r"\\server\other\bin\tool.exe"
    assert wheel._fs_to_record_path(script, lib) == "//server/other/bin/tool.exe"

    lib = r"\\?\C:\env\Lib\site-packages"
    module = lib + r"\sample\module.py"
    script = r"\\?\C:\env\Scripts\tool.exe"

    assert wheel._fs_to_record_path(module, lib) == "sample/module.py"
    assert wheel._fs_to_record_path(script, lib) == script


@pytest.mark.parametrize(
    "record",
    [None, b"\xff", b"sample/RECORD,sha256=wrong,99\nsample/RECORD,,\n./,,\n"],
    ids=["absent", "invalid-utf8", "stale"],
)
def test_record_matches_installed_files(tmp_path: Path, record: bytes | None) -> None:
    """The same files and hashes should result from any archive RECORD."""
    wheel_path = make_wheel(
        "sample",
        "1.0",
        extra_files={
            "sample/data": "old",
            "sample/RECORD": "",
            "sample/mod.py": "def main(): pass\n",
        },
        extra_data_files={
            "purelib/sample/data": b"replacement",
            "./scripts/example-script.py": b"skipped wrapper",
        },
        console_scripts=["example = sample.mod:main"],
        record=record,
    ).save_to_dir(tmp_path)
    destination = tmp_path / "installed"
    scheme = get_scheme("sample", home=str(destination))

    wheel.install_wheel("sample", wheel_path, scheme, "sample", requested=True)

    lib = Path(scheme.purelib)
    assert (lib / "sample/data").read_bytes() == b"replacement"
    assert (lib / "sample/RECORD").read_bytes() == b""
    assert not (Path(scheme.scripts) / "example-script.py").exists()

    # Scanning the destination would miss files omitted from both the install
    # and its RECORD.
    info = lib / "sample-1.0.dist-info"
    source = lib / "sample/mod.py"
    bytecode = Path(cache_from_source(str(source)))
    launcher = Path(scheme.scripts) / ("example.exe" if WINDOWS else "example")
    paths = [
        source,
        bytecode,
        launcher,
        lib / "sample/RECORD",
        lib / "sample/data",
        info / "METADATA",
        info / "WHEEL",
        info / "entry_points.txt",
        info / "INSTALLER",
        info / "REQUESTED",
        info / "RECORD",
    ]

    expected = []
    for path in paths:
        assert path.is_file()
        name = Path(os.path.relpath(path, lib)).as_posix()
        if path in (info / "RECORD", bytecode):
            expected.append(Record(name, "", ""))
        else:
            contents = path.read_bytes()
            expected.append(Record(name, digest(contents), str(len(contents))))

    assert read_record(info / "RECORD") == sorted(expected)


def test_wheel_without_metadata_is_rejected(tmp_path: Path) -> None:
    path = make_wheel("sample", "1.0", metadata=None).save_to_dir(tmp_path)
    scheme = get_scheme("sample", home=str(tmp_path / "installed"))

    with pytest.raises(InstallationError):
        wheel.install_wheel("sample", path, scheme, "sample")

    assert not Path(scheme.purelib).exists()


@pytest.mark.parametrize("rollback_on_error", [False, True])
def test_failed_install_records_only_written_files(
    tmp_path: Path, rollback_on_error: bool
) -> None:
    path = make_wheel(
        "sample",
        "1.0",
        extra_files={"sample.py": "value = 42"},
        extra_data_files={"scripts/tool": "script"},
    ).save_to_dir(tmp_path)
    scheme = get_scheme("sample", home=str(tmp_path / "installed"))
    existing = Path(scheme.scripts) / "tool"
    existing.mkdir(parents=True)

    with pytest.raises(OSError):
        wheel.install_wheel(
            "sample", path, scheme, "sample", rollback_on_error=rollback_on_error
        )

    assert existing.is_dir()
    if rollback_on_error:
        assert not (Path(scheme.purelib) / "sample.py").exists()
        return

    assert (Path(scheme.purelib) / "sample.py").read_text() == "value = 42"
    rows = read_record(Path(scheme.purelib) / "sample-1.0.dist-info/RECORD")
    assert "sample.py" in {row.path for row in rows}
    assert wheel._fs_to_record_path(str(existing), scheme.purelib) not in {
        row.path for row in rows
    }


def test_bad_empty_member_preserves_existing_file(tmp_path: Path) -> None:
    package = make_wheel("sample", "1.0", extra_files={"empty.dat": b""})

    # Change only the local header, leaving the central directory intact.
    path = tmp_path / "sample-1.0-py3-none-any.whl"
    path.write_bytes(package.as_bytes().replace(b"empty.dat", b"other.dat", 1))
    scheme = get_scheme("sample", home=str(tmp_path / "installed"))
    destination = Path(scheme.purelib) / "empty.dat"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"original")

    with pytest.raises(InstallationError, match=r"empty\.dat"):
        wheel.install_wheel("sample", str(path), scheme, "sample")

    assert destination.read_bytes() == b"original"


def test_corrupt_compressed_member(tmp_path: Path) -> None:
    path = Path(make_wheel("sample", "1.0").save_to_dir(tmp_path))
    with path.open("r+b") as f:
        with (
            ZipFile(f, "a", compression=ZIP_DEFLATED) as archive,
            archive.open("broken.dat", "w") as member,
        ):
            start = f.tell()
            member.write(b"payload")

        # Damage the compressed stream, leaving the ZIP headers intact.
        f.seek(start)
        f.write(b"\xff")

    scheme = get_scheme("sample", home=str(tmp_path / "installed"))

    with pytest.raises(InstallationError, match=r"broken\.dat"):
        wheel.install_wheel("sample", str(path), scheme, "sample")

    assert not (Path(scheme.purelib) / "broken.dat").exists()


def test_corrupt_last_block_records_partial_file(tmp_path: Path) -> None:
    # Put the damaged bytes beyond the first copy block.
    payload = b"x" * FILE_CHUNK_SIZE + b"tail"
    package = make_wheel("sample", "1.0", extra_files={"large.dat": payload})
    path = tmp_path / "sample-1.0-py3-none-any.whl"
    path.write_bytes(package.as_bytes().replace(b"xtail", b"xbad!", 1))
    scheme = get_scheme("sample", home=str(tmp_path / "installed"))

    with pytest.raises(InstallationError, match=r"large\.dat"):
        wheel.install_wheel("sample", str(path), scheme, "sample")

    assert (Path(scheme.purelib) / "large.dat").is_file()
    rows = read_record(Path(scheme.purelib) / "sample-1.0.dist-info/RECORD")
    assert Record("large.dat", "", "") in rows


@pytest.mark.parametrize("kind", ["hardlink", "symlink", "dangling"])
def test_replace_file_links(tmp_path: Path, kind: str) -> None:
    wheel_path = make_wheel(
        "sample",
        "1.0",
        extra_files={"sample.dat": "replacement"},
        console_scripts=["example = sample:main"],
    ).save_to_dir(tmp_path)
    scheme = get_scheme("sample", home=str(tmp_path / "installed"))
    data = Path(scheme.purelib) / "sample.dat"
    marker = Path(scheme.purelib) / "sample-1.0.dist-info" / "REQUESTED"
    script = Path(scheme.scripts) / ("example.exe" if WINDOWS else "example")
    target = tmp_path / "original"
    if kind != "dangling":
        target.write_bytes(b"original")

    for dest in (data, marker, script):
        dest.parent.mkdir(parents=True, exist_ok=True)
        if kind == "hardlink":
            dest.hardlink_to(target)
            continue

        try:
            dest.symlink_to(target)
        except OSError as error:
            if sys.platform == "win32" and error.winerror == 1314:
                pytest.skip("Creating symlinks requires additional privileges")
            raise

    wheel.install_wheel("sample", wheel_path, scheme, "sample", requested=True)

    for dest in (data, marker, script):
        assert dest.is_file()
        assert not dest.is_symlink()
    assert data.read_bytes() == b"replacement"
    assert marker.read_bytes() == b""

    if kind == "dangling":
        assert not target.exists()
    else:
        assert target.read_bytes() == b"original"


def test_record_hashes_scripts_across_copy_blocks(tmp_path: Path) -> None:
    # Both the shebang and the payload span more than one copy block.
    payload = b"x" * (FILE_CHUNK_SIZE + 1)
    wheel_path = make_wheel(
        "sample",
        "1.0",
        extra_data_files={
            "scripts/rewrite": b"#!python " + payload + b"\n" + payload,
            "scripts/preserve": payload,
        },
    ).save_to_dir(tmp_path)
    scheme = get_scheme("sample", home=str(tmp_path / "installed"))

    wheel.install_wheel("sample", wheel_path, scheme, "sample")

    info = Path(scheme.purelib) / "sample-1.0.dist-info"
    rows = read_record(info / "RECORD")

    shebang = b"#!" + os.fsencode(sys.executable) + os.linesep.encode("ascii")
    for name, contents in [("rewrite", shebang + payload), ("preserve", payload)]:
        path = Path(scheme.scripts) / name
        assert path.read_bytes() == contents
        relative = Path(os.path.relpath(path, scheme.purelib)).as_posix()
        assert Record(relative, digest(contents), str(len(contents))) in rows


def test_blocked_preparation_preserves_existing_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed reinstall must leave the existing installation byte for byte intact."""
    path = make_wheel(
        "sample", "1.0", extra_files={"sample/__init__.py": "value = 42\n"}
    ).save_to_dir(tmp_path)
    installed = tmp_path / "installed"
    scheme = get_scheme("sample", home=str(installed))

    wheel.install_wheel("sample", str(path), scheme=scheme, req_description="sample")
    before = {p: p.read_bytes() for p in installed.rglob("*") if p.is_file()}

    monkeypatch.setattr(
        wheel, "get_entrypoints", Mock(side_effect=BlockedImportError("preparation"))
    )

    with pytest.raises(InstallationError):
        wheel.install_wheel(
            "sample", str(path), scheme=scheme, req_description="sample"
        )

    assert {p: p.read_bytes() for p in installed.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize(
    "partial_copy, rollback_on_error, recovery_error",
    [
        (False, False, None),
        (True, False, None),
        (False, True, None),
        (True, True, None),
        (True, True, PermissionError("Cannot remove copied file")),
        (True, True, BlockedImportError("Cold import during cleanup")),
        (True, False, PermissionError("Cannot write recovery metadata")),
        (True, False, BlockedImportError("Cold import during recovery")),
    ],
)
def test_blocked_copy_records_only_written_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    partial_copy: bool,
    rollback_on_error: bool,
    recovery_error: Exception | None,
) -> None:
    """Recovery must record partial writes without claiming untouched files."""
    path = make_wheel(
        "sample",
        "1.0",
        metadata=None,
        extra_files={
            "sample/a_source.py": "value = 42\n",
            "./sample-1.0.dist-info/METADATA": "Name: sample\nVersion: 1.0\n",
            "sample/z_foreign.py": "value = 43\n",
        },
    ).save_to_dir(tmp_path)
    scheme = get_scheme("sample", home=str(tmp_path / "installed"))
    lib = Path(scheme.purelib)

    # Seed a file the wheel lists but has not written.
    foreign = lib / "sample/z_foreign.py"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("not installed by this wheel\n")

    if partial_copy:
        original_read = ZipExtFile.read

        def read(source: ZipExtFile, n: int = -1) -> bytes:
            if source.name != "sample/a_source.py":
                return original_read(source, n)

            # Deliver a real prefix of the member, then fail on the next read.
            if source.tell():
                raise BlockedImportError("Unexpected import during copying")

            return original_read(source, len(b"value"))

        monkeypatch.setattr(ZipExtFile, "read", read)
    else:
        monkeypatch.setattr(
            wheel.ZipBackedFile, "save", Mock(side_effect=BlockedImportError("cold"))
        )

    if recovery_error is not None and rollback_on_error:
        original_unlink = wheel.os.unlink

        def unlink(path: str) -> None:
            if Path(path) == lib / "sample/a_source.py":
                raise recovery_error
            original_unlink(path)

        monkeypatch.setattr(wheel.os, "unlink", unlink)
    elif recovery_error is not None:
        original_replace = wheel.replace

        def replace(src: str, dest: str) -> None:
            if Path(dest) == lib / "sample-1.0.dist-info/METADATA":
                raise recovery_error
            original_replace(src, dest)

        monkeypatch.setattr(wheel, "replace", replace)

    with pytest.raises(InstallationError) as error:
        wheel.install_wheel(
            "sample",
            str(path),
            scheme=scheme,
            req_description="sample",
            rollback_on_error=rollback_on_error,
        )

    assert foreign.read_text() == "not installed by this wheel\n"
    if recovery_error is not None:
        if rollback_on_error:
            assert "Could not remove incomplete installation of 'sample'" in str(
                error.value
            )
        else:
            assert "Could not write recovery metadata for 'sample'" in str(error.value)
            assert repr(str(lib / "sample-1.0.dist-info")) in str(error.value)
        assert str(recovery_error) in str(error.value)
        assert "Unexpected import during copying" in str(error.value)
        assert error.value.__cause__ is not None
        assert error.value.__cause__.__cause__ is recovery_error
        return

    if rollback_on_error:
        assert not (lib / "sample-1.0.dist-info").exists()
        assert not (lib / "sample/a_source.py").exists()
        return

    dist = get_environment([scheme.purelib]).get_distribution("sample")
    assert dist is not None
    assert dist.metadata["Name"] == "sample"
    assert dist.metadata["Version"] == "1.0"

    rows = read_record(lib / "sample-1.0.dist-info/RECORD")
    recorded = {row.path for row in rows}

    assert all(row.digest == row.size == "" for row in rows)
    assert "sample-1.0.dist-info/METADATA" in recorded
    assert "sample-1.0.dist-info/RECORD" in recorded
    assert "sample/z_foreign.py" not in recorded
    assert ("sample/a_source.py" in recorded) == partial_copy
    if partial_copy:
        assert (lib / "sample/a_source.py").read_bytes() == b"value"


@pytest.mark.parametrize("stage", ["scripts", "record"])
def test_blocked_finalization_retains_installed_file_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """Keep generated scripts uninstallable without claiming unwritten wrappers."""
    path = make_wheel(
        "sample",
        "1.0",
        extra_files={"sample/__init__.py": "def main(): pass\n"},
        extra_data_files={"purelib/sample-1.0.dist-info/RECORD": "stale"},
        entry_points={
            "console_scripts": ["created = sample:main", "unreached = sample:main"]
        },
    ).save_to_dir(tmp_path)
    scheme = get_scheme("sample", home=str(tmp_path / "installed"))
    suffix = ".exe" if WINDOWS else ""

    # Detect recovery records that claim an unwritten script.
    foreign = Path(scheme.scripts) / f"unreached{suffix}"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("not installed by this wheel\n")

    if stage == "scripts":
        original_make = wheel.PipScriptMaker.make

        def make(
            maker: wheel.PipScriptMaker,
            specification: str,
            options: dict[str, object] | None = None,
        ) -> list[str]:
            paths = original_make(maker, specification, options)
            # Fail before the caller receives the paths of the generated script.
            if specification.startswith("created ="):
                raise BlockedImportError("Unexpected import after writing a script")
            return paths

        monkeypatch.setattr(wheel.PipScriptMaker, "make", make)
    else:
        original_replace = wheel.replace

        def replace(src: str, dest: str) -> None:
            if Path(dest).name == "RECORD":
                # Fail once, just before publishing the completed RECORD.
                monkeypatch.setattr(wheel, "replace", original_replace)
                assert not Path(dest).exists()
                raise BlockedImportError("Unexpected import while writing RECORD")

            original_replace(src, dest)

        monkeypatch.setattr(wheel, "replace", replace)

    with pytest.raises(InstallationError, match="sample.*may be corrupt"):
        wheel.install_wheel(
            "sample", str(path), scheme=scheme, req_description="sample"
        )

    lib = Path(scheme.purelib)
    rows = read_record(lib / "sample-1.0.dist-info/RECORD")
    recorded = {row.path for row in rows}

    assert all(row.digest == row.size == "" for row in rows)
    assert "sample/__init__.py" in recorded
    assert "sample-1.0.dist-info/entry_points.txt" not in recorded
    scripts = Path(os.path.relpath(scheme.scripts, scheme.purelib)).as_posix()
    assert f"{scripts}/created{suffix}" in recorded
    assert (f"{scripts}/unreached{suffix}" in recorded) == (stage == "record")

    if stage == "scripts":
        dist = get_environment([scheme.purelib]).get_distribution("sample")
        assert dist is not None
        assert "unreached" not in {entry.name for entry in dist.iter_entry_points()}
        assert foreign.read_text() == "not installed by this wheel\n"


def test_blocked_rollback_preserves_unrelated_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Remove empty metadata subdirectories without deleting unrelated files."""
    path = make_wheel(
        "sample",
        "1.0",
        extra_files={"sample-1.0.dist-info/licenses/LICENSE": "Example license\n"},
        console_scripts=["example = sample:main"],
    ).save_to_dir(tmp_path)
    scheme = get_scheme("sample", home=str(tmp_path / "installed"))
    metadata = Path(scheme.purelib) / "sample-1.0.dist-info"
    foreign = metadata / "foreign" / "keep.txt"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("not installed by this wheel\n")
    monkeypatch.setattr(
        wheel.PipScriptMaker,
        "make_multiple",
        Mock(side_effect=BlockedImportError("cold import")),
    )

    with pytest.raises(InstallationError):
        wheel.install_wheel(
            "sample",
            str(path),
            scheme=scheme,
            req_description="sample",
            rollback_on_error=True,
        )

    assert foreign.read_text() == "not installed by this wheel\n"
    assert not (metadata / "licenses").exists()


class TestInstallUnpackedWheel:
    """
    Tests for moving files from wheel src to scheme paths
    """

    def prep(self, data: TestData, tmp_path: Path) -> None:
        # Since Path implements __add__, os.path.join returns a Path object.
        # Passing Path objects to interfaces expecting str (like
        # `compileall.compile_file`) can cause failures, so we normalize it
        # to a string here.
        tmpdir = str(tmp_path)
        self.name = "sample"
        self.wheelpath = make_wheel(
            "sample",
            "1.2.0",
            metadata_body=textwrap.dedent("""
                A sample Python project
                =======================

                ...
                """),
            metadata_updates={
                "Requires-Dist": ["peppercorn"],
            },
            extra_files={
                "sample/__init__.py": textwrap.dedent('''
                    __version__ = '1.2.0'

                    def main():
                        """Entry point for the application script"""
                        print("Call your main application code here")
                    '''),
                "sample/package_data.dat": "some data",
            },
            extra_metadata_files={
                "DESCRIPTION.rst": textwrap.dedent("""
                    A sample Python project
                    =======================

                    ...
                    """),
                "top_level.txt": "sample\n",
                "empty_dir/empty_dir/": "",
            },
            extra_data_files={
                "data/my_data/data_file": "some data",
            },
            entry_points={
                "console_scripts": ["sample = sample:main"],
                "gui_scripts": ["sample2 = sample:main"],
            },
        ).save_to_dir(tmpdir)
        self.req = Requirement("sample")
        self.src = os.path.join(tmpdir, "src")
        self.dest = os.path.join(tmpdir, "dest")
        self.scheme = Scheme(
            purelib=os.path.join(self.dest, "lib"),
            platlib=os.path.join(self.dest, "lib"),
            headers=os.path.join(self.dest, "headers"),
            scripts=os.path.join(self.dest, "bin"),
            data=os.path.join(self.dest, "data"),
        )
        self.src_dist_info = os.path.join(self.src, "sample-1.2.0.dist-info")
        self.dest_dist_info = os.path.join(
            self.scheme.purelib, "sample-1.2.0.dist-info"
        )

    def assert_permission(self, path: str, mode: int) -> None:
        target_mode = os.stat(path).st_mode & 0o777
        assert (target_mode & mode) == mode, oct(target_mode)

    def assert_installed(self, expected_permission: int) -> None:
        # lib
        assert os.path.isdir(os.path.join(self.scheme.purelib, "sample"))
        # dist-info
        metadata = os.path.join(self.dest_dist_info, "METADATA")
        self.assert_permission(metadata, expected_permission)
        record = os.path.join(self.dest_dist_info, "RECORD")
        self.assert_permission(record, expected_permission)
        # data files
        data_file = os.path.join(self.scheme.data, "my_data", "data_file")
        assert os.path.isfile(data_file)
        # package data
        pkg_data = os.path.join(self.scheme.purelib, "sample", "package_data.dat")
        assert os.path.isfile(pkg_data)

    def test_std_install(self, data: TestData, tmpdir: Path) -> None:
        self.prep(data, tmpdir)
        wheel.install_wheel(
            self.name,
            self.wheelpath,
            scheme=self.scheme,
            req_description=str(self.req),
        )
        self.assert_installed(0o644)

    @pytest.mark.parametrize("user_mask, expected_permission", [(0o27, 0o640)])
    def test_std_install_with_custom_umask(
        self, data: TestData, tmpdir: Path, user_mask: int, expected_permission: int
    ) -> None:
        """Test that the files created after install honor the permissions
        set when the user sets a custom umask"""

        prev_umask = os.umask(user_mask)
        try:
            self.prep(data, tmpdir)
            wheel.install_wheel(
                self.name,
                self.wheelpath,
                scheme=self.scheme,
                req_description=str(self.req),
            )
            self.assert_installed(expected_permission)
        finally:
            os.umask(prev_umask)

    def test_std_install_requested(self, data: TestData, tmpdir: Path) -> None:
        self.prep(data, tmpdir)
        wheel.install_wheel(
            self.name,
            self.wheelpath,
            scheme=self.scheme,
            req_description=str(self.req),
            requested=True,
        )
        self.assert_installed(0o644)
        requested_path = os.path.join(self.dest_dist_info, "REQUESTED")
        assert os.path.isfile(requested_path)

    def test_std_install_with_direct_url(self, data: TestData, tmpdir: Path) -> None:
        """Test that install_wheel creates direct_url.json metadata when
        provided with a direct_url argument. Also test that the RECORDS
        file contains an entry for direct_url.json in that case.
        Note direct_url.url is intentionally different from wheelpath,
        because wheelpath is typically the result of a local build.
        """
        self.prep(data, tmpdir)
        direct_url = DirectUrl(
            url="file:///home/user/archive.tgz",
            archive_info=ArchiveInfo(),
        )
        wheel.install_wheel(
            self.name,
            self.wheelpath,
            scheme=self.scheme,
            req_description=str(self.req),
            direct_url=direct_url,
        )
        direct_url_path = os.path.join(self.dest_dist_info, DIRECT_URL_METADATA_NAME)
        self.assert_permission(direct_url_path, 0o644)
        with open(direct_url_path, "rb") as f1:
            expected_direct_url_json = direct_url.to_json()
            direct_url_json = f1.read().decode("utf-8")
            assert direct_url_json == expected_direct_url_json
        # check that the direc_url file is part of RECORDS
        with open(os.path.join(self.dest_dist_info, "RECORD")) as f2:
            assert DIRECT_URL_METADATA_NAME in f2.read()

    def test_install_prefix(self, data: TestData, tmpdir: Path) -> None:
        prefix = os.path.join(os.path.sep, "some", "path")
        self.prep(data, tmpdir)
        scheme = get_scheme(
            self.name,
            user=False,
            home=None,
            root=str(tmpdir),  # Casting needed for CPython 3.10+. See GH-10358.
            isolated=False,
            prefix=prefix,
        )
        wheel.install_wheel(
            self.name,
            self.wheelpath,
            scheme=scheme,
            req_description=str(self.req),
        )

        bin_dir = "Scripts" if WINDOWS else "bin"
        assert os.path.exists(os.path.join(tmpdir, "some", "path", bin_dir))
        assert os.path.exists(os.path.join(tmpdir, "some", "path", "my_data"))

    def test_install_root_data_scheme(self, data: TestData, tmp_path: Path) -> None:
        self.prep(data, tmp_path)
        data_file = tmp_path / "root-data" / "data_file"
        # Use a root scheme while keeping every destination under tmp_path.
        data_path = data_file.relative_to(tmp_path.anchor).as_posix()
        self.scheme = replace(self.scheme, data=tmp_path.anchor)

        # Only the wheel's own top-level .data directory is relocated.
        ordinary = ["file.data", "other.data/purelib/a", "pkg/sample-1.2.0.data/b"]
        self.wheelpath = make_wheel(
            self.name,
            "1.2.0",
            extra_files=dict.fromkeys(ordinary, b"original"),
            extra_data_files={f"./data/{data_path}": "some data"},
        ).save_to_dir(str(tmp_path))

        wheel.install_wheel(
            self.name,
            self.wheelpath,
            scheme=self.scheme,
            req_description=str(self.req),
        )

        for path in ordinary:
            assert (Path(self.scheme.purelib) / path).read_bytes() == b"original"
        assert data_file.read_text() == "some data"
        record_path = os.path.relpath(data_file, self.scheme.purelib).replace(
            os.sep, "/"
        )
        with open(os.path.join(self.dest_dist_info, "RECORD"), newline="") as record:
            assert record_path in {row[0] for row in csv.reader(record)}

    def test_dist_info_contains_empty_dir(self, data: TestData, tmpdir: Path) -> None:
        """
        Test that empty dirs are not installed
        """
        # e.g. https://github.com/pypa/pip/issues/1632#issuecomment-38027275
        self.prep(data, tmpdir)
        wheel.install_wheel(
            self.name,
            self.wheelpath,
            scheme=self.scheme,
            req_description=str(self.req),
        )
        self.assert_installed(0o644)
        assert not os.path.isdir(os.path.join(self.dest_dist_info, "empty_dir"))

    @pytest.mark.parametrize(
        "path",
        [
            "/tmp/example",
            "../example",
            "./../example",
            "pkg/../example",
            "simple-0.1.0.data/purelib/../scripts/example",
        ],
    )
    def test_wheel_install_rejects_bad_paths(
        self, data: TestData, tmpdir: Path, path: str
    ) -> None:
        self.prep(data, tmpdir)
        wheel_path = make_wheel(
            "simple", "0.1.0", extra_files={path: "example contents\n"}
        ).save_to_dir(tmpdir)
        with pytest.raises(InstallationError) as e:
            wheel.install_wheel(
                "simple",
                str(wheel_path),
                scheme=self.scheme,
                req_description="simple",
            )

        exc_text = str(e.value)
        assert os.path.basename(wheel_path) in exc_text
        assert "example" in exc_text
        assert not (Path(self.scheme.scripts) / "example").exists()

    @pytest.mark.parametrize("entrypoint", ["hello = hello", "hello = hello:"])
    @pytest.mark.parametrize("entrypoint_type", ["console_scripts", "gui_scripts"])
    def test_invalid_entrypoints_fail(
        self, data: TestData, tmpdir: Path, entrypoint: str, entrypoint_type: str
    ) -> None:
        self.prep(data, tmpdir)
        wheel_path = make_wheel(
            "simple", "0.1.0", entry_points={entrypoint_type: [entrypoint]}
        ).save_to_dir(tmpdir)

        with pytest.raises(InstallationError):
            wheel.install_wheel(
                "simple",
                str(wheel_path),
                scheme=self.scheme,
                req_description="simple",
            )

        assert not Path(self.scheme.purelib).exists()

    @pytest.mark.parametrize("bad_name", ["../../outside", "..", "."])
    @pytest.mark.parametrize("entry_point_type", ["console_scripts", "gui_scripts"])
    def test_wheel_install_rejects_entry_point_path_traversal(
        self, data: TestData, tmpdir: Path, bad_name: str, entry_point_type: str
    ) -> None:
        """An entry point name with separators or ``..`` must not install a
        script outside the scripts directory.
        """
        self.prep(data, tmpdir)
        wheel_path = make_wheel(
            "simple",
            "0.1.0",
            entry_points={entry_point_type: [f"{bad_name} = simple:main"]},
        ).save_to_dir(tmpdir)
        with pytest.raises(InstallationError) as e:
            wheel.install_wheel(
                "simple",
                str(wheel_path),
                scheme=self.scheme,
                req_description="simple",
            )

        assert "outside the scripts directory" in str(e.value)
        # Nothing was written outside the install destination.
        assert not os.path.exists(os.path.join(str(tmpdir), "outside"))


class TestMessageAboutScriptsNotOnPATH:
    tilde_warning_msg = (
        "NOTE: The current PATH contains path(s) starting with `~`, "
        "which may not be expanded by all applications."
    )

    def _template(self, paths: list[str], scripts: list[str]) -> str | None:
        with patch.dict("os.environ", {"PATH": os.pathsep.join(paths)}):
            return wheel.message_about_scripts_not_on_PATH(scripts)

    def test_no_script(self) -> None:
        retval = self._template(paths=["/a/b", "/c/d/bin"], scripts=[])
        assert retval is None

    def test_single_script__single_dir_not_on_PATH(self) -> None:
        retval = self._template(paths=["/a/b", "/c/d/bin"], scripts=["/c/d/foo"])
        assert retval is not None
        assert "--no-warn-script-location" in retval
        assert f"foo is installed in '{Path('/c/d').resolve()}'" in retval
        assert self.tilde_warning_msg not in retval

    def test_two_script__single_dir_not_on_PATH(self) -> None:
        retval = self._template(
            paths=["/a/b", "/c/d/bin"], scripts=["/c/d/foo", "/c/d/baz"]
        )
        assert retval is not None
        assert "--no-warn-script-location" in retval
        assert f"baz and foo are installed in '{Path('/c/d').resolve()}'" in retval
        assert self.tilde_warning_msg not in retval

    def test_multi_script__multi_dir_not_on_PATH(self) -> None:
        retval = self._template(
            paths=["/a/b", "/c/d/bin"],
            scripts=["/c/d/foo", "/c/d/bar", "/c/d/baz", "/a/b/c/spam"],
        )
        assert retval is not None
        assert "--no-warn-script-location" in retval
        assert f"bar, baz and foo are installed in '{Path('/c/d').resolve()}'" in retval
        assert f"spam is installed in '{Path('/a/b/c').resolve()}'" in retval
        assert self.tilde_warning_msg not in retval

    def test_multi_script_all__multi_dir_not_on_PATH(self) -> None:
        retval = self._template(
            paths=["/a/b", "/c/d/bin"],
            scripts=["/c/d/foo", "/c/d/bar", "/c/d/baz", "/a/b/c/spam", "/a/b/c/eggs"],
        )
        assert retval is not None
        assert "--no-warn-script-location" in retval
        assert f"bar, baz and foo are installed in '{Path('/c/d').resolve()}'" in retval
        assert f"eggs and spam are installed in '{Path('/a/b/c').resolve()}'" in retval
        assert self.tilde_warning_msg not in retval

    def test_two_script__single_dir_on_PATH(self) -> None:
        retval = self._template(
            paths=["/a/b", "/c/d/bin"], scripts=["/a/b/foo", "/a/b/baz"]
        )
        assert retval is None

    def test_multi_script__multi_dir_on_PATH(self) -> None:
        retval = self._template(
            paths=["/a/b", "/c/d/bin"],
            scripts=["/a/b/foo", "/a/b/bar", "/a/b/baz", "/c/d/bin/spam"],
        )
        assert retval is None

    def test_multi_script__single_dir_on_PATH(self) -> None:
        retval = self._template(
            paths=["/a/b", "/c/d/bin"], scripts=["/a/b/foo", "/a/b/bar", "/a/b/baz"]
        )
        assert retval is None

    def test_PATH_check_path_normalization(self) -> None:
        retval = self._template(
            paths=["/a/./b/../b//c/", "/d/e/bin"], scripts=["/a/b/c/foo"]
        )
        assert retval is None

    def test_single_script__single_dir_on_PATH(self) -> None:
        retval = self._template(paths=["/a/b", "/c/d/bin"], scripts=["/a/b/foo"])
        assert retval is None

    def test_PATH_check_case_insensitive_on_windows(self) -> None:
        retval = self._template(paths=["C:\\A\\b"], scripts=["c:\\a\\b\\c", "C:/A/b/d"])
        if WINDOWS:
            assert retval is None
        else:
            assert retval is not None
            assert self.tilde_warning_msg not in retval

    def test_trailing_ossep_removal(self) -> None:
        retval = self._template(
            paths=[os.path.join("a", "b", "")], scripts=[os.path.join("a", "b", "c")]
        )
        assert retval is None

    def test_PATH_entries_are_not_resolved_when_a_string_match_settles_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        tmp_path = tmp_path.resolve()
        scripts_dir = tmp_path / "bin"
        unrelated_entry = tmp_path / "elsewhere"

        resolved: list[str] = []
        unpatched_resolve = Path.resolve

        def recording_resolve(self: Path, strict: bool = False) -> Path:
            resolved.append(str(self))
            return unpatched_resolve(self, strict)

        monkeypatch.setattr(Path, "resolve", recording_resolve)
        retval = self._template(
            paths=[str(scripts_dir), str(unrelated_entry)],
            scripts=[str(scripts_dir / "foo")],
        )

        assert retval is None
        assert str(unrelated_entry) not in resolved

    def test_missing_PATH_env_treated_as_empty_PATH_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scripts = ["a/b/foo"]

        monkeypatch.delenv("PATH")
        retval_missing = wheel.message_about_scripts_not_on_PATH(scripts)

        monkeypatch.setenv("PATH", "")
        retval_empty = wheel.message_about_scripts_not_on_PATH(scripts)

        assert retval_missing == retval_empty

    def test_no_script_tilde_in_path(self) -> None:
        retval = self._template(paths=["/a/b", "/c/d/bin", "~/e", "/f/g~g"], scripts=[])
        assert retval is None

    def test_multi_script_all_tilde__multi_dir_not_on_PATH(self) -> None:
        retval = self._template(
            paths=["/a/b", "/c/d/bin", "~e/f"],
            scripts=[
                "/c/d/foo",
                "/c/d/bar",
                "/c/d/baz",
                "/a/b/c/spam",
                "/a/b/c/eggs",
                "/e/f/tilde",
            ],
        )
        assert retval is not None
        assert "--no-warn-script-location" in retval
        assert f"bar, baz and foo are installed in '{Path('/c/d').resolve()}'" in retval
        assert f"eggs and spam are installed in '{Path('/a/b/c').resolve()}'" in retval
        assert f"tilde is installed in '{Path('/e/f').resolve()}'" in retval
        assert self.tilde_warning_msg in retval

    def test_multi_script_all_tilde_not_at_start__multi_dir_not_on_PATH(self) -> None:
        retval = self._template(
            paths=["/e/f~f", "/c/d/bin"],
            scripts=[
                "/c/d/foo",
                "/c/d/bar",
                "/c/d/baz",
                "/e/f~f/c/spam",
                "/e/f~f/c/eggs",
            ],
        )
        assert retval is not None
        assert "--no-warn-script-location" in retval
        assert f"bar, baz and foo are installed in '{Path('/c/d').resolve()}'" in retval
        assert (
            f"eggs and spam are installed in '{Path('/e/f~f/c').resolve()}'" in retval
        )
        assert self.tilde_warning_msg not in retval


class TestWheelHashCalculators:
    def prep(self, tmpdir: Path) -> None:
        self.test_file = tmpdir.joinpath("hash.file")
        # Want this big enough to trigger the internal read loops.
        self.test_file_len = 2 * 1024 * 1024
        with open(str(self.test_file), "w") as fp:
            fp.truncate(self.test_file_len)
        self.test_file_hash = (
            "5647f05ec18958947d32874eeb788fa396a05d0bab7c1b71f112ceb7e9b31eee"
        )
        self.test_file_hash_encoded = (
            "sha256=VkfwXsGJWJR9ModO63iPo5agXQurfBtx8RLOt-mzHu4"
        )

    def test_hash_file(self, tmpdir: Path) -> None:
        self.prep(tmpdir)
        h, length = hash_file(os.fspath(self.test_file))
        assert length == self.test_file_len
        assert h.hexdigest() == self.test_file_hash

    def test_record_fields(self, tmpdir: Path) -> None:
        self.prep(tmpdir)
        # Leave a partial final block.
        blocksize = self.test_file_len - 1
        digest, length = hash_file(str(self.test_file), blocksize=blocksize)

        fields = wheel._record_fields(digest.digest(), length)
        assert fields == (self.test_file_hash_encoded, str(self.test_file_len))


def test_get_console_script_specs_replaces_python_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fake Python version.
    monkeypatch.setattr(sys, "version_info", (10, 11))

    entry_points = {
        "pip": "real_pip",
        "pip99": "whatever",
        "pip99.88": "whatever",
        "easy_install": "real_easy_install",
        "easy_install-99.88": "whatever",
        # The following shouldn't be replaced.
        "not_pip_or_easy_install-99": "whatever",
        "not_pip_or_easy_install-99.88": "whatever",
    }
    specs = get_console_script_specs(entry_points)
    assert specs == [
        "pip = real_pip",
        "pip10 = real_pip",
        "pip10.11 = real_pip",
        "easy_install = real_easy_install",
        "easy_install-10.11 = real_easy_install",
        "not_pip_or_easy_install-99 = whatever",
        "not_pip_or_easy_install-99.88 = whatever",
    ]


@pytest.mark.parametrize(
    "name",
    [
        "pip",
        "pip3.13",
        "foo-bar.baz",
        "sub/script",  # in-tree subdirectory
        "a/../b",
        "sub\\script",  # backslash stays in-tree on POSIX and Windows
        " ../../inside",  # distlib keeps a leading space; resolves in-tree
    ],
)
def test_raise_for_invalid_entrypoint_allows_in_tree(name: str) -> None:
    # Names resolving to a path inside the scripts directory are accepted.
    wheel._raise_for_invalid_entrypoint(f"{name} = simple:main", "/srv/env/bin")


@pytest.mark.parametrize(
    "name",
    [
        "../outside",
        "../../outside",
        "a/../../outside",
        "/etc/cron.d/outside",  # absolute path; os.path.join drops the root
        ".",  # resolves to the scripts directory itself
        "..",
    ],
)
def test_raise_for_invalid_entrypoint_rejects_escaping(name: str) -> None:
    with pytest.raises(InstallationError, match="outside the scripts directory"):
        wheel._raise_for_invalid_entrypoint(f"{name} = simple:main", "/srv/env/bin")


def test_raise_for_invalid_entrypoint_allows_root(tmp_path: Path) -> None:
    wheel._raise_for_invalid_entrypoint("pip = simple:main", tmp_path.anchor)
    with pytest.raises(InstallationError, match="outside the scripts directory"):
        wheel._raise_for_invalid_entrypoint(". = simple:main", tmp_path.anchor)


def test_raise_for_invalid_entrypoint_allows_doubled_slash_root() -> None:
    # A scripts directory can have a doubled leading slash.
    wheel._raise_for_invalid_entrypoint("pip = simple:main", "//srv/env/bin")
    with pytest.raises(InstallationError, match="outside the scripts directory"):
        wheel._raise_for_invalid_entrypoint("../outside = simple:main", "//srv/env/bin")


@pytest.mark.skipif(not WINDOWS, reason="drive letters only matter on Windows")
def test_raise_for_invalid_entrypoint_rejects_other_drive() -> None:
    # A name resolving onto a different drive is rejected, and the containment
    # check must not raise on mismatched drives.
    with pytest.raises(InstallationError, match="outside the scripts directory"):
        wheel._raise_for_invalid_entrypoint("D:\\outside = simple:main", "C:\\env\\bin")
