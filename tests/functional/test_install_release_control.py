"""Tests for --all-releases and --only-final release control flags."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tests.lib import PipTestEnvironment, create_basic_wheel_for_package
from tests.lib.resolver import source_restart_positions, tracked_install, yanked_listing
from tests.lib.wheel import make_wheel


def test_all_releases_allows_prereleases(script: PipTestEnvironment) -> None:
    """Test that --all-releases :all: allows installing pre-release versions."""
    pkg_path = create_basic_wheel_for_package(script, "simple", "1.0a1")

    result = script.pip_install_local(
        "--all-releases=:all:", "simple==1.0a1", find_links=[pkg_path.parent]
    )
    result.assert_installed("simple", editable=False)


def test_all_releases_package_specific(script: PipTestEnvironment) -> None:
    """Test --all-releases with package allows pre-releases for that package."""
    pkg_path = create_basic_wheel_for_package(script, "simple", "1.0a1")

    result = script.pip_install_local(
        "--all-releases=simple", "simple==1.0a1", find_links=[pkg_path.parent]
    )
    result.assert_installed("simple", editable=False)


def test_only_final_blocks_prereleases(script: PipTestEnvironment) -> None:
    """Test that --only-final :all: blocks pre-release versions."""
    pkg_path = create_basic_wheel_for_package(script, "simple", "1.0a1")

    result = script.pip_install_local(
        "--only-final=:all:",
        "simple==1.0a1",
        find_links=[pkg_path.parent],
        expect_error=True,
    )
    assert (
        "Could not find a final version that satisfies the requirement" in result.stderr
    )


def test_only_final_package_specific(script: PipTestEnvironment) -> None:
    """Test --only-final with package blocks pre-releases for that package."""
    pkg_path = create_basic_wheel_for_package(script, "simple", "1.0a1")

    result = script.pip_install_local(
        "--only-final=simple",
        "simple==1.0a1",
        find_links=[pkg_path.parent],
        expect_error=True,
    )
    assert (
        "Could not find a final version that satisfies the requirement" in result.stderr
    )


def test_only_final_allows_a_direct_prerelease_required_by_another_package(
    script: PipTestEnvironment,
) -> None:
    wheel = create_basic_wheel_for_package(script, "lib", "2rc1")
    create_basic_wheel_for_package(script, "lib", "1")
    create_basic_wheel_for_package(script, "peer", "1", depends=["lib"])
    create_basic_wheel_for_package(
        script, "app", "1", depends=[f"lib @ {wheel.as_uri()}"]
    )

    script.pip_install_local(
        "--only-final=lib", "peer", "app", find_links=[wheel.parent]
    )

    script.assert_installed(lib="2rc1")


def test_pre_transforms_to_all_releases(script: PipTestEnvironment) -> None:
    """Test that --pre is equivalent to --all-releases :all:."""
    pkg_path = create_basic_wheel_for_package(script, "simple", "1.0a1")

    result = script.pip_install_local(
        "--pre", "simple==1.0a1", find_links=[pkg_path.parent]
    )
    result.assert_installed("simple", editable=False)


def test_pre_with_all_releases_fails(script: PipTestEnvironment) -> None:
    """Test that --pre cannot be used with --all-releases."""
    result = script.pip(
        "install",
        "--pre",
        "--all-releases=pkg1",
        "dummy",
        expect_error=True,
    )
    assert "--pre cannot be used with --all-releases or --only-final" in result.stderr


def test_pre_with_only_final_fails(script: PipTestEnvironment) -> None:
    """Test that --pre cannot be used with --only-final."""
    result = script.pip(
        "install",
        "--pre",
        "--only-final=pkg1",
        "dummy",
        expect_error=True,
    )
    assert "--pre cannot be used with --all-releases or --only-final" in result.stderr


def test_all_releases_none(script: PipTestEnvironment) -> None:
    """Test that --all-releases :none: empties the set."""
    # Create both a prerelease and a final version
    pre_pkg = create_basic_wheel_for_package(script, "simple", "1.0a1")
    create_basic_wheel_for_package(script, "simple", "1.0")

    # Without specifying exact version, it should install the final version
    # because :none: cleared the :all: setting
    script.pip_install_local(
        "--all-releases=:all:",
        "--all-releases=:none:",
        "simple",
        find_links=[pre_pkg.parent],
    )
    script.assert_installed(simple="1.0")


def test_package_specific_overrides_all(script: PipTestEnvironment) -> None:
    """Test that package-specific --only-final overrides :all: --all-releases."""
    pkg_path = create_basic_wheel_for_package(script, "simple", "1.0a1")

    # Allow pre-releases for all packages
    result = script.pip_install_local(
        "--all-releases=:all:",
        "--only-final=simple",  # But not for 'simple'
        "simple==1.0a1",
        find_links=[pkg_path.parent],
        expect_error=True,
    )
    assert (
        "Could not find a final version that satisfies the requirement" in result.stderr
    )


def test_requirements_file_all_releases(script: PipTestEnvironment) -> None:
    """Test --all-releases in requirements file."""
    pkg_path = create_basic_wheel_for_package(script, "simple", "1.0a1")

    req_file = script.temporary_file(
        "reqs.txt", "--all-releases :all:\nsimple==1.0a1\n"
    )

    result = script.pip_install_local("-r", req_file, find_links=[pkg_path.parent])
    result.assert_installed("simple", editable=False)


def test_requirements_file_only_final(script: PipTestEnvironment) -> None:
    """Test --only-final in requirements file."""
    # Create both a prerelease and a final version
    pre_pkg = create_basic_wheel_for_package(script, "simple", "1.0a1")
    create_basic_wheel_for_package(script, "simple", "1.0")

    # No specific version
    req_file = script.temporary_file("reqs.txt", "--only-final :all:\nsimple\n")

    script.pip_install_local("-r", req_file, find_links=[pre_pkg.parent])
    # Should install final version, not prerelease
    script.assert_installed(simple="1.0")


def test_order_only_final_then_all_releases(script: PipTestEnvironment) -> None:
    """Test critical case: --only-final=:all: --all-releases=<package>.

    This tests that argument order is preserved when passed to build backends.
    When the user specifies --only-final=:all: --all-releases=simple, they
    expect 'simple' to allow prereleases (later flag overrides).
    """
    pkg_path = create_basic_wheel_for_package(script, "simple", "1.0a1")

    # This should allow prereleases for 'simple' because --all-releases comes after
    result = script.pip_install_local(
        "--only-final=:all:",
        "--all-releases=simple",
        "simple==1.0a1",
        find_links=[pkg_path.parent],
    )
    result.assert_installed("simple", editable=False)


def test_order_all_releases_then_only_final(script: PipTestEnvironment) -> None:
    """Test reverse case: --all-releases=:all: --only-final=<package>.

    This tests that when the user specifies --all-releases=:all: --only-final=simple,
    'simple' should only allow final releases (later flag overrides).
    """
    pkg_path = create_basic_wheel_for_package(script, "simple", "1.0a1")

    # This should block prereleases for 'simple' because --only-final comes after
    result = script.pip_install_local(
        "--all-releases=:all:",
        "--only-final=simple",
        "simple==1.0a1",
        find_links=[pkg_path.parent],
        expect_error=True,
    )
    assert (
        "Could not find a final version that satisfies the requirement" in result.stderr
    )


def test_no_matching_version_without_release_control(
    script: PipTestEnvironment,
) -> None:
    """Test error message when no version matches without release control flags.

    This verifies the generic "Could not find a version" message is shown
    when release control isn't restricting to final versions only.
    """
    pkg_path = create_basic_wheel_for_package(script, "simple", "1.0")

    # Request a version that doesn't exist, without any release control flags
    result = script.pip_install_local(
        "simple==2.0",
        find_links=[pkg_path.parent],
        expect_error=True,
    )
    assert "Could not find a version that satisfies the requirement" in result.stderr
    # Ensure it's NOT saying "final version"
    assert "Could not find a final version" not in result.stderr


def test_no_matching_version_with_all_releases(
    script: PipTestEnvironment,
) -> None:
    """Test error message when no version matches with --all-releases.

    This verifies the generic "Could not find a version" message is shown
    when --all-releases is used (not restricting to final versions).
    """
    pkg_path = create_basic_wheel_for_package(script, "simple", "1.0")

    # Request a version that doesn't exist, with --all-releases
    result = script.pip_install_local(
        "--all-releases=:all:",
        "simple==2.0",
        find_links=[pkg_path.parent],
        expect_error=True,
    )
    assert "Could not find a version that satisfies the requirement" in result.stderr


def test_pre_flag_with_requirements_file_containing_options(
    script: PipTestEnvironment,
) -> None:
    """Test --pre on command line works with requirements file options.

    Requirements file options overwrote command-line release control.
    """
    pre_pkg = create_basic_wheel_for_package(script, "simple", "2.0a1")
    create_basic_wheel_for_package(script, "simple", "1.0")

    req_file = script.temporary_file(
        "requirements.txt",
        f"--find-links {pre_pkg.parent.as_posix()}\nsimple\n",
    )

    report = script.pip_install_local_report("-r", req_file, find_links=[])
    assert len(report["install"]) == 1
    assert report["install"][0]["metadata"]["version"] == "1.0"

    report = script.pip_install_local_report("--pre", "-r", req_file, find_links=[])
    assert len(report["install"]) == 1
    assert report["install"][0]["metadata"]["version"] == "2.0a1"


def test_reqfile_all_releases_overrides_cmdline_only_final(
    script: PipTestEnvironment,
) -> None:
    """Test requirements file --all-releases overrides command line --only-final."""
    pre_pkg = create_basic_wheel_for_package(script, "simple", "2.0a1")
    create_basic_wheel_for_package(script, "simple", "1.0")

    req_file = script.temporary_file(
        "requirements.txt",
        f"--find-links {pre_pkg.parent.as_posix()}\n--all-releases :all:\nsimple\n",
    )

    report = script.pip_install_local_report(
        "--only-final=:all:", "-r", req_file, find_links=[]
    )
    assert len(report["install"]) == 1
    assert report["install"][0]["metadata"]["version"] == "2.0a1"


def test_reqfile_only_final_overrides_cmdline_all_releases(
    script: PipTestEnvironment,
) -> None:
    """Test requirements file --only-final overrides command line --all-releases."""
    pre_pkg = create_basic_wheel_for_package(script, "simple", "2.0a1")
    create_basic_wheel_for_package(script, "simple", "1.0")

    req_file = script.temporary_file(
        "requirements.txt",
        f"--find-links {pre_pkg.parent.as_posix()}\n--only-final :all:\nsimple\n",
    )

    report = script.pip_install_local_report(
        "--all-releases=:all:", "-r", req_file, find_links=[]
    )
    assert len(report["install"]) == 1
    assert report["install"][0]["metadata"]["version"] == "1.0"


def test_package_specific_overrides_all_in_requirements_file(
    script: PipTestEnvironment,
) -> None:
    """Test package-specific setting overrides :all: in requirements file."""
    pre_pkg = create_basic_wheel_for_package(script, "simple", "2.0a1")
    create_basic_wheel_for_package(script, "simple", "1.0")

    req_file = script.temporary_file(
        "requirements.txt",
        f"--find-links {pre_pkg.parent.as_posix()}\n--all-releases :all:\n"
        "--only-final simple\nsimple\n",
    )

    report = script.pip_install_local_report("-r", req_file, find_links=[])
    assert len(report["install"]) == 1
    assert report["install"][0]["metadata"]["version"] == "1.0"


def test_equal_bounds_do_not_admit_a_yanked_file(script: PipTestEnvironment) -> None:
    listing = yanked_listing(script, [("dep", "2.0", [])])

    script.pip_install_local("dep>=2,<=2", find_links=listing, expect_error=True)

    script.assert_not_installed("dep")


@pytest.mark.parametrize("project", ["dep", "app"])
def test_yanked_constraint_applies_when_the_package_is_needed(
    script: PipTestEnvironment, project: str
) -> None:
    listing = yanked_listing(script, [("dep", "2.0", []), ("app", "1", [])])
    constraint = script.scratch_path / "constraints.txt"
    constraint.write_text("dep==2.0\n")

    report = script.pip_install_local_report(
        "-c",
        constraint,
        project,
        find_links=listing,
        allow_stderr_warning=project == "dep",
    )

    (selected,) = report["install"]
    assert selected["metadata"]["name"] == project
    assert selected["is_yanked"] is (project == "dep")


def test_transitive_pin_keeps_the_parent_without_a_restart(
    script: PipTestEnvironment,
) -> None:
    listing = yanked_listing(
        script,
        [
            ("dep", "1.0", []),
            ("dep", "2.0", []),
            ("app", "2.0", ["dep==2.0"]),
            ("app", "1.0", ["dep==1.0"]),
        ],
    )
    # The first file at dep 2 cannot satisfy its own dependency.
    live = listing.parent / "files" / "dep-2.0-1-py3-none-any.whl"
    make_wheel("dep", "2.0", metadata_updates={"Requires-Dist": "missing"}).save_to(
        live
    )
    with listing.open("a") as page:
        page.write(f'\n<a href="{live.as_uri()}">{live.name}</a>')

    result = script.pip_install_local(
        "--ignore-installed", "app", find_links=listing, allow_stderr_warning=True
    )
    assert not source_restart_positions(result.stdout)
    assert (
        "Using a yanked file for dep 2.0 (dep-2.0-py2.py3-none-any.whl): yanked"
        in result.stderr
    )
    script.assert_installed(app="2.0", dep="2.0")


def test_rejected_pin_cannot_admit_a_yanked_release_for_another_parent(
    script: PipTestEnvironment,
) -> None:
    listing = yanked_listing(
        script,
        [
            ("dep", "1.0", []),
            ("dep", "2.0", []),
            ("app", "2.0", ["dep==2.0", "missing==1"]),
            ("app", "1.0", ["dep>=2"]),
        ],
    )
    result = script.pip_install_local("app", find_links=listing, expect_error=True)
    assert result.returncode == 1
    assert "missing==1" in result.stderr
    assert "No matching distribution found" in result.stderr
    assert "Traceback" not in result.stderr
    script.assert_not_installed("app", "dep")


@pytest.mark.parametrize("roots", [("dep>=2", "bridge"), ("bridge", "dep>=2")])
def test_hidden_pin_is_independent_of_input_order(
    script: PipTestEnvironment, roots: tuple[str, str]
) -> None:
    listing = yanked_listing(
        script, [("dep", "2.0", []), ("bridge", "1.0", ["dep==2.0"])]
    )
    script.pip_install_local(*roots, find_links=listing, allow_stderr_warning=True)

    script.assert_installed(dep="2.0", bridge="1.0")


@pytest.mark.parametrize(
    "dependency", ['dep==2.0 ; python_version < "2"', 'dep==2.0 ; extra == "unused"']
)
def test_inactive_dependency_pin_cannot_grant_permission(
    script: PipTestEnvironment, dependency: str
) -> None:
    listing = yanked_listing(
        script, [("dep", "2.0", []), ("app", "1.0", ["dep>=2", dependency])]
    )
    script.pip_install_local("app", find_links=listing, expect_error=True)

    script.assert_not_installed("app", "dep")


def mixed_files_listing(
    script: PipTestEnvironment,
    *,
    live_dependency: str = "tools==1",
    withdrawn_dependency: str | None = "tools==2",
    extra_only: bool = False,
) -> Path:
    """Give one version live and yanked wheels with different dependencies."""
    links = []
    for build, dependency, yanked in [
        (1, live_dependency, False),
        (2, withdrawn_dependency, True),
    ]:
        filename = f"dep-1.0-{build}-py3-none-any.whl"
        requirement = (
            f'{dependency}; extra == "feature"'
            if extra_only and dependency is not None
            else dependency
        )
        make_wheel(
            name="dep",
            version="1.0",
            metadata_updates={
                "Provides-Extra": "feature",
                **({} if requirement is None else {"Requires-Dist": requirement}),
            },
        ).save_to(script.scratch_path / filename)
        flag = ' data-yanked="yanked"' if yanked else ""
        links.append(f'<a href="{filename}"{flag}>{filename}</a>')
    for version in ("1", "2"):
        wheel = create_basic_wheel_for_package(script, "tools", version)
        links.append(f'<a href="{wheel.name}">{wheel.name}</a>')
    listing = script.scratch_path / "links.html"
    listing.write_text("\n".join(links))
    return listing


def test_transitive_pin_admits_a_yanked_extra(script: PipTestEnvironment) -> None:
    listing = mixed_files_listing(script, extra_only=True)
    app = create_basic_wheel_for_package(script, "app", "1", depends=["dep==1.0"])
    unrelated = create_basic_wheel_for_package(
        script, "dep", "2.0", extras={"feature": []}
    )
    with listing.open("a") as stream:
        for wheel in (app, unrelated):
            stream.write(f'\n<a href="{wheel.name}">{wheel.name}</a>')

    result = script.pip_install_local(
        "dep[feature]",
        "app",
        "tools==2",
        find_links=listing,
        allow_stderr_warning=True,
    )

    script.assert_installed(dep="1.0", tools="2", app="1")
    assert "dep-1.0-2-py3-none-any.whl" in result.stderr
    assert unrelated.name not in result.stdout


def test_rejected_parent_metadata_cannot_expand_the_live_proof(
    script: PipTestEnvironment,
) -> None:
    """Ignore an extra reached only through a known contradictory parent."""
    listing = mixed_files_listing(script)
    wheels = [
        create_basic_wheel_for_package(script, "app", "1", depends=["dep==1.0"]),
        create_basic_wheel_for_package(
            script,
            "app",
            "2",
            depends=["dep==1.0"],
            extras={"feature": ["ghost==1"]},
        ),
        create_basic_wheel_for_package(script, "parent", "1"),
        create_basic_wheel_for_package(
            script, "parent", "2", depends=["app[feature]==1"]
        ),
    ]
    with listing.open("a") as stream:
        for wheel in wheels:
            stream.write(f'\n<a href="{wheel.name}">{wheel.name}</a>')
    script.pip_expect_warning = True

    script.pip_install_local(
        "--ignore-installed", "app", "parent", "tools==2", find_links=listing
    )

    script.assert_installed(app="2", parent="1", dep="1.0", tools="2")
    script.assert_not_installed("ghost")
    script.pip("check")


@pytest.mark.parametrize(
    "replacement, extra, upfront",
    [
        pytest.param(False, False, False, id="unread-dependency"),
        pytest.param(False, True, True, id="explicit-dependency"),
        pytest.param(True, True, False, id="unread-replacement"),
        pytest.param(True, False, True, id="explicit-replacement"),
    ],
)
def test_live_file_preference_uses_known_sources(
    script: PipTestEnvironment, *, replacement: bool, extra: bool, upfront: bool
) -> None:
    listing = mixed_files_listing(
        script,
        live_dependency="support==1" if replacement else "support>=2",
        withdrawn_dependency=None,
    )
    hidden = script.scratch_path / "hidden"
    hidden.mkdir()
    name = "dep" if replacement else "support"
    direct = create_basic_wheel_for_package(
        script,
        name,
        "1.0" if replacement else "3",
        depends=["support==2"] if replacement else [],
        extras={"feature": []} if replacement else None,
    )
    direct = direct.rename(hidden / direct.name)
    bridge = Path(
        make_wheel(
            name="bridge",
            version="1",
            metadata_updates={"Requires-Dist": f"{name} @ {direct.as_uri()}"},
        ).save_to_dir(script.scratch_path)
    )
    wheels = [
        create_basic_wheel_for_package(script, "bridge", "2"),
        bridge,
        create_basic_wheel_for_package(script, "support", "1"),
    ]
    if replacement:
        wheels.append(create_basic_wheel_for_package(script, "support", "2"))
    with listing.open("a") as stream:
        for wheel in wheels:
            stream.write(f'\n<a href="{wheel.name}">{wheel.name}</a>')
    report = script.scratch_path / "report.json"
    requirements = ["dep[feature]==1.0" if extra else "dep==1.0", "bridge"]
    if replacement:
        requirements.append("support==2")
    if upfront:
        requirements.append(f"{name} @ {direct.as_uri()}")

    # The exact dep pin permits the yanked artifact in the known source domain.
    script.pip_expect_warning = True
    result = tracked_install(
        script,
        *requirements,
        find_links=listing,
        options=("--report", str(report)),
    )

    assert not source_restart_positions(result.stdout)
    reads = [
        line
        for line in result.stdout.splitlines()
        if line.startswith("DEPENDENCY_READ ")
    ]
    assert not any(direct.as_uri() in line for line in reads)
    selected = {
        item["metadata"]["name"]: item
        for item in json.loads(report.read_text())["install"]
    }
    expected_dep = (
        (direct if replacement else script.scratch_path / "dep-1.0-1-py3-none-any.whl")
        if upfront
        else script.scratch_path / "dep-1.0-2-py3-none-any.whl"
    )
    assert selected["dep"]["download_info"]["url"] == expected_dep.as_uri()
    assert selected["dep"]["is_yanked"] is not upfront
    assert selected["bridge"]["metadata"]["version"] == "2"
    assert (
        selected["dep"]["download_info"]["archive_info"]["hashes"]["sha256"]
        == hashlib.sha256(expected_dep.read_bytes()).hexdigest()
    )
    if replacement or upfront:
        script.assert_installed(
            dep="1.0", bridge="2", support="2" if replacement else "3"
        )
    else:
        script.assert_installed(dep="1.0", bridge="2")
        script.assert_not_installed("support")
    script.pip("check")


def test_live_file_can_downgrade_an_independently_requested_package(
    script: PipTestEnvironment,
) -> None:
    listing = mixed_files_listing(script)
    result = script.pip_install_local("tools", "dep==1.0", find_links=listing)

    script.assert_installed(dep="1.0", tools="1")
    assert "Using a yanked file" not in result.stderr


def test_yanked_pin_rejects_an_incompatible_python(script: PipTestEnvironment) -> None:
    wheel = script.scratch_path / "dep-2.0-py3-none-any.whl"
    make_wheel(
        name="dep", version="2.0", metadata_updates={"Requires-Python": ">=100"}
    ).save_to(wheel)
    listing = script.scratch_path / "links.html"
    listing.write_text(f'<a href="{wheel.name}" data-yanked="yanked">wheel</a>')
    result = script.pip_install_local("dep==2.0", find_links=listing, expect_error=True)

    assert ">=100" in result.stderr


def test_extra_can_use_a_yank_after_live_metadata_was_rejected(
    script: PipTestEnvironment,
) -> None:
    listing = mixed_files_listing(script)
    result = script.pip_install_local(
        "dep[feature]==1.0", "tools==2", find_links=listing, allow_stderr_warning=True
    )

    script.assert_installed(dep="1.0", tools="2")
    assert "dep-1.0-2-py3-none-any.whl" in result.stderr


@pytest.mark.parametrize("only_final", [False, True])
def test_prerelease_can_follow_a_conflicting_final(
    script: PipTestEnvironment, only_final: bool
) -> None:
    listing = yanked_listing(
        script, [("dep", "2.0", []), ("dep", "1.0", ["missing"]), ("dep", "1.0a1", [])]
    )
    options = ("--only-final=dep",) if only_final else ()

    script.pip_install_local(
        "dep", *options, find_links=listing, expect_error=only_final
    )

    if only_final:
        script.assert_not_installed("dep")
    else:
        script.assert_installed(dep="1.0a1")


def test_yanking_preserves_a_satisfied_installed_prerelease(
    script: PipTestEnvironment,
) -> None:
    installed = create_basic_wheel_for_package(script, "dep", "1.1a1")
    script.pip("install", "--no-index", installed)
    listing = yanked_listing(
        script,
        [("dep", "1.0", []), ("app", "2.0", ["dep>=1"])],
        yanked={("app", "2.0")},
    )
    script.pip_install_local("app==2.0", find_links=listing, allow_stderr_warning=True)

    script.assert_installed(app="2.0", dep="1.1a1")


@pytest.mark.parametrize("unrelated", [False, True])
def test_unmatched_yank_cannot_admit_a_prerelease(
    script: PipTestEnvironment, unrelated: bool
) -> None:
    packages = [("dep", "4", ["missing==1"]), ("dep", "4rc1", [])]
    if unrelated:
        packages += [("other", "2", []), ("other", "1", [])]
        yanked = {("other", "2")}
        roots = ["dep>=3", "other"]
    else:
        packages += [("dep", "2", [])]
        yanked = {("dep", "2")}
        roots = ["dep>=3"]
    listing = yanked_listing(script, packages, yanked=yanked)

    script.pip_install_local(*roots, find_links=listing, expect_error=True)
    script.assert_not_installed("dep")


def test_yanked_pin_can_replace_an_installed_version(
    script: PipTestEnvironment,
) -> None:
    installed = create_basic_wheel_for_package(script, "dep", "1.0")
    script.pip("install", "--no-index", installed)
    listing = yanked_listing(script, [("dep", "2.0", [])])

    script.pip_install_local("dep==2.0", find_links=listing, allow_stderr_warning=True)

    script.assert_installed(dep="2.0")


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


@pytest.mark.parametrize(
    "late_source", [False, True], ids=["index-only", "direct-source"]
)
def test_dependency_pin_chooses_the_exact_version_label(
    script: PipTestEnvironment, late_source: bool
) -> None:
    for label, build in (("1", 2), ("1.0", 1)):
        make_wheel("dep", label).save_to(
            script.scratch_path / f"dep-{label}-{build}-py3-none-any.whl"
        )
    create_basic_wheel_for_package(script, "app", "1", depends=["dep==1"])
    create_basic_wheel_for_package(script, "other", "2", depends=["dep===1.0"])
    roots = ["app", "other"]
    if late_source:
        create_unfixed_url_dependency(script)
        roots.append("bridge")

    result = script.pip_install_local(*roots, find_links=script.scratch_path)

    script.assert_installed(dep="1.0", app="1", other="2")
    if late_source:
        assert len(source_restart_positions(result.stdout)) == 1
