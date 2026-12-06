import pytest

from tests.lib import (
    PipTestEnvironment,
    create_basic_sdist_for_package,
    create_basic_wheel_for_package,
)
from tests.lib.resolver import source_restart_positions
from tests.lib.wheel import make_wheel


def create_unfixed_url_dependency(script: PipTestEnvironment) -> None:
    """Build an index parent that reveals a dependency URL."""
    direct = script.scratch_path / "direct"
    direct.mkdir()
    supplied = create_basic_wheel_for_package(script, "leaf", "1")
    supplied = supplied.rename(direct / supplied.name)
    make_wheel(
        name="bridge",
        version="1",
        metadata_updates={
            "Metadata-Version": "2.2",
            "Requires-Dist": f"leaf @ {supplied.as_uri()}",
        },
    ).save_to_dir(script.scratch_path)


@pytest.mark.parametrize("contextual", [False, True])
@pytest.mark.parametrize("required", [False, True])
def test_late_exact_version_text_uses_the_matching_artifact(
    script: PipTestEnvironment, contextual: bool, required: bool
) -> None:
    first = create_basic_wheel_for_package(script, "dep", "1")
    first.rename(script.scratch_path / "dep-1-2-py3-none-any.whl")
    other = create_basic_wheel_for_package(script, "dep", "1.0")
    other.rename(script.scratch_path / "dep-1.0-1-py3-none-any.whl")
    create_basic_wheel_for_package(script, "app", "1", depends=["dep==1"])
    create_basic_wheel_for_package(script, "other", "2", depends=["dep===1.0"])
    create_basic_wheel_for_package(script, "other", "1")
    roots = ["app", "other==2" if required else "other"]
    if contextual:
        create_unfixed_url_dependency(script)
        roots.append("bridge")

    result = script.pip_install_local(
        "-v", *roots, find_links=script.scratch_path, build_isolation=True
    )

    if contextual:
        assert source_restart_positions(result.stdout)
    script.assert_installed(app="1")
    if required:
        script.assert_installed(other="2", dep="1.0")
    script.pip("check")


def test_invalid_metadata_rejects_equivalent_version_text_in_the_same_group(
    script: PipTestEnvironment,
) -> None:
    create_basic_wheel_for_package(script, "dep", "1")
    rejected = script.scratch_path / "dep-2-2-py3-none-any.whl"
    make_wheel(
        name="dep", version="2", metadata_updates={"Requires-Dist": "broken>=?"}
    ).save_to(rejected)
    alternative = create_basic_wheel_for_package(script, "dep", "2.0")
    alternative.rename(script.scratch_path / "dep-2.0-1-py3-none-any.whl")

    result = script.pip_install_local(
        "-v",
        "dep",
        find_links=script.scratch_path,
        build_isolation=True,
        allow_stderr_warning=True,
    )

    assert "Ignoring version 2 of dep since it has invalid metadata" in result.stderr
    script.assert_installed(dep="1")


@pytest.mark.parametrize("contextual", [False, True])
@pytest.mark.parametrize("source", ["root", "constraint", "dependency", "extra"])
def test_installed_version_text_does_not_satisfy_another_exact_text(
    script: PipTestEnvironment, source: str, contextual: bool
) -> None:
    installed = create_basic_wheel_for_package(script, "dep", "1")
    script.pip("install", "--no-index", installed)
    make_wheel(
        name="dep", version="1.0", metadata_updates={"Provides-Extra": "opt"}
    ).save_to_dir(script.scratch_path)
    roots = ["dep===1.0"]
    if source == "constraint":
        constraint = script.scratch_path / "constraints.txt"
        constraint.write_text("dep===1.0\n")
        roots = ["-c", str(constraint), "dep"]
    elif source == "dependency":
        create_basic_wheel_for_package(script, "app", "2", depends=["dep===1.0"])
        roots = ["app"]
    elif source == "extra":
        roots = ["dep[opt]===1.0"]
    if contextual:
        create_unfixed_url_dependency(script)
        roots.append("bridge")

    result = script.pip_install_local(
        "-v", *roots, find_links=script.scratch_path, build_isolation=True
    )

    if contextual:
        assert source_restart_positions(result.stdout)
    script.assert_installed(dep="1.0")
    script.pip("check")


@pytest.mark.parametrize("allow_prerelease", [False, True])
def test_version_text_aliases_preserve_original_prerelease_admission(
    script: PipTestEnvironment, allow_prerelease: bool
) -> None:
    for version, build in [("1", "2"), ("1.0", "1")]:
        make_wheel(
            name="dep",
            version=version,
            metadata_updates={"Requires-Dist": "broken>=?"},
        ).save_to(script.scratch_path / f"dep-{version}-{build}-py3-none-any.whl")
    create_basic_wheel_for_package(script, "dep", "2rc1")

    script.pip_install_local(
        "-v",
        *(["--pre"] if allow_prerelease else []),
        "dep",
        find_links=script.scratch_path,
        build_isolation=True,
        expect_error=not allow_prerelease,
        allow_stderr_warning=True,
    )

    if allow_prerelease:
        script.assert_installed(dep="2rc1")
    else:
        script.assert_not_installed("dep")


def test_numeric_version_bounds_keep_existing_same_version_wheel_behavior(
    script: PipTestEnvironment,
) -> None:
    installed = create_basic_wheel_for_package(script, "dep", "1")
    script.pip("install", "--no-index", installed)
    alternative = create_basic_wheel_for_package(script, "dep", "1.0")

    script.pip("install", "--no-index", alternative, "dep==1.0")

    script.assert_installed(dep="1")
    script.pip("check")


def test_try_another_file_when_preferred_wheel_has_inconsistent_metadata(
    script: PipTestEnvironment,
) -> None:
    """Try the next file after rejecting inconsistent wheel metadata."""
    create_basic_wheel_for_package(script, "pkg", "1.0")
    preferred = make_wheel(
        name="pkg", version="1.0", metadata_updates={"Version": "9.0"}
    )
    preferred.save_to(script.scratch_path / "pkg-1.0-2-py2.py3-none-any.whl")

    script.pip_install_local("pkg", find_links=script.scratch_path)
    script.assert_installed(pkg="1.0")


def test_conflict_reports_dependencies_of_the_exact_wheel(
    script: PipTestEnvironment,
) -> None:
    create_basic_wheel_for_package(script, "app", "2", depends=["lib==3", "absent"])
    create_basic_wheel_for_package(script, "app", "2.0", depends=["lib==4"])
    create_basic_wheel_for_package(script, "lib", "3")

    result = script.pip(
        "install",
        "--no-index",
        "--find-links",
        script.scratch_path,
        "app",
        "lib==3",
        expect_error=True,
    )

    assert result.returncode == 1
    assert "app 2 depends on absent" in result.stdout
    assert "app 2.0 depends on lib==4" in result.stdout
    assert "app 2 depends on lib==3" not in result.stdout


def test_named_remote_wheel_with_a_different_project_reports_an_installation_error(
    script: PipTestEnvironment,
) -> None:
    result = script.pip(
        "install",
        "--no-index",
        "other @ https://example.invalid/pkg-1-py3-none-any.whl",
        expect_error=True,
    )

    assert result.returncode == 1
    assert "Wheel pkg-1-py3-none-any.whl is for pkg, but other was requested." in (
        result.stderr
    )
    assert "Traceback" not in result.stderr


def test_shared_dependency_conflict_avoids_an_older_source_build(
    script: PipTestEnvironment,
) -> None:
    for version in ("1", "2"):
        create_basic_wheel_for_package(script, "runtime", version)
        create_basic_wheel_for_package(script, "library", version)
    create_basic_wheel_for_package(script, "plugin", "5", depends=["runtime<2"])
    for version in ("4", "3", "2"):
        create_basic_wheel_for_package(
            script, "plugin", version, depends=["library<2", "runtime<2"]
        )
    create_basic_sdist_for_package(script, "plugin", "1", fails_build=True)

    script.pip_install_local(
        "runtime", "library", "plugin", find_links=script.scratch_path
    )

    script.assert_installed(runtime="1", library="2", plugin="5")


@pytest.mark.parametrize("only_final, expected", [(False, "3rc1"), (True, "2")])
def test_direct_file_search_preserves_dependency_prerelease_order(
    script: PipTestEnvironment, only_final: bool, expected: str
) -> None:
    create_basic_wheel_for_package(script, "runtime", "3rc1")
    create_basic_wheel_for_package(script, "runtime", "2")
    create_basic_wheel_for_package(script, "app", "1", depends=["runtime>=2rc1"])
    create_unfixed_url_dependency(script)
    options = ["--only-final", ":all:"] if only_final else []

    result = script.pip_install_local(
        "-v", *options, "app", "bridge", find_links=script.scratch_path
    )

    assert source_restart_positions(result.stdout)
    script.assert_installed(app="1", bridge="1", leaf="1", runtime=expected)
