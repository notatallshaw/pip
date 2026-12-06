import itertools
import os
import sys
from pathlib import Path

import pytest

from tests.lib import (
    PipTestEnvironment,
    ResolverVariant,
    TestData,
    assert_all_changes,
    create_basic_wheel_for_package,
    pyversion,  # noqa: F401
)
from tests.lib.local_repos import local_checkout
from tests.lib.resolver import source_restart_positions
from tests.lib.server import (
    file_response,
    make_mock_server,
    package_page,
    server_running,
)
from tests.lib.wheel import make_wheel


def test_no_upgrade_unless_requested(script: PipTestEnvironment) -> None:
    """
    No upgrade if not specifically requested.

    """
    script.pip_install_local("simplewheel==1.0")
    result = script.pip_install_local("simplewheel")
    assert not result.files_created, (
        "pip install INITools upgraded when it should not have"
    )


def test_invalid_upgrade_strategy_causes_error(script: PipTestEnvironment) -> None:
    """
    It errors out when the upgrade-strategy is an invalid/unrecognised one

    """
    result = script.pip_install_local(
        "--upgrade", "--upgrade-strategy=bazinga", "simple", expect_error=True
    )

    assert result.returncode
    assert "invalid choice" in result.stderr


def test_only_if_needed_does_not_upgrade_deps_when_satisfied(
    script: PipTestEnvironment, resolver_variant: ResolverVariant
) -> None:
    """
    It doesn't upgrade a dependency if it already satisfies the requirements.

    """
    script.pip_install_local("simple==2.0")
    result = script.pip_install_local(
        "--upgrade", "--upgrade-strategy=only-if-needed", "require_simple"
    )

    assert (
        script.site_packages / "require_simple-1.0.dist-info"
    ) not in result.files_deleted, "should have installed require_simple==1.0"
    assert (
        script.site_packages / "simple-2.0.dist-info"
    ) not in result.files_deleted, "should not have uninstalled simple==2.0"

    msg = "Requirement already satisfied"
    if resolver_variant == "legacy":
        msg = msg + ", skipping upgrade: simple"
    assert msg in result.stdout, (
        "did not print correct message for not-upgraded requirement"
    )


def test_only_if_needed_does_upgrade_deps_when_no_longer_satisfied(
    script: PipTestEnvironment,
) -> None:
    """
    It does upgrade a dependency if it no longer satisfies the requirements.

    """
    script.pip_install_local("simple==1.0")
    result = script.pip_install_local(
        "--upgrade", "--upgrade-strategy=only-if-needed", "require_simple"
    )

    assert (
        script.site_packages / "require_simple-1.0.dist-info"
    ) not in result.files_deleted, "should have installed require_simple==1.0"
    expected = script.site_packages / "simple-3.0.dist-info"
    result.did_create(expected, message="should have installed simple==3.0")
    expected = script.site_packages / "simple-1.0.dist-info"
    assert expected in result.files_deleted, "should have uninstalled simple==1.0"


def test_eager_does_upgrade_dependencies_when_currently_satisfied(
    script: PipTestEnvironment,
) -> None:
    """
    It does upgrade a dependency even if it already satisfies the requirements.

    """
    script.pip_install_local("simple==2.0")
    result = script.pip_install_local(
        "--upgrade", "--upgrade-strategy=eager", "require_simple"
    )

    assert (
        script.site_packages / "require_simple-1.0.dist-info"
    ) not in result.files_deleted, "should have installed require_simple==1.0"
    assert (script.site_packages / "simple-2.0.dist-info") in result.files_deleted, (
        "should have uninstalled simple==2.0"
    )


def test_eager_does_upgrade_dependencies_when_no_longer_satisfied(
    script: PipTestEnvironment,
) -> None:
    """
    It does upgrade a dependency if it no longer satisfies the requirements.

    """
    script.pip_install_local("simple==1.0")
    result = script.pip_install_local(
        "--upgrade", "--upgrade-strategy=eager", "require_simple"
    )

    assert (
        script.site_packages / "require_simple-1.0.dist-info"
    ) not in result.files_deleted, "should have installed require_simple==1.0"
    result.did_create(
        script.site_packages / "simple-3.0.dist-info",
        message="should have installed simple==3.0",
    )
    assert script.site_packages / "simple-1.0.dist-info" in result.files_deleted, (
        "should have uninstalled simple==1.0"
    )


def test_upgrade_to_specific_version(script: PipTestEnvironment) -> None:
    """
    It does upgrade to specific version requested.

    """
    script.pip_install_local("simplewheel==1.0")
    result = script.pip_install_local("simplewheel==2.0")
    assert result.files_created, "pip install with specific version did not upgrade"
    assert script.site_packages / "simplewheel-1.0.dist-info" in result.files_deleted
    result.did_create(script.site_packages / "simplewheel-2.0.dist-info")


def test_upgrade_if_requested(script: PipTestEnvironment) -> None:
    """
    And it does upgrade if requested.

    """
    script.pip_install_local("simplewheel==1.0")
    result = script.pip_install_local("--upgrade", "simplewheel")
    assert result.files_created, "pip install --upgrade did not upgrade"
    result.did_not_create(script.site_packages / "simplewheel-1.0.dist-info")


def test_upgrade_with_newest_already_installed(
    script: PipTestEnvironment, data: TestData, resolver_variant: ResolverVariant
) -> None:
    """
    If the newest version of a package is already installed, the package should
    not be reinstalled and the user should be informed.
    """
    script.pip(
        "install",
        "--no-build-isolation",
        "-f",
        data.find_links,
        "--no-index",
        "simple",
    )
    result = script.pip(
        "install",
        "--no-build-isolation",
        "--upgrade",
        "-f",
        data.find_links,
        "--no-index",
        "simple",
    )
    assert not result.files_created, "simple upgraded when it should not have"
    if resolver_variant == "nab":
        msg = "Requirement already satisfied"
    else:
        msg = "already up-to-date"
    assert msg in result.stdout, result.stdout


def test_upgrade_force_reinstall_newest(script: PipTestEnvironment) -> None:
    """
    Force reinstallation of a package even if it is already at its newest
    version if --force-reinstall is supplied.
    """
    result = script.pip_install_local("simplewheel")
    result.did_create(script.site_packages / "simplewheel")
    result2 = script.pip_install_local("--upgrade", "--force-reinstall", "simplewheel")
    assert result2.files_updated, "upgrade to simplewheel 2.0 failed"
    result3 = script.pip("uninstall", "simplewheel", "-y")
    assert_all_changes(result, result3, [script.venv / "build", "cache"])


def test_uninstall_before_upgrade(script: PipTestEnvironment) -> None:
    """
    Automatic uninstall-before-upgrade.

    """
    result = script.pip_install_local("simplewheel==1.0")
    result.did_create(script.site_packages / "simplewheel")
    result2 = script.pip_install_local("simplewheel==2.0")
    assert result2.files_created, "upgrade to simplewheel 2.0 failed"
    result3 = script.pip("uninstall", "simplewheel", "-y")
    assert_all_changes(result, result3, [script.venv / "build", "cache"])


@pytest.mark.network
def test_uninstall_before_upgrade_from_url(script: PipTestEnvironment) -> None:
    """
    Automatic uninstall-before-upgrade from URL.

    """
    result = script.pip("install", "INITools==0.2")
    result.did_create(script.site_packages / "initools")
    result2 = script.pip(
        "install",
        "https://files.pythonhosted.org/packages/source/I/INITools/INITools-0.3.tar.gz",
    )
    assert result2.files_created, "upgrade to INITools 0.3 failed"
    result3 = script.pip("uninstall", "initools", "-y")
    assert_all_changes(result, result3, [script.venv / "build", "cache"])


@pytest.mark.network
def test_upgrade_to_same_version_from_url(script: PipTestEnvironment) -> None:
    """
    When installing from a URL the same version that is already installed, no
    need to uninstall and reinstall if --upgrade is not specified.

    """
    result = script.pip("install", "INITools==0.3")
    result.did_create(script.site_packages / "initools")
    result2 = script.pip(
        "install",
        "https://files.pythonhosted.org/packages/source/I/INITools/INITools-0.3.tar.gz",
    )
    assert script.site_packages / "initools" not in result2.files_updated, (
        "INITools 0.3 reinstalled same version"
    )
    result3 = script.pip("uninstall", "initools", "-y")
    assert_all_changes(result, result3, [script.venv / "build", "cache"])


def test_upgrade_from_reqs_file(script: PipTestEnvironment) -> None:
    """
    Upgrade from a requirements file.

    """
    req_file = script.temporary_multiline_file(
        "test-req.txt",
        """\
        simplewheel<2
        # and something else to test out:
        license.dist==0.2
        """,
    )
    install_result = script.pip_install_local("-r", req_file)
    script.temporary_multiline_file(
        "test-req.txt",
        """\
        simplewheel
        # and something else to test out:
        license.dist
        """,
    )
    script.pip_install_local("--upgrade", "-r", req_file)
    uninstall_result = script.pip("uninstall", "-r", req_file, "-y")
    assert_all_changes(
        install_result,
        uninstall_result,
        [script.venv / "build", "cache", script.scratch / "test-req.txt"],
    )


def test_uninstall_rollback(script: PipTestEnvironment, data: TestData) -> None:
    """
    Test uninstall-rollback (using test package with a setup.py
    crafted to fail on install).

    """
    result = script.pip(
        "install",
        "--no-build-isolation",
        "-f",
        data.find_links,
        "--no-index",
        "broken==0.1",
    )
    result.did_create(script.site_packages / "broken.py")
    result2 = script.pip(
        "install",
        "--no-build-isolation",
        "-f",
        data.find_links,
        "--no-index",
        "broken===0.2+broken",
        expect_error=True,
    )
    assert result2.returncode == 1, str(result2)
    assert (
        script.run("python", "-c", "import broken; print(broken.VERSION)").stdout
        == "0.1\n"
    )
    assert_all_changes(
        result.files_after,
        result2,
        [script.venv / "build"],
    )


def test_should_not_install_always_from_cache(
    script: PipTestEnvironment, data: TestData
) -> None:
    """
    If there is an old cached package, pip should download the newer version
    Related to issue #175
    """
    script.pip_install_local("simplewheel==2.0")
    script.pip("uninstall", "-y", "simplewheel")
    result = script.pip_install_local("simplewheel==1.0")
    result.did_not_create(script.site_packages / "simplewheel-2.0.dist-info")
    result.did_create(script.site_packages / "simplewheel-1.0.dist-info")


def test_install_with_ignoreinstalled_requested(script: PipTestEnvironment) -> None:
    """
    Test old conflicting package is completely ignored
    """
    script.pip_install_local("simplewheel==1.0")
    result = script.pip_install_local("-I", "simplewheel==2.0")
    assert result.files_created, "pip install -I did not install"
    # both the old and new metadata should be present.
    assert os.path.exists(script.site_packages_path / "simplewheel-1.0.dist-info")
    assert os.path.exists(script.site_packages_path / "simplewheel-2.0.dist-info")


@pytest.mark.network
def test_upgrade_vcs_req_with_no_dists_found(
    script: PipTestEnvironment, tmpdir: Path
) -> None:
    """It can upgrade a VCS requirement that has no distributions otherwise."""
    req = "{checkout}#egg=pip-test-package".format(
        checkout=local_checkout(
            "git+https://github.com/pypa/pip-test-package.git",
            tmpdir,
        )
    )
    script.pip("install", req)
    result = script.pip("install", "-U", req)
    assert not result.returncode


@pytest.mark.network
def test_upgrade_vcs_req_with_dist_found(script: PipTestEnvironment) -> None:
    """It can upgrade a VCS requirement that has distributions on the index."""
    # TODO(pnasrat) Using local_checkout fails on windows - oddness with the
    # test path urls/git.
    req = "{url}#egg=pretend".format(
        url=(
            "git+https://github.com/alex/pretend@e7f26ad7dbcb4a02a4995aade4"
            "743aad47656b27"
        ),
    )
    script.pip("install", req, expect_stderr=True)
    result = script.pip("install", "-U", req, expect_stderr=True)
    assert "pypi.org" not in result.stdout, result.stdout


@pytest.mark.parametrize(
    "req1, req2",
    list(
        itertools.product(
            ["foo.bar", "foo_bar", "foo-bar"],
            ["foo.bar", "foo_bar", "foo-bar"],
        )
    ),
)
def test_install_find_existing_package_canonicalize(
    script: PipTestEnvironment, req1: str, req2: str
) -> None:
    """Ensure an already-installed dist is found no matter how the dist name
    was normalized on installation. (pypa/pip#8645)
    """
    # Create and install a package that's not available in the later stage.
    req_container = script.scratch_path.joinpath("foo-bar")
    req_container.mkdir()
    req_path = make_wheel("foo_bar", "1.0").save_to_dir(req_container)
    script.pip("install", "--no-index", req_path)

    # Depend on the previously installed, but now unavailable package.
    pkg_container = script.scratch_path.joinpath("pkg")
    pkg_container.mkdir()
    make_wheel(
        "pkg",
        "1.0",
        metadata_updates={"Requires-Dist": req2},
    ).save_to_dir(pkg_container)

    # Ensure the previously installed package can be correctly used to match
    # the dependency.
    result = script.pip(
        "install",
        "--no-index",
        "--find-links",
        pkg_container,
        "pkg",
    )
    satisfied_message = f"Requirement already satisfied: {req2}"
    assert satisfied_message in result.stdout, str(result)


@pytest.mark.network
@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_modifying_pip_presents_error(script: PipTestEnvironment) -> None:
    result = script.pip(
        "install", "pip", "--force-reinstall", use_module=False, expect_error=True
    )

    assert "python.exe" in result.stderr or "python.EXE" in result.stderr, str(result)
    assert " -m " in result.stderr, str(result)


def _installed_metadata_listing(
    script: PipTestEnvironment, *, yanked: bool, reject_all: bool = False
) -> Path:
    """Install app1 and offer index metadata errors in either catalogue mode."""
    installed = create_basic_wheel_for_package(script, "app", "1")
    script.pip("install", "--no-index", installed)

    valid = create_basic_wheel_for_package(script, "app", "2")
    rejected = script.scratch_path / "app-3-py3-none-any.whl"
    make_wheel(
        name="app", version="3", metadata_updates={"Requires-Dist": "broken>=?"}
    ).save_to(rejected)
    if reject_all:
        make_wheel(
            name="app", version="2", metadata_updates={"Requires-Dist": "broken>=?"}
        ).save_to(valid)
    if not yanked:
        return script.scratch_path

    yanked_wheel = create_basic_wheel_for_package(script, "app", "4")
    listing = script.scratch_path / "links.html"
    listing.write_text(
        f'<a href="{valid.name}">{valid.name}</a>\n'
        f'<a href="{rejected.name}">{rejected.name}</a>\n'
        f'<a href="{yanked_wheel.name}" data-yanked="withdrawn">'
        f"{yanked_wheel.name}</a>\n"
    )
    return listing


@pytest.mark.parametrize("route", ["upgrade", "constraint", "dependency", "extra-base"])
def test_invalid_candidate_metadata_allows_a_working_upgrade(
    script: PipTestEnvironment, route: str
) -> None:
    listing = _installed_metadata_listing(script, yanked=route == "constraint")
    args: list[str | Path]
    if route == "constraint":
        constraint = script.scratch_path / "constraints.txt"
        constraint.write_text("app>=2,<4\n")
        args = ["--constraint", constraint, "app"]
    elif route == "dependency":
        create_basic_wheel_for_package(script, "bridge", "1", depends=["app>=2,<4"])
        args = ["app", "bridge"]
    elif route == "extra-base":
        args = ["app[feature]", "app>=2,<4"]
    else:
        args = ["--upgrade", "app"]

    result = script.pip_install_local(
        *args, find_links=listing, allow_stderr_warning=True
    )

    assert (
        result.stderr.count("Ignoring version 3 of app since it has invalid metadata")
        == 1
    )
    script.assert_installed(app="2")


def test_excluded_installation_does_not_repeat_metadata_rejections_on_failure(
    script: PipTestEnvironment,
) -> None:
    listing = _installed_metadata_listing(script, yanked=True, reject_all=True)
    result = script.pip_install_local(
        "app>=2,<4", find_links=listing, build_isolation=True, expect_error=True
    )

    for version in ("2", "3"):
        assert (
            result.stderr.count(
                f"Ignoring version {version} of app since it has invalid metadata"
            )
            == 1
        )
    script.assert_installed(app="1")


def test_contextual_installed_iteration_skips_invalid_index_metadata(
    script: PipTestEnvironment,
) -> None:
    installed = create_basic_wheel_for_package(script, "app", "1", depends=["other==1"])
    script.pip("install", "--no-index", "--no-deps", installed)
    create_basic_wheel_for_package(script, "app", "2")
    make_wheel(
        name="app", version="3", metadata_updates={"Requires-Dist": "broken>=?"}
    ).save_to(script.scratch_path / "app-3-py3-none-any.whl")
    create_basic_wheel_for_package(script, "other", "2")
    direct = script.scratch_path / "direct"
    direct.mkdir()
    supplied = create_basic_wheel_for_package(script, "dep", "1")
    supplied = supplied.rename(direct / supplied.name)
    make_wheel(
        name="bridge",
        version="1",
        metadata_updates={
            "Metadata-Version": "2.2",
            "Requires-Dist": f"dep @ {supplied.as_uri()}",
        },
    ).save_to(script.scratch_path / "bridge-1-py3-none-any.whl")

    result = script.pip_install_local(
        "app",
        "other==2",
        "bridge",
        find_links=script.scratch_path,
        build_isolation=True,
        allow_stderr_warning=True,
    )

    assert source_restart_positions(result.stdout)
    assert "Ignoring version 3 of app since it has invalid metadata" in result.stderr
    script.assert_installed(app="2", other="2", bridge="1", dep="1")


def test_installed_package_needs_a_usable_replacement(
    script: PipTestEnvironment,
) -> None:
    initial = create_basic_wheel_for_package(script, "dep", "1", depends=["missing==1"])
    script.pip("install", "--no-index", "--no-deps", initial)
    create_basic_wheel_for_package(script, "dep", "2", depends=["missing==2"])

    script.pip_install_local("dep", find_links=script.scratch_path, expect_error=True)

    script.assert_installed(dep="1")


def install_initial(
    script: PipTestEnvironment, version: str, dependencies: list[str]
) -> None:
    """Install sample with metadata independent of the later finder listing."""
    wheel = create_basic_wheel_for_package(
        script, "sample", version, depends=dependencies
    )
    initial = script.scratch_path / "initial"
    initial.mkdir()
    wheel = wheel.rename(initial / wheel.name)
    script.pip("install", "--no-index", "--no-deps", wheel)


def test_unrequested_installed_local_version_keeps_its_dependencies(
    script: PipTestEnvironment,
) -> None:
    install_initial(script, "1+local", ["child==1"])
    create_basic_wheel_for_package(script, "sample", "1+local")
    create_basic_wheel_for_package(script, "sample", "3")
    create_basic_wheel_for_package(script, "child", "1")

    script.pip_install_local("sample", find_links=script.scratch_path)

    script.assert_installed(sample="1+local", child="1")


def test_catalogue_can_replace_an_installed_dependency_conflict(
    script: PipTestEnvironment,
) -> None:
    install_initial(script, "1", ["child==9"])
    create_basic_wheel_for_package(script, "sample", "2", depends=["child==1"])
    create_basic_wheel_for_package(script, "child", "1")

    script.pip_install_local("sample", "child==1", find_links=script.scratch_path)

    script.assert_installed(sample="2", child="1")


def test_requested_replacement_reuses_installed_dependencies(
    script: PipTestEnvironment,
) -> None:
    install_initial(script, "1", ["child>=1"])
    bridge = create_basic_wheel_for_package(
        script, "bridge", "1", depends=["sample>=1", "child>=1"]
    )
    child = create_basic_wheel_for_package(script, "child", "1")
    script.pip("install", "--no-index", bridge, child)

    replacement = create_basic_wheel_for_package(
        script, "sample", "2", depends=["child>=1"]
    )
    download = f"/files/{replacement.name}"
    responses = {
        "/simple/sample/": package_page({replacement.name: download}),
        "/simple/bridge/": package_page({}),
        "/simple/child/": package_page({}),
        download: file_response(replacement),
    }
    server = make_mock_server()
    server.mock.side_effect = lambda environ, start_response: responses[
        environ["PATH_INFO"]
    ]
    index = f"http://{server.host}:{server.port}/simple/"

    with server_running(server):
        script.pip("install", "--index-url", index, "bridge", "sample>=2")

    script.assert_installed(sample="2", bridge="1", child="1")
    requested = [call.args[0]["PATH_INFO"] for call in server.mock.call_args_list]
    assert requested == ["/simple/sample/", download]


def test_catalogue_widening_preserves_installed_only_version(
    script: PipTestEnvironment,
) -> None:
    install_initial(script, "2", ["child==1"])
    create_basic_wheel_for_package(script, "sample", "1", depends=["child==9"])
    create_basic_wheel_for_package(script, "sample", "3", depends=["child==9"])
    create_basic_wheel_for_package(script, "child", "1")

    result = script.pip_install_local(
        "--upgrade", "sample", "child==1", find_links=script.scratch_path
    )

    assert not source_restart_positions(result.stdout)
    script.assert_installed(sample="2", child="1")


def test_satisfied_installation_does_not_query_the_index(
    script: PipTestEnvironment,
) -> None:
    install_initial(script, "1", [])
    constraint = script.scratch_path / "constraints.txt"
    constraint.write_text("unused==1\n")

    server = make_mock_server()
    with server_running(server):
        script.pip(
            "install",
            "--index-url",
            f"http://{server.host}:{server.port}/simple/",
            "-c",
            constraint,
            "sample==1",
        )

    assert not server.mock.called
    script.assert_installed(sample="1")


def test_installed_extra_uses_the_same_base_with_a_transitive_request(
    script: PipTestEnvironment,
) -> None:
    installed = create_basic_wheel_for_package(
        script, "sample", "1", extras={"extra": ["child==1"]}
    )
    script.pip("install", "--no-index", installed)
    create_basic_wheel_for_package(
        script, "sample", "2", extras={"extra": ["child==2"]}
    )
    create_basic_wheel_for_package(script, "child", "1")
    create_basic_wheel_for_package(script, "child", "2")
    create_basic_wheel_for_package(script, "bridge", "1", depends=["sample>=1"])

    script.pip_install_local("sample[extra]", "bridge", find_links=script.scratch_path)

    script.assert_installed(sample="1", child="1", bridge="1")


@pytest.mark.parametrize(
    "self_satisfied, transitive", [(False, False), (True, False), (False, True)]
)
def test_installed_self_requirement_uses_only_selected_metadata(
    script: PipTestEnvironment,
    *,
    self_satisfied: bool,
    transitive: bool,
) -> None:
    initial = create_basic_wheel_for_package(
        script,
        "app",
        "1",
        depends=["app>=1" if self_satisfied else "app>=2", "olddep==1"],
    )
    olddep = create_basic_wheel_for_package(script, "olddep", "1")
    script.pip("install", "--no-index", "--no-deps", initial, olddep)
    create_basic_wheel_for_package(script, "app", "2")
    create_basic_wheel_for_package(script, "other", "1")
    create_basic_wheel_for_package(script, "other", "2", depends=["olddep>=2"])
    create_basic_wheel_for_package(script, "olddep", "2")
    if transitive:
        create_basic_wheel_for_package(script, "parent", "1", depends=["app"])

    script.pip_install_local(
        "parent" if transitive else "app", "other", find_links=script.scratch_path
    )

    if self_satisfied:
        script.assert_installed(app="1", other="1", olddep="1")
    else:
        script.assert_installed(app="2", other="2", olddep="2")
        script.pip("check")


def _self_wheel(path: Path, version: str, dependencies: list[str]) -> None:
    """Write a wheel at the path named by its own dependency."""
    path.parent.mkdir(parents=True, exist_ok=True)
    make_wheel(
        "selfpkg", version, metadata_updates={"Requires-Dist": dependencies}
    ).save_to(path)


def test_named_install_of_distribution_requiring_its_own_url(
    script: PipTestEnvironment,
) -> None:
    wheel = script.scratch_path / "selfpkg-1-py3-none-any.whl"
    _self_wheel(wheel, "1", [f"selfpkg @ {wheel.as_uri()}"])
    script.pip("install", "--no-index", wheel)

    result = script.pip("install", "--no-index", "selfpkg")

    assert not result.get_created_direct_url("selfpkg")
    script.assert_installed(selfpkg="1")


@pytest.mark.parametrize("version", ["1", "2"], ids=["same-version", "new-release"])
def test_direct_replacement_uses_its_own_dependencies(
    script: PipTestEnvironment, version: str
) -> None:
    initial = script.scratch_path / "initial" / "selfpkg-1-py3-none-any.whl"
    target = script.scratch_path / "target" / f"selfpkg-{version}-py3-none-any.whl"
    self_reference = f"selfpkg @ {target.as_uri()}"
    old_dependencies = [self_reference]
    if version != "1":
        old_dependencies.append("missing==1")
    _self_wheel(initial, "1", old_dependencies)
    _self_wheel(target, version, [self_reference, "child==1"])
    create_basic_wheel_for_package(script, "child", "1")
    script.pip("install", "--no-index", "--no-deps", initial)

    script.pip_install_local("selfpkg", find_links=script.scratch_path)

    script.assert_installed(selfpkg=version, child="1")
    script.pip("check")


@pytest.mark.parametrize("fallback", [False, True])
def test_required_replacement_dependency_still_rejects_the_source(
    script: PipTestEnvironment, *, fallback: bool
) -> None:
    initial = script.scratch_path / "initial" / "selfpkg-1-py3-none-any.whl"
    target = script.scratch_path / "target" / "selfpkg-2-py3-none-any.whl"
    requirement = f"selfpkg @ {target.as_uri()}"
    _self_wheel(initial, "1", [requirement])
    _self_wheel(target, "2", [requirement, "missing==1"])
    script.pip("install", "--no-index", "--no-deps", initial)
    if fallback:
        create_basic_wheel_for_package(script, "selfpkg", "3")

    script.pip_install_local(
        "selfpkg", find_links=script.scratch_path, expect_error=not fallback
    )

    script.assert_installed(selfpkg="3" if fallback else "1")
    script.assert_not_installed("missing")


def test_impossible_installed_dependencies_do_not_prepare_a_later_url(
    script: PipTestEnvironment,
) -> None:
    initial = script.scratch_path / "initial" / "selfpkg-1-py3-none-any.whl"
    target = script.scratch_path / "target" / "selfpkg-2-py3-none-any.whl"
    missing = script.scratch_path / "missing-1-py3-none-any.whl"
    requirement = f"selfpkg @ {target.as_uri()}"
    dependencies = ["olddep<1", "olddep>=2"]
    dependencies.append(requirement)
    dependencies.append(f"missing @ {missing.as_uri()}")
    _self_wheel(
        initial,
        "1",
        dependencies,
    )
    _self_wheel(target, "2", [requirement])
    create_basic_wheel_for_package(script, "selfpkg", "3")
    script.pip("install", "--no-index", "--no-deps", initial)
    script.pip_install_local("selfpkg", find_links=script.scratch_path)
    script.assert_installed(selfpkg="2")
    script.assert_not_installed("olddep", "missing")
    script.pip("check")


def test_later_roots_use_self_replacement_metadata(script: PipTestEnvironment) -> None:
    initial = script.scratch_path / "initial" / "selfpkg-1-py3-none-any.whl"
    target = script.scratch_path / "target" / "selfpkg-2-py3-none-any.whl"
    requirement = f"selfpkg @ {target.as_uri()}"
    _self_wheel(initial, "1", [requirement, "olddep==1"])
    _self_wheel(target, "2", [requirement])
    create_basic_wheel_for_package(script, "olddep", "1")
    create_basic_wheel_for_package(script, "olddep", "2")
    for version, dependencies in [("2", ["olddep>=2"]), ("1", [])]:
        dependencies.append(requirement)
        create_basic_wheel_for_package(script, "other", version, depends=dependencies)
    script.pip("install", "--no-index", "--no-deps", initial)
    script.pip_install_local("selfpkg", "other", find_links=script.scratch_path)
    script.assert_installed(selfpkg="2", other="2", olddep="2")
    script.pip("check")
