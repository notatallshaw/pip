"""Build local resolver inputs and observe the files pip actually prepares."""

from pathlib import Path

from tests.lib import PipTestEnvironment, TestPipResult, create_basic_wheel_for_package

PREPARATION_RUNNER = Path(__file__).with_name("install_with_preparation_counts.py")


def yanked_listing(
    script: PipTestEnvironment,
    packages: list[tuple[str, str, list[str]]],
    *,
    yanked: set[tuple[str, str]] | None = None,
) -> Path:
    """Build wheels and a local listing with the requested yanked files."""
    if yanked is None:
        yanked = {("dep", "2.0")}
    files = script.scratch_path / "files"
    files.mkdir()
    links = []
    for name, version, dependencies in packages:
        wheel = create_basic_wheel_for_package(
            script, name, version, depends=dependencies
        )
        wheel = wheel.rename(files / wheel.name)
        flag = ' data-yanked="yanked"' if (name, version) in yanked else ""
        links.append(f'<a href="files/{wheel.name}"{flag}>{wheel.name}</a>')
    path = script.scratch_path / "links.html"
    path.write_text("\n".join(links))
    return path


def tracked_install(
    script: PipTestEnvironment,
    *requirements: str | Path,
    options: tuple[str, ...] = (),
    expect_error: bool = False,
) -> TestPipResult:
    """Count how often pip prepares each wheel during an install."""
    return script.run(
        "python",
        str(PREPARATION_RUNNER),
        "install",
        "--ignore-installed",
        "--no-index",
        "--find-links",
        str(script.scratch_path),
        *options,
        *(str(requirement) for requirement in requirements),
        expect_error=expect_error,
        allow_stderr_warning=True if script.pip_expect_warning else None,
    )


def preparation_count(output: str, wheel: Path) -> int:
    """Count calls to the real LinkCandidate preparation method for one wheel."""
    return output.splitlines().count("PREPARE " + wheel.name)
