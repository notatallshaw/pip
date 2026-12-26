"""Exercise the opt-in resolver through pip's command line."""

import pytest

from tests.lib import (
    PipTestEnvironment,
    TestData,
    create_basic_sdist_for_package,
    create_basic_wheel_for_package,
)
from tests.lib.resolver import preparation_count, tracked_install, yanked_listing


@pytest.mark.parametrize("roots", [("dep>=2", "bridge"), ("bridge", "dep>=2")])
def test_dependency_pin_allows_yanked_release(
    script: PipTestEnvironment, roots: tuple[str, str]
) -> None:
    listing = yanked_listing(script, [("dep", "2.0", []), ("bridge", "1", ["dep==2"])])

    result = script.pip_install_local(
        "--use-feature=nab", *roots, find_links=listing, allow_stderr_warning=True
    )

    script.assert_installed(dep="2.0", bridge="1")
    assert "Reason for being yanked: yanked" in result.stderr


def test_rejected_parent_cannot_authorize_yanked_release(
    script: PipTestEnvironment,
) -> None:
    listing = yanked_listing(
        script,
        [
            ("dep", "2.0", []),
            ("app", "2", ["dep==2", "missing"]),
            ("app", "1", ["dep>=2"]),
        ],
    )

    script.pip_install_local(
        "--use-feature=nab", "app", find_links=listing, expect_error=True
    )

    script.assert_not_installed("app", "dep")


@pytest.mark.parametrize("in_process", [False, True])
def test_build_dependencies_use_the_selected_resolver(
    script: PipTestEnvironment, data: TestData, in_process: bool
) -> None:
    listing = yanked_listing(script, [("dep", "2.0", []), ("bridge", "1", ["dep==2"])])
    project = script.scratch_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["setuptools", "dep>=2", "bridge"]\n'
        'build-backend = "setuptools.build_meta"\n'
        '[project]\nname = "project"\nversion = "1"\n'
    )
    options = ["--use-feature=inprocess-build-deps"] if in_process else []

    script.pip_install_local(
        "--use-feature=nab",
        *options,
        project,
        find_links=[listing, data.common_wheels],
        build_isolation=True,
        allow_stderr_warning=True,
    )

    script.assert_installed(project="1")
    script.assert_not_installed("bridge", "dep")


def test_new_source_restarts_search_without_preparing_wheels_again(
    script: PipTestEnvironment,
) -> None:
    hidden = script.scratch_path / "hidden"
    hidden.mkdir()
    dep = create_basic_wheel_for_package(script, "dep", "3")
    dep = dep.rename(hidden / dep.name)
    newer = create_basic_wheel_for_package(script, "app", "2", depends=["dep>=2"])
    older = create_basic_wheel_for_package(
        script, "app", "1", depends=[f"dep @ {dep.as_uri()}"]
    )

    result = tracked_install(script, "app", options=("--use-feature=nab",))

    script.assert_installed(app="1", dep="3")
    for wheel in (newer, older, dep):
        assert preparation_count(result.stdout, wheel) == 1


def test_cannot_select_both_nab_and_legacy(script: PipTestEnvironment) -> None:
    result = script.pip_install_local(
        "--use-feature=nab",
        "--use-deprecated=legacy-resolver",
        "simplewheel",
        expect_error=True,
    )

    assert "Cannot use --use-feature=nab" in result.stderr
    script.assert_not_installed("simplewheel")


def test_backtracking_drops_the_pin_from_a_rejected_parent(
    script: PipTestEnvironment,
) -> None:
    create_basic_wheel_for_package(script, "app", "2", depends=["dep==2"])
    create_basic_wheel_for_package(script, "app", "1", depends=["dep==1"])
    create_basic_wheel_for_package(script, "dep", "2", depends=["missing"])
    create_basic_sdist_for_package(script, "dep", "1")

    # The test environment rejects unexpected warnings from sdist preparation.
    script.pip_install_local("--use-feature=nab", "app", find_links=script.scratch_path)

    script.assert_installed(app="1", dep="1")
