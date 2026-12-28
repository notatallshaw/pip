"""Support for installing and building the "wheel" binary package format."""

from __future__ import annotations

import collections
import compileall
import contextlib
import csv
import hashlib
import io
import logging
import os.path
import re
import sys
import textwrap
import warnings
from base64 import urlsafe_b64encode
from collections.abc import Generator, Sequence
from email.message import Message
from importlib.util import cache_from_source
from itertools import chain, filterfalse, starmap
from pathlib import Path
from typing import IO, Any, BinaryIO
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
    FilesystemWheel,
    get_wheel_distribution,
)
from pip._internal.models.direct_url import DIRECT_URL_METADATA_NAME, DirectUrl
from pip._internal.models.scheme import SCHEME_KEYS, Scheme
from pip._internal.utils.compat import WINDOWS
from pip._internal.utils.filesystem import adjacent_tmp_file, replace
from pip._internal.utils.misc import (
    FILE_CHUNK_SIZE,
    StreamWrapper,
    ensure_dir,
    partition,
)
from pip._internal.utils.unpacking import (
    current_umask,
    is_within_directory,
    set_extracted_file_to_default_mode_plus_executable,
    zip_item_is_executable,
)
from pip._internal.utils.wheel import WHEEL_READ_ERRORS, parse_wheel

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
    if not WINDOWS:
        return os.path.relpath(path, lib_dir)

    # Windows doesn't expand ".." under an extended-length prefix. Keep the
    # native absolute path for files outside the library, such as scripts.
    if path.startswith("\\\\?\\"):
        try:
            return Path(path).relative_to(lib_dir).as_posix()
        except ValueError:
            return path

    # Keep absolute paths across drives or UNC shares.
    with contextlib.suppress(ValueError):
        path = os.path.relpath(path, lib_dir)
    return Path(path).as_posix()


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


def _is_data_scheme_path(member: ZipInfo) -> bool:
    return member.filename.split("/", 1)[0].endswith(".data")


class ZipBackedFile:
    def __init__(
        self,
        member: ZipInfo,
        dest_path: str,
        zip_file: ZipFile,
        *,
        is_script: bool = False,
    ) -> None:
        self.member = member
        self.dest_path = dest_path
        self._zip_file = zip_file
        self.is_script = is_script
        self.written = False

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

    def _open_destination(self) -> BinaryIO:
        try:
            return open(self.dest_path, "xb")
        except FileExistsError:
            # A loaded shared library can still be mapped into this process.
            # Unlink it before writing a replacement to avoid truncating it.
            os.unlink(self.dest_path)
            return open(self.dest_path, "xb")

    def save(self) -> tuple[str, str]:
        """Copy the file and hash the bytes installed, including any new shebang."""
        try:
            source = self._zip_file.open(self.member)
        except RuntimeError as error:
            # zipfile reports encryption and unsupported compression at open.
            raise UnsupportedWheel(
                f"Could not open {self.member.filename!r} in "
                f"{self._zip_file.filename!r}: {error}"
            ) from error

        with source:
            # Read first so an initial read error leaves the destination intact.
            block = self._first_block(source)
            digest = hashlib.sha256()
            size = 0
            with self._open_destination() as dest:
                self.written = True
                while block:
                    size += dest.write(block)
                    digest.update(block)
                    block = source.read(FILE_CHUNK_SIZE)

        if zip_item_is_executable(self.member):
            set_extracted_file_to_default_mode_plus_executable(self.dest_path)

        return _record_fields(digest.digest(), size)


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

    def make(
        self, specification: str, options: dict[str, Any] | None = None
    ) -> list[str]:
        _raise_for_invalid_entrypoint(specification, self.target_dir)
        return super().make(specification, options)


class _WheelInstallRecord:
    """Track the files pip writes for installation, recovery and rollback."""

    def __init__(self, info_dir: str, lib_dir: str) -> None:
        self.info_dir = info_dir
        self.lib_dir = lib_dir
        self.dest_info_dir = os.path.join(lib_dir, info_dir)
        self.record_path = os.path.join(self.dest_info_dir, "RECORD")
        self.file_mode = 0o666 & ~current_umask()

        # A .data file can replace a file from the wheel root. Keep the last write.
        self.files: dict[str, tuple[str, str]] = {}
        self.started = False

    def record_bytes(self, path: str, contents: bytes) -> None:
        self.files[path] = _record_fields(
            hashlib.sha256(contents).digest(), len(contents)
        )

    def write_metadata(self, name: str, contents: bytes) -> None:
        path = os.path.join(self.dest_info_dir, name)
        if not contents and not os.path.lexists(path):
            # A new empty marker is complete as soon as it exists.
            Path(path).touch(exist_ok=False)
        else:
            with _generate_file(path, self.file_mode) as f:
                f.write(contents)

        self.record_bytes(path, contents)

    def write_record(self, *, recovery: bool = False) -> None:
        """Publish one row per destination, leaving partial files unhashed."""
        rows = {
            _fs_to_record_path(path, self.lib_dir): ("", "") if recovery else fields
            for path, fields in self.files.items()
        }
        rows[_fs_to_record_path(self.record_path, self.lib_dir)] = ("", "")

        with _generate_file(self.record_path, self.file_mode) as f:
            stream = io.TextIOWrapper(f, encoding="utf-8", newline="")
            try:
                writer = csv.writer(stream)
                writer.writerows((path, *rows[path]) for path in sorted(rows))
            finally:
                # Flush the CSV and keep the underlying file open for fsync.
                stream.detach()


class _ScriptFileOperator(FileOperator):
    """Record distlib launchers as they are written, without reopening them."""

    def __init__(self, install_record: _WheelInstallRecord) -> None:
        super().__init__()
        self._install_record = install_record

    def write_binary_file(self, path: str, data: bytes) -> None:
        super().write_binary_file(path, data)
        self._install_record.record_bytes(path, data)


@contextlib.contextmanager
def _generate_file(path: str, file_mode: int) -> Generator[BinaryIO, None, None]:
    """Write metadata atomically with the requested permissions."""
    temporary_path = None
    try:
        with adjacent_tmp_file(path) as f:
            temporary_path = f.name
            yield f

        os.chmod(f.name, file_mode)
        replace(f.name, path)
    except BaseException:
        if temporary_path is not None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary_path)
        raise


def _write_recovery_record(wheel_zip: ZipFile, record: _WheelInstallRecord) -> None:
    """Write readable metadata and an uninstall record for files already written."""
    ensure_dir(record.dest_info_dir)
    record.write_metadata("METADATA", wheel_zip.read(f"{record.info_dir}/METADATA"))

    # Uninstall must not infer wrappers that were never generated.
    entry_points = os.path.join(record.dest_info_dir, "entry_points.txt")
    with contextlib.suppress(FileNotFoundError):
        os.unlink(entry_points)
    record.files.pop(entry_points, None)

    record.write_record(recovery=True)


@contextlib.contextmanager
def _record_wheel_installation(
    wheel_zip: ZipFile, name: str, scheme: Scheme, *, rollback_on_error: bool = False
) -> Generator[_WheelInstallRecord, None, None]:
    """Provide the file journal and recover writes interrupted by blocked imports."""
    info_dir, metadata = parse_wheel(wheel_zip, name)
    lib_dir = scheme.purelib if wheel_root_is_purelib(metadata) else scheme.platlib
    record = _WheelInstallRecord(info_dir, lib_dir)

    try:
        yield record
    except BlockedImportError as error:
        # A blocked preparation step must leave an existing install alone.
        if not record.started:
            raise

        if rollback_on_error:
            # Remove replacement files before the previous installation is restored.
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

        try:
            _write_recovery_record(wheel_zip, record)
        except (OSError, BlockedImportError) as recovery_error:
            raise BlockedImportError(
                f"Could not write recovery metadata for {name!r} at "
                f"{record.dest_info_dir!r}: {recovery_error}\n{error}"
            ) from recovery_error

        raise BlockedImportError(
            f"Installation of {name!r} was interrupted and the package may be "
            f"corrupt. Run 'pip uninstall {name}' to remove it. {error}"
        ) from error


def _compile_wheel_file(path: str) -> bool:
    """Skip optional compilation when it requires a blocked or unavailable import."""
    try:
        return compileall.compile_file(path, force=True, quiet=True)
    except (BlockedImportError, ImportError) as error:
        logger.debug("Skipping bytecode compilation for %s: %s", path, error)
        return False


def _install_wheel(
    name: str,
    wheel_zip: ZipFile,
    wheel_path: str,
    scheme: Scheme,
    pycompile: bool = True,
    warn_script_location: bool = True,
    direct_url: DirectUrl | None = None,
    requested: bool = False,
    script_executable: str | None = None,
    *,
    record: _WheelInstallRecord,
) -> None:
    """Install a wheel and record the files written to the target scheme.

    :param name: Name of the project to install
    :param wheel_zip: Open ZIP archive for the wheel
    :param wheel_path: Path to the wheel archive
    :param scheme: Installation directories for the wheel
    :param pycompile: Whether to byte-compile installed Python files
    :param warn_script_location: Whether to check that scripts are installed
        into a directory on PATH
    :param direct_url: Origin to record in direct_url.json, if any
    :param requested: Whether to create the REQUESTED marker
    :param script_executable: Python executable to use for console scripts
    :param record: Files tracked for installation, recovery and rollback
    :raises UnsupportedWheel: If zipfile rejects a wheel member
    """

    def assert_no_path_traversal(dest_dir_path: str, target_path: str) -> None:
        if not is_within_directory(dest_dir_path, target_path):
            message = (
                "The wheel {!r} has a file {!r} trying to install"
                " outside the target directory {!r}"
            )
            raise InstallationError(
                message.format(wheel_path, target_path, dest_dir_path)
            )

    def make_root_scheme_file(member: ZipInfo) -> ZipBackedFile:
        dest_path = os.path.join(record.lib_dir, os.path.normpath(member.filename))
        assert_no_path_traversal(record.lib_dir, dest_path)
        return ZipBackedFile(member, dest_path, wheel_zip)

    scheme_paths = {key: getattr(scheme, key) for key in SCHEME_KEYS}

    def make_data_scheme_file(member: ZipInfo) -> ZipBackedFile:
        path = member.filename
        normed_path = os.path.normpath(path)
        try:
            _, scheme_key, dest_subpath = normed_path.split(os.path.sep, 2)
        except ValueError:
            message = (
                f"Unexpected file in {wheel_path}: {path!r}. .data directory"
                " contents should be named like: '<scheme key>/<path>'."
            )
            raise InstallationError(message)

        try:
            scheme_path = scheme_paths[scheme_key]
        except KeyError:
            valid_scheme_keys = ", ".join(sorted(scheme_paths))
            message = (
                f"Unknown scheme key used in {wheel_path}: {scheme_key} "
                f"(for file {path!r}). .data directory contents "
                f"should be in subdirectories named with a valid scheme "
                f"key ({valid_scheme_keys})"
            )
            raise InstallationError(message)

        dest_path = os.path.join(scheme_path, dest_subpath)
        assert_no_path_traversal(scheme_path, dest_path)
        return ZipBackedFile(
            member, dest_path, wheel_zip, is_script=scheme_key == "scripts"
        )

    # Keep each ZipInfo because a name lookup selects only the last duplicate.
    members = (member for member in wheel_zip.infolist() if not member.is_dir())
    root_members, data_members = partition(_is_data_scheme_path, members)
    other_files, script_files = partition(
        lambda file: file.is_script, map(make_data_scheme_file, data_members)
    )

    distribution = get_wheel_distribution(
        FilesystemWheel(wheel_path),
        canonicalize_name(name),
    )
    console, gui = get_entrypoints(distribution)

    def is_entrypoint_wrapper(file: ZipBackedFile) -> bool:
        # EP, EP.exe and EP-script.py are scripts generated for
        # entry point EP by setuptools
        path = file.dest_path
        name = os.path.basename(path)
        if name.lower().endswith(".exe"):
            matchname = name[:-4]
        elif name.lower().endswith("-script.py"):
            matchname = name[:-10]
        elif name.lower().endswith(".pya"):
            matchname = name[:-4]
        else:
            matchname = name
        # Ignore setuptools-generated scripts
        return matchname in console or matchname in gui

    files = chain(
        map(make_root_scheme_file, root_members),
        other_files,
        filterfalse(is_entrypoint_wrapper, script_files),
    )

    # File saves may unlink old files before creating replacements.
    record.started = True
    existing_parents = set()
    record_path = os.path.normcase(record.record_path)
    for file in files:
        # Only publish pip's RECORD, even if a .data file maps to the same path.
        if os.path.normcase(file.dest_path) == record_path:
            continue

        # Create directories only for files we install. Empty directories
        # have no RECORD entry to remove on uninstall.
        parent_dir = os.path.dirname(file.dest_path)
        if parent_dir not in existing_parents:
            ensure_dir(parent_dir)
            existing_parents.add(parent_dir)

        try:
            record.files[file.dest_path] = file.save()
        except WHEEL_READ_ERRORS as error:
            if file.written:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(file.dest_path)

            raise UnsupportedWheel(
                f"Could not read {file.member.filename!r} from {wheel_path!r}: {error}"
            ) from error
        except BlockedImportError:
            if file.written:
                record.files[file.dest_path] = ("", "")
            raise

    if pycompile:
        with contextlib.redirect_stdout(
            StreamWrapper.from_stream(sys.stdout)
        ) as stdout:
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore")
                # Compile each destination once, after any .data replacements.
                for path in sorted(record.files):
                    if not path.endswith(".py") or not os.path.isfile(path):
                        continue

                    if _compile_wheel_file(path):
                        pyc_path = cache_from_source(path)
                        assert os.path.exists(pyc_path)
                        record.files[pyc_path] = ("", "")
        logger.debug(stdout.getvalue())

    # Track scripts even if generation fails before returning their paths.
    maker = PipScriptMaker(None, scheme.scripts, fileop=_ScriptFileOperator(record))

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

    # Generate the console and GUI entry points specified in the wheel
    scripts_to_generate = get_console_script_specs(console)

    gui_scripts_to_generate = list(starmap("{} = {}".format, gui.items()))

    generated_console_scripts = maker.make_multiple(scripts_to_generate)
    maker.make_multiple(gui_scripts_to_generate, {"gui": True})

    if warn_script_location:
        msg = message_about_scripts_not_on_PATH(generated_console_scripts)
        if msg is not None:
            logger.warning(msg)

    record.write_metadata("INSTALLER", b"pip\n")
    if direct_url is not None:
        record.write_metadata(
            DIRECT_URL_METADATA_NAME, direct_url.to_json().encode("utf-8")
        )
    if requested:
        record.write_metadata("REQUESTED", b"")

    record.write_record()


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
    with ZipFile(wheel_path, allowZip64=True) as z:
        with (
            req_error_context(req_description),
            _record_wheel_installation(
                z, name, scheme, rollback_on_error=rollback_on_error
            ) as record,
        ):
            _install_wheel(
                name=name,
                wheel_zip=z,
                wheel_path=wheel_path,
                scheme=scheme,
                pycompile=pycompile,
                warn_script_location=warn_script_location,
                direct_url=direct_url,
                requested=requested,
                script_executable=script_executable,
                record=record,
            )
