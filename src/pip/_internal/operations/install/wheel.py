"""Support for installing and building the "wheel" binary package format."""

from __future__ import annotations

import collections
import compileall
import contextlib
import csv
import hashlib
import logging
import os.path
import re
import sys
import textwrap
import warnings
from base64 import urlsafe_b64encode
from collections.abc import Collection, Generator, Iterable, Iterator, Sequence
from dataclasses import dataclass
from email.message import Message
from importlib.util import cache_from_source
from itertools import chain, starmap
from pathlib import Path, PurePosixPath
from typing import IO, Any, BinaryIO, cast
from zipfile import ZipFile, ZipInfo

from pip._vendor.distlib.scripts import ScriptMaker
from pip._vendor.distlib.util import FileOperator, get_export_entry
from pip._vendor.packaging.utils import canonicalize_name

from pip._internal.exceptions import (
    BlockedImportError,
    InstallationError,
    UnsupportedWheel,
)
from pip._internal.locations import get_major_minor_version
from pip._internal.metadata import (
    BaseDistribution,
    get_wheel_distribution_from_metadata,
)
from pip._internal.models.direct_url import DIRECT_URL_METADATA_NAME, DirectUrl
from pip._internal.models.scheme import SCHEME_KEYS, Scheme
from pip._internal.utils.compat import WINDOWS
from pip._internal.utils.filesystem import adjacent_tmp_file, replace
from pip._internal.utils.misc import (
    FILE_CHUNK_SIZE,
    StreamWrapper,
    ensure_dir,
)
from pip._internal.utils.unpacking import (
    current_umask,
    is_within_directory,
    set_extracted_file_to_default_mode_plus_executable,
    zip_item_is_executable,
)
from pip._internal.utils.wheel import WHEEL_READ_ERRORS, parse_wheel, wheel_member_parts

logger = logging.getLogger(__name__)


def _record_fields(digest: bytes, size: int) -> tuple[str, str]:
    encoded = urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"sha256={encoded}", str(size)


def wheel_root_is_purelib(metadata: Message) -> bool:
    return metadata.get("Root-Is-Purelib", "").lower() == "true"


def get_entrypoints(dist: BaseDistribution) -> tuple[dict[str, str], dict[str, str]]:
    console_scripts = {}
    gui_scripts = {}
    for entry_point in dist.iter_entry_points():
        if entry_point.group == "console_scripts":
            console_scripts[entry_point.name] = entry_point.value
        elif entry_point.group == "gui_scripts":
            gui_scripts[entry_point.name] = entry_point.value
    return console_scripts, gui_scripts


def message_about_scripts_not_on_PATH(scripts: Sequence[str]) -> str | None:
    """Determine if any scripts are not on PATH and format a warning.
    Returns a warning message if one or more scripts are not on PATH,
    otherwise None.
    """
    if not scripts:
        return None

    # Group scripts by the path they were installed in
    grouped_by_dir: dict[Path, set[str]] = collections.defaultdict(set)
    for destfile in scripts:
        dest_path = Path(destfile)
        parent_dir = dest_path.parent.resolve()
        script_name = dest_path.name
        grouped_by_dir[parent_dir].add(script_name)

    # If an executable sits with sys.executable, we don't warn for it.
    #     This covers the case of venv invocations without activating the venv.
    executable_dir = Path(sys.executable).parent.resolve()
    path_entries = os.environ.get("PATH", "").split(os.pathsep)

    # We don't want to warn for directories that are on PATH.
    warn_for: dict[Path, set[str]] = {
        parent_dir: scripts
        for parent_dir, scripts in grouped_by_dir.items()
        if parent_dir != executable_dir and str(parent_dir) not in path_entries
    }

    # Resolving PATH entries can be slow, so only do it for what's left.
    if warn_for:
        not_warn_dirs = {Path(i).resolve() for i in path_entries}
        warn_for = {
            parent_dir: scripts
            for parent_dir, scripts in warn_for.items()
            if parent_dir not in not_warn_dirs
        }
    if not warn_for:
        return None

    # Format a message
    msg_lines = []
    for parent_dir, dir_scripts in warn_for.items():
        sorted_scripts: list[str] = sorted(dir_scripts)
        if len(sorted_scripts) == 1:
            start_text = f"script {sorted_scripts[0]} is"
        else:
            start_text = "scripts {} are".format(
                ", ".join(sorted_scripts[:-1]) + " and " + sorted_scripts[-1]
            )

        msg_lines.append(
            f"The {start_text} installed in '{parent_dir}' which is not on PATH."
        )

    last_line_fmt = (
        "Consider adding {} to PATH or, if you prefer "
        "to suppress this warning, use --no-warn-script-location."
    )
    if len(msg_lines) == 1:
        msg_lines.append(last_line_fmt.format("this directory"))
    else:
        msg_lines.append(last_line_fmt.format("these directories"))

    # Add a note if any directory starts with ~
    warn_for_tilde = any(i[0] == "~" for i in path_entries if i)
    if warn_for_tilde:
        tilde_warning_msg = (
            "NOTE: The current PATH contains path(s) starting with `~`, "
            "which may not be expanded by all applications."
        )
        msg_lines.append(tilde_warning_msg)

    # Returns the formatted multiline message
    return "\n".join(msg_lines)


def _fs_to_record_path(path: str, lib_dir: str) -> str:
    """Prefer paths relative to the library directory in the installed RECORD."""
    # Windows does not expand ".." or convert "/" in extended-length paths.
    if WINDOWS and path.startswith("\\\\?\\"):
        try:
            return Path(path).relative_to(lib_dir).as_posix()
        except ValueError:
            return path

    try:
        record_path = os.path.relpath(path, lib_dir)
    except ValueError:
        # Paths on different Windows drives or shares must stay absolute.
        record_path = path
    return record_path.replace(os.sep, "/")


def get_console_script_specs(console: dict[str, str]) -> list[str]:
    """
    Given the mapping from entrypoint name to callable, return the relevant
    console script specs.
    """
    # Don't mutate caller's version
    console = console.copy()

    scripts_to_generate = []

    # Special case pip and setuptools to generate versioned wrappers
    #
    # The issue is that some projects (specifically, pip and setuptools) use
    # code in setup.py to create "versioned" entry points - pip2.7 on Python
    # 2.7, pip3.3 on Python 3.3, etc. But these entry points are baked into
    # the wheel metadata at build time, and so if the wheel is installed with
    # a *different* version of Python the entry points will be wrong. The
    # correct fix for this is to enhance the metadata to be able to describe
    # such versioned entry points.
    # Currently, projects using versioned entry points will either have
    # incorrect versioned entry points, or they will not be able to distribute
    # "universal" wheels (i.e., they will need a wheel per Python version).
    #
    # Because setuptools and pip are bundled with _ensurepip and virtualenv,
    # we need to use universal wheels. As a workaround, we
    # override the versioned entry points in the wheel and generate the
    # correct ones.
    #
    # To add the level of hack in this section of code, in order to support
    # ensurepip this code will look for an ``ENSUREPIP_OPTIONS`` environment
    # variable which will control which version scripts get installed.
    #
    # ENSUREPIP_OPTIONS=altinstall
    #   - Only pipX.Y and easy_install-X.Y will be generated and installed
    # ENSUREPIP_OPTIONS=install
    #   - pipX.Y, pipX, easy_install-X.Y will be generated and installed. Note
    #     that this option is technically if ENSUREPIP_OPTIONS is set and is
    #     not altinstall
    # DEFAULT
    #   - The default behavior is to install pip, pipX, pipX.Y, easy_install
    #     and easy_install-X.Y.
    pip_script = console.pop("pip", None)
    if pip_script:
        if "ENSUREPIP_OPTIONS" not in os.environ:
            scripts_to_generate.append("pip = " + pip_script)

        if os.environ.get("ENSUREPIP_OPTIONS", "") != "altinstall":
            scripts_to_generate.append(f"pip{sys.version_info[0]} = {pip_script}")

        scripts_to_generate.append(f"pip{get_major_minor_version()} = {pip_script}")
        # Delete any other versioned pip entry points
        pip_ep = [k for k in console if re.match(r"pip(\d+(\.\d+)?)?$", k)]
        for k in pip_ep:
            del console[k]
    easy_install_script = console.pop("easy_install", None)
    if easy_install_script:
        if "ENSUREPIP_OPTIONS" not in os.environ:
            scripts_to_generate.append("easy_install = " + easy_install_script)

        scripts_to_generate.append(
            f"easy_install-{get_major_minor_version()} = {easy_install_script}"
        )
        # Delete any other versioned easy_install entry points
        easy_install_ep = [
            k for k in console if re.match(r"easy_install(-\d+\.\d+)?$", k)
        ]
        for k in easy_install_ep:
            del console[k]

    # Generate the console entry points specified in the wheel
    scripts_to_generate.extend(starmap("{} = {}".format, console.items()))

    return scripts_to_generate


@dataclass(slots=True)
class ZipBackedFile:
    member: ZipInfo
    dest_path: str
    zip_file: ZipFile
    record: _WheelInstallRecord
    is_script: bool = False

    def _first_block(self, source: IO[bytes]) -> bytes:
        if not self.is_script:
            return source.read(FILE_CHUNK_SIZE)

        line = source.readline(FILE_CHUNK_SIZE)
        if not line.startswith(b"#!python"):
            return line

        # Discard the rest of a long shebang in bounded reads.
        while line and not line.endswith(b"\n"):
            line = source.readline(FILE_CHUNK_SIZE)

        return b"#!" + os.fsencode(sys.executable) + os.linesep.encode("ascii")

    def save(self) -> None:
        """Copy the file and hash the bytes installed, including any new shebang."""
        try:
            source = self.zip_file.open(self.member)
        except RuntimeError as error:
            # zipfile reports encryption and unsupported compression at open.
            raise UnsupportedWheel(
                f"Could not open {self.member.filename!r} in "
                f"{self.zip_file.filename!r}: {error}"
            ) from error

        with source:
            # Read first so an initial read error leaves the destination intact.
            block = self._first_block(source)
            digest = hashlib.sha256()
            size = 0
            with self.record.open_destination(self.dest_path) as dest:
                while block:
                    size += dest.write(block)
                    digest.update(block)
                    block = source.read(FILE_CHUNK_SIZE)

        if zip_item_is_executable(self.member):
            set_extracted_file_to_default_mode_plus_executable(self.dest_path)

        self.record.files[self.dest_path] = _record_fields(digest.digest(), size)


class MissingCallableSuffix(InstallationError):
    def __init__(self, entry_point: str) -> None:
        super().__init__(
            f"Invalid script entry point: {entry_point} - A callable "
            "suffix is required. See https://packaging.python.org/"
            "specifications/entry-points/#use-for-scripts for more "
            "information."
        )


def _raise_for_invalid_entrypoint(specification: str, scripts_dir: str) -> None:
    entry = get_export_entry(specification)
    if entry is None:
        return

    if entry.suffix is None:
        raise MissingCallableSuffix(str(entry))

    # distlib joins the entry point name onto the scripts directory, so a name
    # with path separators or ``..`` components can resolve elsewhere. The script
    # must resolve to a path strictly inside the scripts directory.
    dest = os.path.join(scripts_dir, entry.name)
    resolves_to_scripts_dir = os.path.abspath(dest) == os.path.abspath(scripts_dir)
    if resolves_to_scripts_dir or not is_within_directory(scripts_dir, dest):
        raise InstallationError(
            f"Invalid script entry point name {entry.name!r}: the script "
            f"would be installed outside the scripts directory ({scripts_dir})."
        )


class PipScriptMaker(ScriptMaker):
    # Override distlib's default script template with one that
    # doesn't import `re` module, allowing scripts to load faster.
    script_template = textwrap.dedent("""\
        import sys
        from %(module)s import %(import_name)s
        if __name__ == '__main__':
            sys.argv[0] = sys.argv[0].removesuffix('.exe')
            sys.exit(%(func)s())
""")


def _file_key(path: str) -> tuple[int, int] | str:
    """Keep separate paths when the filesystem cannot supply a file ID."""
    try:
        stat = os.lstat(path)
    except OSError:
        return path
    return (stat.st_dev, stat.st_ino) if stat.st_ino else path


class _WheelInstallRecord:
    """Track the files pip writes for installation, recovery and rollback."""

    def __init__(self, info_dir: str, lib_dir: str) -> None:
        self.info_dir = PurePosixPath(info_dir)
        self.lib_dir = lib_dir
        self.dest_info_dir = os.path.join(lib_dir, info_dir)
        self.record_path = os.path.join(self.dest_info_dir, "RECORD")
        self.file_mode = 0o666 & ~current_umask()

        # Keep paths in order of their last write, including .data replacements.
        self.files: dict[str, tuple[str, str]] = {}
        self._check_aliases = False

    def check_destination(self, path: str) -> bool:
        """Check for an existing file before writing to this destination."""
        # A previous write may have used another name for this file. Avoid
        # looking up file IDs on installations with no such replacements.
        exists = os.path.lexists(path)
        if exists and path not in self.files:
            self._check_aliases = True
        return exists

    def open_destination(self, path: str) -> BinaryIO:
        """Replace the file without truncating a mapped library."""
        # On Windows even exclusive creation can follow a dangling symlink.
        if self.check_destination(path):
            os.unlink(path)
            self.files.pop(path, None)

        # Track partial copies and scripts as soon as the file exists.
        dest = open(path, "xb")
        self.files[path] = ("", "")
        return dest

    def record_bytes(self, path: str, contents: bytes) -> None:
        self.files.pop(path, None)
        self.files[path] = _record_fields(
            hashlib.sha256(contents).digest(), len(contents)
        )

    def write_metadata(self, name: str, contents: bytes) -> None:
        path = os.path.join(self.dest_info_dir, name)
        exists = self.check_destination(path)
        if not contents and not exists:
            # A new empty marker is complete as soon as it exists.
            Path(path).touch(exist_ok=False)
        else:
            with _generate_file(path, self.file_mode) as f:
                f.write(contents)

        self.record_bytes(path, contents)

    def installed_paths(self, *, include_record: bool = False) -> Iterable[str]:
        """Return the last path used for each file on disk."""
        paths: Iterable[str] = self.files
        if include_record:
            self.check_destination(self.record_path)
            paths = chain(paths, (self.record_path,))

        if not self._check_aliases:
            return paths

        # Look up identities after extraction. Replacing a file changes its inode.
        return {_file_key(path): path for path in paths}.values()

    def write_record(self, *, recovery: bool = False) -> None:
        """Publish one row per destination, leaving partial files unhashed."""
        rows = []
        for path in self.installed_paths(include_record=True):
            name = _fs_to_record_path(path, self.lib_dir)
            fields = (
                ("", "") if recovery or path == self.record_path else self.files[path]
            )
            rows.append((name, *fields))
        rows.sort()

        with _generate_file(
            self.record_path, self.file_mode, mode="w", newline="", encoding="utf-8"
        ) as record_file:
            # The CSV options open a text file, but _generate_file is typed as binary.
            writer = csv.writer(cast("IO[str]", record_file))
            writer.writerows(rows)


class _ScriptFileOperator(FileOperator):
    """Record distlib launchers as they are written, without reopening them."""

    def __init__(self, install_record: _WheelInstallRecord) -> None:
        super().__init__()
        self._install_record = install_record

    def write_binary_file(self, path: str, data: bytes) -> None:
        self.ensure_dir(os.path.dirname(path))
        with self._install_record.open_destination(path) as dest:
            dest.write(data)

        self._install_record.record_bytes(path, data)


@contextlib.contextmanager
def _generate_file(
    path: str, file_mode: int, **kwargs: Any
) -> Generator[BinaryIO, None, None]:
    """Write metadata atomically with the requested permissions."""
    temporary_path = None
    try:
        with adjacent_tmp_file(path, **kwargs) as f:
            temporary_path = f.name
            yield f

        os.chmod(f.name, file_mode)
        replace(f.name, path)
    except BaseException:
        if temporary_path is not None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary_path)
        raise


def _write_recovery_record(metadata: bytes, record: _WheelInstallRecord) -> None:
    """Write readable metadata and an uninstall record for files already written."""
    ensure_dir(record.dest_info_dir)
    record.write_metadata("METADATA", metadata)

    # Uninstall must not infer wrappers that were never generated.
    entry_points = os.path.join(record.dest_info_dir, "entry_points.txt")
    if entry_points in record.files:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(entry_points)
        del record.files[entry_points]

    record.write_record(recovery=True)


@contextlib.contextmanager
def _record_wheel_installation(
    metadata: bytes,
    name: str,
    record: _WheelInstallRecord,
    *,
    rollback_on_error: bool,
) -> Generator[None, None, None]:
    """Remove failed writes or make an interrupted installation uninstallable."""
    try:
        yield
    except Exception as error:
        if rollback_on_error:
            # Undo writes before the caller restores any previous installation.
            try:
                for path in record.files:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(path)

                # Empty dist-info directories still look like installed distributions.
                for directory, _, _ in os.walk(record.dest_info_dir, topdown=False):
                    with contextlib.suppress(OSError):
                        os.rmdir(directory)
            except (OSError, BlockedImportError) as cleanup_error:
                raise BlockedImportError(
                    f"Could not remove incomplete installation of {name!r}: "
                    f"{cleanup_error}\n{error}"
                ) from cleanup_error

            raise

        if not record.files and not isinstance(error, BlockedImportError):
            raise

        try:
            _write_recovery_record(metadata, record)
        except (OSError, BlockedImportError) as recovery_error:
            raise InstallationError(
                f"Could not write recovery metadata for {name!r} at "
                f"{record.dest_info_dir!r}: {recovery_error}\n{error}"
            ) from recovery_error

        if isinstance(error, BlockedImportError):
            raise BlockedImportError(
                f"Installation of {name!r} was interrupted and the package may be "
                f"corrupt. Run 'pip uninstall {name}' to remove it. {error}"
            ) from error

        raise


def _compile_wheel_file(path: str) -> bool:
    """Skip optional compilation when it requires a blocked or unavailable import."""
    try:
        return compileall.compile_file(path, force=True, quiet=True)
    except (BlockedImportError, ImportError) as error:
        logger.debug("Skipping bytecode compilation for %s: %s", path, error)
        return False


def _wheel_files(
    wheel_zip: ZipFile, scheme: Scheme, record: _WheelInstallRecord
) -> Iterator[ZipBackedFile]:
    """Yield files in installation order so relocated files replace root files."""
    # The .data directory has the same name as .dist-info except for its suffix.
    # https://packaging.python.org/en/latest/specifications/binary-distribution-format/#the-data-directory
    data_dir = record.info_dir.with_suffix(".data").name
    scheme_paths = {key: getattr(scheme, key) for key in SCHEME_KEYS}
    data_files = []
    scripts = []

    # Looking up a member by name would select the last duplicate.
    for member in wheel_zip.infolist():
        if member.is_dir():
            continue

        parts = wheel_member_parts(wheel_zip, member)
        if parts[0] == data_dir:
            if len(parts) < 3:
                raise InstallationError(
                    f"Unexpected file in {wheel_zip.filename}: {member.filename!r}. "
                    ".data directory contents should be named like: "
                    "'<scheme key>/<path>'."
                )

            scheme_key = parts[1]
            if scheme_key not in scheme_paths:
                valid_scheme_keys = ", ".join(sorted(scheme_paths))
                raise InstallationError(
                    f"Unknown scheme key used in {wheel_zip.filename}: {scheme_key} "
                    f"(for file {member.filename!r}). .data directory contents "
                    f"should be in subdirectories named with a valid scheme "
                    f"key ({valid_scheme_keys})"
                )

            base = scheme_paths[scheme_key]
            parts = parts[2:]
        else:
            base = record.lib_dir
            scheme_key = None

        dest = os.path.join(base, *parts)
        if not is_within_directory(base, dest):
            raise InstallationError(
                f"The wheel {wheel_zip.filename!r} has a file {dest!r} trying to "
                f"install outside the target directory {base!r}"
            )

        file = ZipBackedFile(
            member, dest, wheel_zip, record, is_script=scheme_key == "scripts"
        )
        if file.is_script:
            scripts.append(file)
        elif scheme_key is not None:
            data_files.append(file)
        else:
            yield file

    yield from data_files
    yield from scripts


def _is_entrypoint_wrapper(file: ZipBackedFile, entry_points: Collection[str]) -> bool:
    """Check if pip will generate its own wrapper for this script."""
    name = os.path.basename(file.dest_path)
    lower_name = name.lower()
    for suffix in (".exe", "-script.py", ".pya"):
        if lower_name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name in entry_points


def _install_wheel_files(
    wheel_zip: ZipFile,
    scheme: Scheme,
    record: _WheelInstallRecord,
    entry_points: Collection[str],
) -> None:
    existing_parents = set()
    for file in _wheel_files(wheel_zip, scheme, record):
        if file.is_script and _is_entrypoint_wrapper(file, entry_points):
            continue

        # Skip the wheel's RECORD, including an exact replacement from .data.
        # Other names for this destination are handled when writing RECORD.
        if file.dest_path == record.record_path:
            continue

        # Create directories only for files we install. Empty directories
        # have no RECORD entry to remove on uninstall.
        parent_dir = os.path.dirname(file.dest_path)
        if parent_dir not in existing_parents:
            ensure_dir(parent_dir)
            existing_parents.add(parent_dir)

        try:
            file.save()
        except WHEEL_READ_ERRORS as error:
            raise UnsupportedWheel(
                f"Could not read {file.member.filename!r} from "
                f"{wheel_zip.filename!r}: {error}"
            ) from error


def _compile_wheel_files(record: _WheelInstallRecord) -> None:
    # Compile each destination once, after any .data replacements.
    sources = sorted(path for path in record.installed_paths() if path.endswith(".py"))
    if not sources:
        return

    with (
        contextlib.redirect_stdout(StreamWrapper.from_stream(sys.stdout)) as stdout,
        warnings.catch_warnings(),
    ):
        warnings.filterwarnings("ignore")
        for path in sources:
            if not os.path.isfile(path):
                continue

            pyc_path = cache_from_source(path)
            record.check_destination(pyc_path)
            if _compile_wheel_file(path):
                assert os.path.exists(pyc_path)
                record.files.pop(pyc_path, None)
                record.files[pyc_path] = ("", "")

    logger.debug(stdout.getvalue())


def _generate_scripts(
    console: list[str],
    gui: list[str],
    scripts_dir: str,
    record: _WheelInstallRecord,
    *,
    script_executable: str | None,
    warn_script_location: bool,
) -> None:
    if not console and not gui:
        return

    # Track scripts even if generation fails before returning their paths.
    maker = PipScriptMaker(None, scripts_dir, fileop=_ScriptFileOperator(record))

    # Embed the target environment's interpreter in console-script launchers
    # rather than the one running pip, so an in-process install into another
    # environment (e.g. a venv build environment) produces working launchers.
    if script_executable is not None:
        maker.executable = script_executable  # type: ignore  # it's untyped in distlib

    # Ensure old scripts are overwritten.
    # See https://github.com/pypa/pip/issues/1800
    maker.clobber = True

    # Ensure we don't generate any variants for scripts because this is almost
    # never what somebody wants.
    # See https://bitbucket.org/pypa/distlib/issue/35/
    maker.variants = {""}

    # This is required because otherwise distlib creates scripts that are not
    # executable.
    # See https://bitbucket.org/pypa/distlib/issue/32/
    maker.set_mode = True

    generated_console_scripts = maker.make_multiple(console)
    maker.make_multiple(gui, {"gui": True})

    if warn_script_location:
        msg = message_about_scripts_not_on_PATH(generated_console_scripts)
        if msg is not None:
            logger.warning(msg)


@contextlib.contextmanager
def req_error_context(req_description: str) -> Generator[None, None, None]:
    try:
        yield
    except InstallationError as e:
        message = f"For req: {req_description}. {e.args[0]}"
        raise InstallationError(message) from e


def install_wheel(
    name: str,
    wheel_path: str,
    scheme: Scheme,
    req_description: str,
    pycompile: bool = True,
    warn_script_location: bool = True,
    direct_url: DirectUrl | None = None,
    requested: bool = False,
    script_executable: str | None = None,
    *,
    rollback_on_error: bool = False,
) -> None:
    """Install a wheel and record the files written to the target scheme."""
    with ZipFile(wheel_path) as archive, req_error_context(req_description):
        wheel = parse_wheel(archive, name)
        lib_dir = (
            scheme.purelib if wheel_root_is_purelib(wheel.metadata) else scheme.platlib
        )
        distribution = get_wheel_distribution_from_metadata(
            wheel, canonicalize_name(name), wheel_path
        )
        console, gui = get_entrypoints(distribution)

        # Validate all launchers before writing any files into the environment.
        console_scripts = get_console_script_specs(console)
        gui_scripts = list(starmap("{} = {}".format, gui.items()))
        for spec in chain(console_scripts, gui_scripts):
            _raise_for_invalid_entrypoint(spec, scheme.scripts)

        record = _WheelInstallRecord(wheel.info_dir, lib_dir)
        with _record_wheel_installation(
            wheel.files["METADATA"], name, record, rollback_on_error=rollback_on_error
        ):
            _install_wheel_files(archive, scheme, record, console.keys() | gui.keys())
            if pycompile:
                _compile_wheel_files(record)

            _generate_scripts(
                console_scripts,
                gui_scripts,
                scheme.scripts,
                record,
                script_executable=script_executable,
                warn_script_location=warn_script_location,
            )

            record.write_metadata("INSTALLER", b"pip\n")
            if direct_url is not None:
                record.write_metadata(
                    DIRECT_URL_METADATA_NAME, direct_url.to_json().encode("utf-8")
                )
            if requested:
                record.write_metadata("REQUESTED", b"")

            record.write_record()
