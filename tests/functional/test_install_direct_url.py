import json
import shutil
from pathlib import Path

import pytest

from tests.lib import (
    PipTestEnvironment,
    TestData,
    create_basic_wheel_for_package,
    create_test_package,
    create_test_package_with_setup,
)
from tests.lib.resolver import (
    preparation_count,
    source_restart_positions,
    tracked_install,
)
from tests.lib.server import make_mock_server, package_page, server_running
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


def test_dependency_url_reuses_an_explicit_input(script: PipTestEnvironment) -> None:
    dep = create_basic_wheel_for_package(script, "dep", "1")
    create_basic_wheel_for_package(
        script, "app", "1", depends=[f"dep @ {dep.as_uri()}"]
    )

    result = script.pip_install_local("app", dep, find_links=script.scratch_path)

    assert not source_restart_positions(result.stdout)
    script.assert_installed(app="1", dep="1")


@pytest.mark.parametrize("required", [False, True])
def test_rejected_source_constraint_does_not_restart_or_use_the_index(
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

    assert not source_restart_positions(result.stdout)
    script.assert_not_installed("dep")
    if required:
        assert "ResolutionImpossible" in result.stderr
    else:
        script.assert_installed(app="1")


def test_invalid_metadata_in_mandatory_url_closure_errors_without_a_restart(
    script: PipTestEnvironment,
) -> None:
    dep = script.scratch_path / "dep-1-py3-none-any.whl"
    make_wheel(
        name="dep", version="1", metadata_updates={"Requires-Dist": "broken>=?"}
    ).save_to(dep)
    app = script.scratch_path / "app-1-py3-none-any.whl"
    make_wheel(
        name="app",
        version="1",
        metadata_updates={
            "Metadata-Version": "2.2",
            "Requires-Dist": f"dep @ {dep.as_uri()}",
        },
    ).save_to(app)

    result = script.pip("install", "--no-index", app, expect_error=True)

    assert not source_restart_positions(result.stdout)
    assert "has invalid metadata" in result.stderr
    assert result.stdout.replace("\\", "/").count(f"Processing ./{dep.name}") == 1
    script.assert_not_installed("app", "dep")


def test_explicit_root_supplies_transitive_extras(script: PipTestEnvironment) -> None:
    wheel = create_basic_wheel_for_package(
        script, "app", "1", extras={"feature": ["child==1"]}
    )
    sources = script.scratch_path / "sources"
    sources.mkdir()
    wheel = wheel.rename(sources / wheel.name)
    create_basic_wheel_for_package(script, "app", "2", depends=["missing==1"])
    create_basic_wheel_for_package(script, "bridge", "1", depends=["app[feature]"])
    create_basic_wheel_for_package(script, "child", "1")

    script.pip_install_local(
        wheel, "bridge", find_links=script.scratch_path, build_isolation=True
    )

    script.assert_installed(app="1", bridge="1", child="1")


def test_explicit_root_takes_precedence_over_installed_metadata(
    script: PipTestEnvironment,
) -> None:
    initial = create_basic_wheel_for_package(script, "app", "1", depends=["missing==1"])
    script.pip("install", "--no-index", "--no-deps", initial)
    wheel = create_basic_wheel_for_package(script, "app", "1", depends=["child==1"])
    create_basic_wheel_for_package(script, "child", "1")

    script.pip_install_local(
        "--force-reinstall", wheel, find_links=script.scratch_path, build_isolation=True
    )

    script.assert_installed(app="1", child="1")
    script.assert_not_installed("missing")


@pytest.mark.parametrize(
    "direct_first, specifier",
    [(False, ">=1"), (True, ">=2"), (False, ">=2")],
)
def test_explicit_root_obeys_named_requirement(
    script: PipTestEnvironment, direct_first: bool, specifier: str
) -> None:
    wheel = create_basic_wheel_for_package(
        script, "app", "1", extras={"feature": ["child==1"]}
    )
    create_basic_wheel_for_package(script, "app", "2")
    create_basic_wheel_for_package(script, "child", "1")
    requirements = [f"app[feature] @ {wheel.as_uri()}", f"app{specifier}"]
    if not direct_first:
        requirements.reverse()

    result = script.pip_install_local(
        *requirements,
        find_links=script.scratch_path,
        build_isolation=True,
        expect_error=specifier == ">=2",
    )

    if specifier == ">=2":
        assert "ResolutionImpossible" in result.stderr
        script.assert_not_installed("app", "child")
    else:
        script.assert_installed(app="1", child="1")


def test_later_url_can_supply_a_version_absent_from_the_index(
    script: PipTestEnvironment,
) -> None:
    create_basic_wheel_for_package(script, "dep", "1.0")
    source = script.scratch_path / "direct"
    source.mkdir()
    direct = create_basic_wheel_for_package(script, "dep", "3.0")
    direct = direct.rename(source / direct.name)
    create_basic_wheel_for_package(script, "app", "2.0", depends=["dep>=2"])
    older_app = make_wheel(
        name="app",
        version="1.0",
        metadata_updates={"Requires-Dist": f"dep @ {direct.as_uri()}"},
    )
    older_app.save_to(script.scratch_path / "app-1.0-py2.py3-none-any.whl")

    script.pip_install_local("app", find_links=script.scratch_path)

    script.assert_installed(app="1.0", dep="3.0")


def test_late_source_retry_preserves_satisfied_installed_dependencies(
    script: PipTestEnvironment,
) -> None:
    installed = create_basic_wheel_for_package(script, "leaf", "1.0")
    script.pip("install", "--no-index", installed)
    create_basic_wheel_for_package(script, "leaf", "2.0")

    create_basic_wheel_for_package(script, "dep", "1.0")
    source = script.scratch_path / "direct"
    source.mkdir()
    direct = create_basic_wheel_for_package(script, "dep", "3.0")
    direct = direct.rename(source / direct.name)
    create_basic_wheel_for_package(script, "app", "2.0", depends=["dep>=2", "leaf>=1"])
    make_wheel(
        name="app",
        version="1.0",
        metadata_updates={"Requires-Dist": [f"dep @ {direct.as_uri()}", "leaf>=1"]},
    ).save_to(script.scratch_path / "app-1.0-py2.py3-none-any.whl")

    script.pip_install_local("app", find_links=script.scratch_path)

    script.assert_installed(app="1.0", dep="3.0", leaf="1.0")


def test_constraint_source_can_supply_a_transitive_url_chain(
    script: PipTestEnvironment,
) -> None:
    direct = script.scratch_path / "direct"
    direct.mkdir()
    leaf = Path(make_wheel("leaf", "1").save_to_dir(direct))
    dep = Path(
        make_wheel(
            "dep", "1", metadata_updates={"Requires-Dist": f"leaf @ {leaf.as_uri()}"}
        ).save_to_dir(direct)
    )
    app = Path(
        make_wheel(
            "app",
            "1",
            metadata_updates={
                "Provides-Extra": "feature",
                "Requires-Dist": f'dep @ {dep.as_uri()} ; extra == "feature"',
            },
        ).save_to_dir(direct)
    )
    constraints = script.scratch_path / "constraints.txt"
    constraints.write_text(f"app @ {app.as_uri()}\n")

    result = tracked_install(script, "app[feature]", options=("-c", str(constraints)))

    for archive in (app, dep, leaf):
        assert preparation_count(result.stdout, archive) == 1
    script.assert_installed(app="1", dep="1", leaf="1")


@pytest.mark.parametrize("marker", ['python_version < "2"', 'extra == "feature"'])
def test_inactive_url_dependency_does_not_touch_its_constrained_source(
    script: PipTestEnvironment, marker: str
) -> None:
    missing = script.scratch_path / "absent" / "dep-1-py3-none-any.whl"
    constraints = script.scratch_path / "constraints.txt"
    constraints.write_text(f"dep @ {missing.as_uri()}\n")
    create_basic_wheel_for_package(
        script, "app", "1", depends=[f"dep @ {missing.as_uri()} ; {marker}"]
    )

    script.pip_install_local("-c", constraints, "app", find_links=script.scratch_path)

    script.assert_installed(app="1")
    script.assert_not_installed("dep")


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


@pytest.mark.parametrize("editable", [False, True])
def test_matching_dependency_url_preserves_the_requested_mode(
    script: PipTestEnvironment, editable: bool
) -> None:
    source = create_test_package_with_setup(
        script, name="dep", version="1", py_modules=["dep"]
    )
    module = source / "dep.py"
    module.write_text("VALUE = 1\n")
    create_basic_wheel_for_package(
        script, "app", "1", depends=[f"dep @ {source.as_uri()}"]
    )
    roots = ("-e", source.as_uri(), "app") if editable else (source.as_uri(), "app")

    result = script.pip_install_local(*roots, find_links=script.scratch_path)

    assert not source_restart_positions(result.stdout)
    script.assert_installed(app="1", dep="1")
    module.write_text("VALUE = 2\n")
    cwd = script.scratch_path / "runtime"
    cwd.mkdir()
    imported = script.run("python", "-c", "import dep; print(dep.VALUE)", cwd=cwd)
    assert imported.stdout.strip() == ("2" if editable else "1")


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


@pytest.mark.parametrize("upfront", [False, True], ids=["unread-url", "explicit-url"])
def test_only_known_sources_satisfy_a_root_before_dependencies_are_read(
    script: PipTestEnvironment, upfront: bool
) -> None:
    hidden = script.scratch_path / "hidden"
    hidden.mkdir()
    direct = Path(make_wheel("dep", "3").save_to_dir(hidden))
    create_basic_wheel_for_package(script, "dep", "1")
    bridge = create_basic_wheel_for_package(
        script, "bridge", "1", depends=[f"dep @ {direct.as_uri()}"]
    )
    roots: list[str | Path] = ["dep>=2", "bridge"]
    if upfront:
        roots.append(direct)

    result = tracked_install(script, *roots, expect_error=not upfront)

    if upfront:
        script.assert_installed(dep="3", bridge="1")
    else:
        assert "No matching distribution found for dep>=2" in result.stderr
        assert preparation_count(result.stdout, bridge) == 0
        script.assert_not_installed("dep", "bridge")


@pytest.mark.parametrize(
    "upfront", [False, True], ids=["unrooted-cycle", "explicit-input"]
)
def test_url_cycle_needs_a_source_from_a_selected_parent(
    script: PipTestEnvironment, upfront: bool
) -> None:
    hidden = script.scratch_path / "hidden"
    hidden.mkdir()
    left = hidden / "left-2-py3-none-any.whl"
    right = hidden / "right-2-py3-none-any.whl"
    make_wheel(
        "left", "2", metadata_updates={"Requires-Dist": f"right @ {right.as_uri()}"}
    ).save_to(left)
    make_wheel(
        "right", "2", metadata_updates={"Requires-Dist": f"left @ {left.as_uri()}"}
    ).save_to(right)
    rejected = create_basic_wheel_for_package(
        script, "app", "2", depends=[f"left @ {left.as_uri()}", "missing"]
    )
    create_basic_wheel_for_package(script, "app", "1", depends=["left>=2"])
    roots: list[str | Path] = ["app"]
    if upfront:
        roots.append(left)

    result = tracked_install(script, *roots, expect_error=not upfront)

    assert preparation_count(result.stdout, rejected) == 1
    if upfront:
        script.assert_installed(app="1", left="2", right="2")
        script.pip("check")
    else:
        assert f"left @ {left.as_uri()}" in result.stdout
        script.assert_not_installed("app", "left", "right")


def test_direct_child_can_reopen_a_newer_parent_without_an_index_lookup(
    script: PipTestEnvironment,
) -> None:
    aux = create_basic_wheel_for_package(script, "aux", "2")
    child = create_basic_wheel_for_package(
        script, "child", "1", depends=[f"aux @ {aux.as_uri()}"]
    )
    source = f"child @ {child.as_uri()}"
    latest = create_basic_wheel_for_package(
        script, "parent", "2", depends=["aux>=2", source]
    )
    older = create_basic_wheel_for_package(script, "parent", "1", depends=[source])
    pages = {
        "/simple/parent/": package_page(
            {wheel.name: wheel.as_uri() for wheel in (older, latest)}
        ),
    }
    server = make_mock_server()
    empty_page = package_page({})
    server.mock.side_effect = lambda environ, start_response: pages.get(
        environ["PATH_INFO"], empty_page
    )
    url = f"http://{server.host}:{server.port}/simple/"

    with server_running(server):
        script.pip("install", "--index-url", url, "parent")

    requests = {call.args[0]["PATH_INFO"] for call in server.mock.call_args_list}
    assert "/simple/parent/" in requests
    assert "/simple/child/" not in requests
    script.assert_installed(parent="2", aux="2", child="1")


def test_discarded_parent_does_not_supply_an_unlisted_extra(
    script: PipTestEnvironment,
) -> None:
    direct = script.scratch_path / "direct"
    direct.mkdir()
    source = Path(
        make_wheel(
            "dep", "2", metadata_updates={"Provides-Extra": "feature"}
        ).save_to_dir(direct)
    )
    stale = create_basic_wheel_for_package(
        script, "app", "2", depends=[f"dep @ {source.as_uri()}", "missing"]
    )
    create_basic_wheel_for_package(script, "app", "1", depends=["dep[feature]>=2"])

    result = tracked_install(script, "app", expect_error=True)

    assert preparation_count(result.stdout, stale) == 1
    assert f"dep @ {source.as_uri()}" in result.stdout
    script.assert_not_installed("app", "dep")
