import json
import shutil

import pytest

from tests.lib import (
    PipTestEnvironment,
    TestData,
    create_basic_wheel_for_package,
    create_test_package,
    create_test_package_with_setup,
)
from tests.lib.server import (
    file_response,
    make_mock_server,
    server_running,
)
from tests.lib.wheel import make_wheel


def test_install_find_links_no_direct_url(script: PipTestEnvironment) -> None:
    result = script.pip_install_local("simple")
    assert not result.get_created_direct_url("simple")


def test_install_vcs_non_editable_direct_url(script: PipTestEnvironment) -> None:
    pkg_path = create_test_package(script.scratch_path, name="testpkg")
    url = pkg_path.as_uri()
    args = ["install", "--no-build-isolation", f"git+{url}#egg=testpkg"]
    result = script.pip(*args)
    direct_url = result.get_created_direct_url("testpkg")
    assert direct_url
    assert direct_url.url == url
    assert direct_url.vcs_info
    assert direct_url.vcs_info.vcs == "git"


def test_install_archive_direct_url(script: PipTestEnvironment, data: TestData) -> None:
    req = "simple @ " + data.packages.joinpath("simple-2.0.tar.gz").as_uri()
    assert req.startswith("simple @ file://")
    result = script.pip("install", "--no-build-isolation", req)
    assert result.get_created_direct_url("simple")


@pytest.mark.network
def test_install_vcs_constraint_direct_url(script: PipTestEnvironment) -> None:
    constraints_file = script.scratch_path / "constraints.txt"
    constraints_file.write_text(
        "git+https://github.com/pypa/pip-test-package"
        "@5547fa909e83df8bd743d3978d6667497983a4b7"
        "#egg=pip-test-package"
    )
    result = script.pip("install", "pip-test-package", "-c", constraints_file)
    assert result.get_created_direct_url("pip_test_package")


def test_install_vcs_constraint_direct_file_url(script: PipTestEnvironment) -> None:
    pkg_path = create_test_package(script.scratch_path, name="testpkg")
    url = pkg_path.as_uri()
    constraints_file = script.scratch_path / "constraints.txt"
    constraints_file.write_text(f"git+{url}#egg=testpkg")
    result = script.pip(
        "install", "--no-build-isolation", "testpkg", "-c", constraints_file
    )
    assert result.get_created_direct_url("testpkg")


@pytest.mark.parametrize("required", [False, True])
def test_rejected_source_constraint_does_not_use_the_index(
    script: PipTestEnvironment, required: bool
) -> None:
    direct = script.scratch_path / "direct"
    direct.mkdir()
    rejected = direct / "dep-1-py3-none-any.whl"
    make_wheel(name="dep", version="1", metadata_updates={"Name": "other"}).save_to(
        rejected
    )
    create_basic_wheel_for_package(script, "dep", "2")
    create_basic_wheel_for_package(script, "app", "2", depends=["dep"])
    create_basic_wheel_for_package(script, "app", "1")
    constraints = script.scratch_path / "constraints.txt"
    constraints.write_text(f"dep @ {rejected.as_uri()}\n")

    result = script.pip_install_local(
        "--constraint",
        constraints,
        "dep" if required else "app",
        find_links=script.scratch_path,
        build_isolation=True,
        expect_error=required,
    )

    script.assert_not_installed("dep")
    if required:
        assert "ResolutionImpossible" in result.stderr
    else:
        script.assert_installed(app="1")


@pytest.mark.parametrize("explicit_app", [True, False], ids=["fixed-root", "backtrack"])
def test_constraint_source_rejects_an_alternate_dependency_url(
    script: PipTestEnvironment, explicit_app: bool
) -> None:
    permitted = create_basic_wheel_for_package(script, "dep", "1")
    alternate = script.scratch_path / "absent" / "dep-1-2-py3-none-any.whl"
    rejected = create_basic_wheel_for_package(
        script, "app", "2", depends=[f"dep[feature] @ {alternate.as_uri()}"]
    )
    create_basic_wheel_for_package(script, "app", "1", depends=["dep>=1"])
    constraints = script.scratch_path / "constraints.txt"
    constraints.write_text(f"dep @ {permitted.as_uri()}\n")

    result = script.pip_install_local(
        "-c",
        constraints,
        rejected if explicit_app else "app",
        find_links=script.scratch_path,
        expect_error=explicit_app,
    )

    assert not any(
        line.startswith("Processing ") and alternate.name in line
        for line in result.stdout.splitlines()
    )
    if explicit_app:
        assert "ResolutionImpossible" in result.stderr
        script.assert_not_installed("app", "dep")
    else:
        script.assert_installed(app="1", dep="1")
        origin = result.get_created_direct_url("dep")
        assert origin is not None
        assert origin.url == permitted.as_uri()


def test_matching_constraint_url_applies_dependency_extras(
    script: PipTestEnvironment,
) -> None:
    supplied = create_basic_wheel_for_package(
        script, "dep", "1", extras={"feature": ["child==1"]}
    )
    create_basic_wheel_for_package(script, "child", "1")
    create_basic_wheel_for_package(
        script, "app", "1", depends=[f"dep[feature] @ {supplied.as_uri()}#egg=dep"]
    )
    constraints = script.scratch_path / "constraints.txt"
    constraints.write_text(f"dep @ {supplied.as_uri()}\n")

    result = script.pip_install_local(
        "-c", constraints, "app", find_links=script.scratch_path
    )

    script.assert_installed(app="1", dep="1", child="1")
    origin = result.get_created_direct_url("dep")
    assert origin is not None
    assert origin.url == supplied.as_uri()


@pytest.mark.parametrize("editable", [False, True])
def test_matching_dependency_url_preserves_the_requested_mode(
    script: PipTestEnvironment, editable: bool
) -> None:
    source = create_test_package_with_setup(script, name="dep", version="1")
    create_basic_wheel_for_package(
        script, "app", "1", depends=[f"dep @ {source.as_uri()}"]
    )
    roots = ("-e", source.as_uri(), "app") if editable else (source.as_uri(), "app")

    result = script.pip_install_local(*roots, find_links=script.scratch_path)

    script.assert_installed(app="1", dep="1")
    origin = result.get_created_direct_url("dep")
    assert origin is not None
    assert origin.is_local_editable() is editable


def test_editable_input_does_not_override_a_different_directory(
    script: PipTestEnvironment,
) -> None:
    source = create_test_package_with_setup(script, name="dep", version="1")
    alternate = script.scratch_path / "other"
    shutil.copytree(source, alternate)
    create_basic_wheel_for_package(
        script, "app", "1", depends=[f"dep @ {alternate.as_uri()}"]
    )

    script.pip_install_local(
        "-e", source.as_uri(), "app", find_links=script.scratch_path, expect_error=True
    )

    script.assert_not_installed("app", "dep")


@pytest.mark.parametrize("explicit", [False, True], ids=["discovered", "supplied"])
def test_same_version_replacement_respects_how_the_source_was_requested(
    script: PipTestEnvironment, explicit: bool
) -> None:
    wheel = create_basic_wheel_for_package(script, "dep", "1.0")
    script.pip("install", "--no-index", wheel)

    source = script.scratch_path / "direct"
    source.mkdir()
    replacement = create_basic_wheel_for_package(
        script, "dep", "1.0", depends=["child==1.0"]
    )
    replacement = replacement.rename(source / replacement.name)
    create_basic_wheel_for_package(script, "child", "1.0")
    create_basic_wheel_for_package(
        script, "app", "1.0", depends=[f"dep @ {replacement.as_uri()}"]
    )

    script.pip_install_local(
        replacement if explicit else "dep", "app", find_links=script.scratch_path
    )

    script.assert_installed(app="1.0", dep="1.0", child="1.0")
    origin = script.site_packages_path / "dep-1.0.dist-info" / "direct_url.json"
    assert json.loads(origin.read_text())["url"] == (
        wheel.as_uri() if explicit else replacement.as_uri()
    )


def test_same_version_dependency_from_a_remote_wheel(
    script: PipTestEnvironment,
) -> None:
    installed = create_basic_wheel_for_package(script, "dep", "1", depends=["missing"])
    script.pip("install", "--no-index", "--no-deps", installed)

    replacement = create_basic_wheel_for_package(script, "dep", "1")
    server = make_mock_server()
    server.mock.return_value = file_response(replacement)
    url = f"http://{server.host}:{server.port}/{replacement.name}"
    app = create_basic_wheel_for_package(script, "app", "1", depends=[f"dep @ {url}"])

    with server_running(server):
        script.pip("install", "--no-index", app)

    origin = script.site_packages_path / "dep-1.dist-info" / "direct_url.json"
    assert json.loads(origin.read_text())["url"] == url
    script.pip("check")
