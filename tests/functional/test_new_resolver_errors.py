import pathlib
import sys
import zipfile

import pytest

from tests.lib import (
    PipTestEnvironment,
    TestData,
    create_basic_sdist_for_package,
    create_basic_wheel_for_package,
    create_test_package_with_setup,
)
from tests.lib.wheel import make_wheel


def test_new_resolver_conflict_requirements_file(
    tmpdir: pathlib.Path, script: PipTestEnvironment
) -> None:
    create_basic_wheel_for_package(script, "base", "1.0")
    create_basic_wheel_for_package(script, "base", "2.0")
    create_basic_wheel_for_package(
        script,
        "pkga",
        "1.0",
        depends=["base==1.0"],
    )
    create_basic_wheel_for_package(
        script,
        "pkgb",
        "1.0",
        depends=["base==2.0"],
    )

    req_file = tmpdir.joinpath("requirements.txt")
    req_file.write_text("pkga\npkgb")

    result = script.pip(
        "install",
        "--no-cache-dir",
        "--no-index",
        "--find-links",
        script.scratch_path,
        "-r",
        req_file,
        expect_error=True,
    )

    message = "package versions have conflicting dependencies"
    assert message in result.stderr, str(result)
    assert "no matching distributions" not in result.stdout.lower()


def test_new_resolver_conflict_constraints_file(
    tmpdir: pathlib.Path, script: PipTestEnvironment
) -> None:
    create_basic_wheel_for_package(script, "pkg", "1.0")

    constraints_file = tmpdir.joinpath("constraints.txt")
    constraints_file.write_text("pkg!=1.0")

    result = script.pip(
        "install",
        "--no-cache-dir",
        "--no-index",
        "--find-links",
        script.scratch_path,
        "-c",
        constraints_file,
        "pkg==1.0",
        expect_error=True,
    )

    assert "ResolutionImpossible" in result.stderr, str(result)

    message = "The user requested (constraint) pkg!=1.0"
    assert message in result.stdout, str(result)


def test_extra_conflict_shows_the_base_constraint(script: PipTestEnvironment) -> None:
    create_basic_wheel_for_package(script, "pkg", "1", extras={"a": [], "b": []})
    constraints = script.scratch_path / "constraints.txt"
    constraints.write_text("pkg>=2")

    result = script.pip_install_local(
        "-c", constraints, "pkg[a,b]", find_links=script.scratch_path, expect_error=True
    )

    assert "The user requested pkg[a,b]" in result.stdout
    assert "The user requested (constraint) pkg>=2" in result.stdout
    hint = "pip found no matching distributions for these projects:\n    pkg\n"
    assert hint in result.stdout


def test_preferred_wheel_reports_the_dependency_conflict(
    script: PipTestEnvironment,
) -> None:
    for version in ("1", "2"):
        create_basic_wheel_for_package(script, "runtime", version)
    for build, dependency in ((1, "runtime==1"), (2, "runtime>=2")):
        make_wheel(
            name="app",
            version="1",
            metadata_updates={"Requires-Dist": [dependency]},
            wheel_metadata_updates={"Tag": ["py3-none-any"]},
        ).save_to(script.scratch_path / f"app-1-{build}-py3-none-any.whl")

    result = script.pip_install_local(
        "--dry-run",
        "app",
        "runtime==1",
        find_links=script.scratch_path,
        expect_error=True,
    )

    assert "ResolutionImpossible" in result.stderr, str(result)
    assert "app 1 depends on runtime>=2" in result.stdout
    assert "The user requested runtime==1" in result.stdout


def test_new_resolver_requires_python_error(script: PipTestEnvironment) -> None:
    compatible_python = f">={sys.version_info.major}.{sys.version_info.minor}"
    incompatible_python = f"<{sys.version_info.major}.{sys.version_info.minor}"

    pkga = create_test_package_with_setup(
        script,
        name="pkga",
        version="1.0",
        python_requires=compatible_python,
    )
    pkgb = create_test_package_with_setup(
        script,
        name="pkgb",
        version="1.0",
        python_requires=incompatible_python,
    )

    # This always fails because pkgb can never be satisfied.
    result = script.pip(
        "install", "--no-build-isolation", "--no-index", pkga, pkgb, expect_error=True
    )

    # The error message should mention the Requires-Python: value causing the
    # conflict, not the compatible one.
    assert incompatible_python in result.stderr, str(result)
    assert compatible_python not in result.stderr, str(result)


def test_new_resolver_checks_requires_python_before_dependencies(
    script: PipTestEnvironment,
) -> None:
    incompatible_python = f"<{sys.version_info.major}.{sys.version_info.minor}"

    pkg_dep = create_basic_wheel_for_package(
        script,
        name="pkg-dep",
        version="1",
    )
    create_basic_wheel_for_package(
        script,
        name="pkg-root",
        version="1",
        # Refer the dependency by URL to prioritise it as much as possible,
        # to test that Requires-Python is *still* inspected first.
        depends=[f"pkg-dep@{pathlib.Path(pkg_dep).as_uri()}"],
        requires_python=incompatible_python,
    )

    result = script.pip(
        "install",
        "--no-cache-dir",
        "--no-index",
        "--find-links",
        script.scratch_path,
        "pkg-root",
        expect_error=True,
    )

    # Resolution should fail because of pkg-root's Requires-Python.
    # This is done before dependencies so pkg-dep should never be pulled.
    assert incompatible_python in result.stderr, str(result)
    # Setuptools produces wheels with normalized names.
    assert "pkg_dep" not in result.stderr, str(result)
    assert "pkg_dep" not in result.stdout, str(result)


def test_new_resolver_no_versions_available_hint(script: PipTestEnvironment) -> None:
    """
    Test hint that no package candidate is available at all,
    when ResolutionImpossible occurs.
    """
    wheel_house = script.scratch_path.joinpath("wheelhouse")
    wheel_house.mkdir()

    incompatible_dep_wheel = make_wheel(
        name="incompatible-dep",
        version="1.0.0",
        wheel_metadata_updates={"Tag": ["py3-none-fakeplat"]},
    )
    incompatible_dep_wheel.save_to(
        wheel_house.joinpath("incompatible_dep-1.0.0-py3-none-fakeplat.whl")
    )

    # Create multiple versions of a package that depend on the incompatible dependency
    requesting_pkg_v1 = make_wheel(
        name="requesting-pkg",
        version="1.0.0",
        metadata_updates={"Requires-Dist": ["incompatible-dep==1.0.0"]},
    )
    requesting_pkg_v1.save_to(
        wheel_house.joinpath("requesting_pkg-1.0.0-py2.py3-none-any.whl")
    )

    requesting_pkg_v2 = make_wheel(
        name="requesting-pkg",
        version="2.0.0",
        metadata_updates={"Requires-Dist": ["incompatible-dep==1.0.0"]},
    )
    requesting_pkg_v2.save_to(
        wheel_house.joinpath("requesting_pkg-2.0.0-py2.py3-none-any.whl")
    )

    # Attempt to install the requesting package
    result = script.pip(
        "install",
        "--no-cache-dir",
        "--no-index",
        "--find-links",
        str(wheel_house),
        "requesting-pkg",
        expect_error=True,
    )

    # Check that ResolutionImpossible error occurred
    assert "ResolutionImpossible" in result.stderr, str(result)

    # Check that the new hint message is present
    assert (
        "pip found no matching distributions for these projects:\n"
        "    incompatible-dep\n\n" in result.stdout
    ), str(result)


def test_conflicting_root_bounds(
    script: PipTestEnvironment,
) -> None:
    result = script.pip("install", "--no-index", "app<1", "app>=2", expect_error=True)

    assert "ResolutionImpossible" in result.stderr
    assert "no matching distributions" not in result.stdout


def test_fixed_url_conflict_reports_both_requirements(
    script: PipTestEnvironment,
) -> None:
    direct = create_basic_wheel_for_package(script, "dep", "1")
    alternate = script.scratch_path / "alternate"
    alternate.mkdir()
    other = alternate / direct.name
    other.write_bytes(direct.read_bytes())
    parent = script.scratch_path / "app-1-py3-none-any.whl"
    make_wheel(
        name="app",
        version="1",
        metadata_updates={
            "Metadata-Version": "2.2",
            "Requires-Dist": f"dep @ {other.as_uri()}",
        },
    ).save_to(parent)

    result = script.pip("install", "--no-index", parent, direct, expect_error=True)

    assert "ResolutionImpossible" in result.stderr
    assert "app 1 depends on dep" in result.stdout
    assert str(direct) in result.stdout
    assert other.as_uri() in result.stdout


@pytest.mark.parametrize(
    "invalid_field,expected", [("Version", "2.0"), ("Requires-Dist", "1.0")]
)
def test_metadata_rejection_scope_preserves_artifact_alternatives(
    script: PipTestEnvironment, invalid_field: str, expected: str
) -> None:
    create_basic_wheel_for_package(script, "pkg", "1.0")
    create_basic_sdist_for_package(script, "pkg", "2.0")
    rejected = script.scratch_path / "pkg-2.0-py2.py3-none-any.whl"
    make_wheel(
        name="pkg",
        version="2.0",
        metadata_updates={
            invalid_field: "9.0" if invalid_field == "Version" else "broken>=?"
        },
    ).save_to(rejected)

    script.pip_install_local(
        "pkg", find_links=script.scratch_path, allow_stderr_warning=True
    )

    script.assert_installed(pkg=expected)


def test_invalid_installed_metadata_stops_resolution(
    script: PipTestEnvironment, data: TestData
) -> None:
    with zipfile.ZipFile(
        data.packages / "require_invalid_version-1.0-py3-none-any.whl"
    ) as wheel:
        wheel.extractall(script.site_packages_path)

    result = script.pip(
        "install", "--no-index", "require-invalid-version", expect_error=True
    )

    assert "invalid-installed-package" in result.stderr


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
