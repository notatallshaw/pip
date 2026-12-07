import collections
import hashlib
from pathlib import Path

import pytest

from tests.lib import (
    PipTestEnvironment,
    create_basic_sdist_for_package,
    create_basic_wheel_for_package,
    create_test_package,
    create_test_package_with_setup,
)
from tests.lib.resolver import source_restart_positions
from tests.lib.wheel import make_wheel

_FindLinks = collections.namedtuple(
    "_FindLinks",
    "index_html sdist_hash wheel_hash",
)


def _create_find_links(script: PipTestEnvironment) -> _FindLinks:
    sdist_path = create_basic_sdist_for_package(script, "base", "0.1.0")
    wheel_path = create_basic_wheel_for_package(script, "base", "0.1.0")

    sdist_hash = hashlib.sha256(sdist_path.read_bytes()).hexdigest()
    wheel_hash = hashlib.sha256(wheel_path.read_bytes()).hexdigest()

    index_html = script.scratch_path / "index.html"
    index_html.write_text(
        f"""
        <!DOCTYPE html>
        <a href="{sdist_path.as_uri()}#sha256={sdist_hash}">{sdist_path.stem}</a>
        <a href="{wheel_path.as_uri()}#sha256={wheel_hash}">{wheel_path.stem}</a>
        """.strip()
    )

    return _FindLinks(index_html, sdist_hash, wheel_hash)


@pytest.mark.parametrize(
    "use_constraints_file", [False, True], ids=["requirements", "constraints"]
)
def test_no_require_hashes_prefers_user_hash(
    script: PipTestEnvironment, use_constraints_file: bool
) -> None:
    wheel_path = create_basic_wheel_for_package(
        script, "base", "0.1.0", depends=["child"]
    )
    child_path = create_basic_wheel_for_package(script, "child", "0.1.0")
    wheel_hash = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
    child_hash = hashlib.sha256(child_path.read_bytes()).hexdigest()
    wrong_hash = "0" * 64

    index_html = script.scratch_path / "index.html"
    index_html.write_text(
        f'<a href="{wheel_path.as_uri()}#sha256={wheel_hash}">base</a>\n'
        f'<a href="{child_path.as_uri()}#sha256={wrong_hash}">child</a>\n'
    )
    requirements_txt = script.scratch_path / "requirements.txt"
    hashes_txt = requirements_txt
    if use_constraints_file:
        requirements_txt.write_text("base\n")
        hashes_txt = script.scratch_path / "constraints.txt"
    hashes_txt.write_text(f"base==0.1.0 --hash=sha256:{wrong_hash}\n")

    args = (
        "--no-cache-dir",
        "--no-require-hashes",
        *(("--constraint", hashes_txt) if use_constraints_file else ()),
        "--requirement",
        requirements_txt,
    )
    result = script.pip_install_local(*args, find_links=index_html, expect_error=True)

    assert "THESE PACKAGES DO NOT MATCH THE HASHES" in result.stderr
    assert f"Expected sha256 {wrong_hash}" in result.stderr
    assert f"Got        {wheel_hash}" in result.stderr
    result.assert_not_installed("base")
    result.assert_not_installed("child")

    # Requirements without supplied hashes still use index hashes.
    hashes_txt.write_text(f"base==0.1.0 --hash=sha256:{wheel_hash}\n")
    result = script.pip_install_local(*args, find_links=index_html, expect_error=True)

    assert "THESE PACKAGES DO NOT MATCH THE HASHES" in result.stderr
    assert f"Expected sha256 {wrong_hash}" in result.stderr
    assert f"Got        {child_hash}" in result.stderr
    result.assert_not_installed("base")
    result.assert_not_installed("child")

    # A matching supplied hash must also allow a mismatching index hash.
    index_html.write_text(
        f'<a href="{wheel_path.as_uri()}#sha256={wrong_hash}">base</a>\n'
        f'<a href="{child_path.as_uri()}#sha256={child_hash}">child</a>\n'
    )
    result = script.pip_install_local(*args, find_links=index_html)

    result.assert_installed("base", editable=False)
    result.assert_installed("child", editable=False)


@pytest.mark.parametrize(
    "requirements_template, message",
    [
        (
            """
            base==0.1.0 --hash=sha256:{sdist_hash} --hash=sha256:{wheel_hash}
            base==0.1.0 --hash=sha256:{sdist_hash} --hash=sha256:{wheel_hash}
            """,
            "Checked 2 links for project {name!r} against 2 hashes "
            "(2 matches, 0 no digest): discarding no candidates",
        ),
        (
            # Different hash lists are intersected.
            """
            base==0.1.0 --hash=sha256:{sdist_hash} --hash=sha256:{wheel_hash}
            base==0.1.0 --hash=sha256:{sdist_hash}
            """,
            "Checked 2 links for project {name!r} against 1 hashes "
            "(1 matches, 0 no digest): discarding 1 non-matches",
        ),
    ],
    ids=["identical", "intersect"],
)
def test_new_resolver_hash_intersect(
    script: PipTestEnvironment, requirements_template: str, message: str
) -> None:
    find_links = _create_find_links(script)

    requirements_txt = script.scratch_path / "requirements.txt"
    requirements_txt.write_text(
        requirements_template.format(
            sdist_hash=find_links.sdist_hash,
            wheel_hash=find_links.wheel_hash,
        ),
    )

    result = script.pip(
        "install",
        "--no-build-isolation",
        "--no-cache-dir",
        "--no-deps",
        "--no-index",
        "--find-links",
        find_links.index_html,
        "-vv",
        "--requirement",
        requirements_txt,
    )

    assert message.format(name="base") in result.stdout, str(result)


def test_new_resolver_hash_intersect_from_constraint(
    script: PipTestEnvironment,
) -> None:
    find_links = _create_find_links(script)
    sdist_hash = find_links.sdist_hash

    constraints_txt = script.scratch_path / "constraints.txt"
    constraints_txt.write_text(f"base==0.1.0 --hash=sha256:{sdist_hash}")
    requirements_txt = script.scratch_path / "requirements.txt"
    requirements_txt.write_text(
        f"""
        base==0.1.0 --hash=sha256:{sdist_hash} --hash=sha256:{find_links.wheel_hash}
        """,
    )

    result = script.pip(
        "install",
        "--no-build-isolation",
        "--no-cache-dir",
        "--no-deps",
        "--no-index",
        "--find-links",
        find_links.index_html,
        "-vv",
        "--constraint",
        constraints_txt,
        "--requirement",
        requirements_txt,
    )

    message = (
        "Checked 2 links for project {name!r} against 1 hashes "
        "(1 matches, 0 no digest): discarding 1 non-matches"
    ).format(name="base")
    assert message in result.stdout, str(result)


@pytest.mark.parametrize(
    "requirements_template, constraints_template",
    [
        (
            """
            base==0.1.0 --hash=sha256:{sdist_hash}
            base==0.1.0 --hash=sha256:{wheel_hash}
            """,
            "",
        ),
        (
            "base==0.1.0 --hash=sha256:{sdist_hash}",
            "base==0.1.0 --hash=sha256:{wheel_hash}",
        ),
    ],
    ids=["both-requirements", "one-each"],
)
def test_new_resolver_hash_intersect_empty(
    script: PipTestEnvironment,
    requirements_template: str,
    constraints_template: str,
) -> None:
    find_links = _create_find_links(script)

    constraints_txt = script.scratch_path / "constraints.txt"
    constraints_txt.write_text(
        constraints_template.format(
            sdist_hash=find_links.sdist_hash,
            wheel_hash=find_links.wheel_hash,
        ),
    )

    requirements_txt = script.scratch_path / "requirements.txt"
    requirements_txt.write_text(
        requirements_template.format(
            sdist_hash=find_links.sdist_hash,
            wheel_hash=find_links.wheel_hash,
        ),
    )

    result = script.pip(
        "install",
        "--no-build-isolation",
        "--no-cache-dir",
        "--no-deps",
        "--no-index",
        "--find-links",
        find_links.index_html,
        "--constraint",
        constraints_txt,
        "--requirement",
        requirements_txt,
        expect_error=True,
    )

    assert (
        "THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE."
    ) in result.stderr, str(result)


def test_new_resolver_hash_intersect_empty_from_constraint(
    script: PipTestEnvironment,
) -> None:
    find_links = _create_find_links(script)

    constraints_txt = script.scratch_path / "constraints.txt"
    constraints_txt.write_text(
        f"""
        base==0.1.0 --hash=sha256:{find_links.sdist_hash}
        base==0.1.0 --hash=sha256:{find_links.wheel_hash}
        """,
    )

    result = script.pip(
        "install",
        "--no-cache-dir",
        "--no-deps",
        "--no-index",
        "--find-links",
        find_links.index_html,
        "--constraint",
        constraints_txt,
        "base==0.1.0",
        expect_error=True,
    )

    message = "THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE."
    assert message in result.stderr, str(result)


@pytest.mark.parametrize("constrain_by_hash", [False, True])
def test_new_resolver_hash_requirement_and_url_constraint_can_succeed(
    script: PipTestEnvironment,
    constrain_by_hash: bool,
) -> None:
    wheel_path = create_basic_wheel_for_package(script, "base", "0.1.0")

    wheel_hash = hashlib.sha256(wheel_path.read_bytes()).hexdigest()

    requirements_txt = script.scratch_path / "requirements.txt"
    requirements_txt.write_text(
        f"""
        base==0.1.0 --hash=sha256:{wheel_hash}
        """,
    )

    constraints_txt = script.scratch_path / "constraints.txt"
    constraint_text = f"base @ {wheel_path.as_uri()}\n"
    if constrain_by_hash:
        constraint_text += f"base==0.1.0 --hash=sha256:{wheel_hash}\n"
    constraints_txt.write_text(constraint_text)

    script.pip(
        "install",
        "--no-cache-dir",
        "--no-index",
        "--constraint",
        constraints_txt,
        "--requirement",
        requirements_txt,
    )

    script.assert_installed(base="0.1.0")


@pytest.mark.parametrize("constrain_by_hash", [False, True])
def test_new_resolver_hash_requirement_and_url_constraint_can_fail(
    script: PipTestEnvironment,
    constrain_by_hash: bool,
) -> None:
    wheel_path = create_basic_wheel_for_package(script, "base", "0.1.0")
    other_path = create_basic_wheel_for_package(script, "other", "0.1.0")

    other_hash = hashlib.sha256(other_path.read_bytes()).hexdigest()

    requirements_txt = script.scratch_path / "requirements.txt"
    requirements_txt.write_text(
        f"""
        base==0.1.0 --hash=sha256:{other_hash}
        """,
    )

    constraints_txt = script.scratch_path / "constraints.txt"
    constraint_text = f"base @ {wheel_path.as_uri()}\n"
    if constrain_by_hash:
        constraint_text += f"base==0.1.0 --hash=sha256:{other_hash}\n"
    constraints_txt.write_text(constraint_text)

    result = script.pip(
        "install",
        "--no-cache-dir",
        "--no-index",
        "--constraint",
        constraints_txt,
        "--requirement",
        requirements_txt,
        expect_error=True,
    )

    assert (
        "THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE."
    ) in result.stderr, str(result)

    script.assert_not_installed("base", "other")


def test_new_resolver_unpinned_requirement_with_pinned_hash_constraint(
    script: PipTestEnvironment,
) -> None:
    """Regression test for https://github.com/pypa/pip/issues/9243.

    An unpinned requirement combined with a constraints file that supplies both an
    ``==`` pin and ``--hash`` for that distribution used to fail with ``HashUnpinned``:

    > In --require-hashes mode, all requirements must have their versions pinned with ==

    This was because "is_pinned" could not be true for the unpinned requirement, even
    though the constraint did have a pin that was being enforced.
    """
    find_links = _create_find_links(script)

    requirements_txt = script.scratch_path / "requirements.txt"
    requirements_txt.write_text("base\n")

    constraints_txt = script.scratch_path / "constraints.txt"
    constraints_txt.write_text(f"base==0.1.0 --hash=sha256:{find_links.wheel_hash}\n")

    script.pip(
        "install",
        "--no-cache-dir",
        "--no-deps",
        "--no-index",
        "--find-links",
        find_links.index_html,
        "--constraint",
        constraints_txt,
        "--requirement",
        requirements_txt,
    )

    script.assert_installed(base="0.1.0")


def test_new_resolver_hash_with_extras(script: PipTestEnvironment) -> None:
    parent_with_extra_path = create_basic_wheel_for_package(
        script, "parent_with_extra", "0.1.0", depends=["child[extra]"]
    )
    parent_with_extra_hash = hashlib.sha256(
        parent_with_extra_path.read_bytes()
    ).hexdigest()

    parent_without_extra_path = create_basic_wheel_for_package(
        script, "parent_without_extra", "0.1.0", depends=["child"]
    )
    parent_without_extra_hash = hashlib.sha256(
        parent_without_extra_path.read_bytes()
    ).hexdigest()

    child_path = create_basic_wheel_for_package(
        script, "child", "0.1.0", extras={"extra": ["extra"]}
    )
    child_hash = hashlib.sha256(child_path.read_bytes()).hexdigest()

    # Newer release
    create_basic_wheel_for_package(
        script, "child", "0.2.0", extras={"extra": ["extra"]}
    )

    extra_path = create_basic_wheel_for_package(script, "extra", "0.1.0")
    extra_hash = hashlib.sha256(extra_path.read_bytes()).hexdigest()

    requirements_txt = script.scratch_path / "requirements.txt"
    requirements_txt.write_text(
        f"""
        child[extra]==0.1.0 --hash=sha256:{child_hash}
        parent_with_extra==0.1.0 --hash=sha256:{parent_with_extra_hash}
        parent_without_extra==0.1.0 --hash=sha256:{parent_without_extra_hash}
        extra==0.1.0 --hash=sha256:{extra_hash}
        """,
    )

    script.pip(
        "install",
        "--no-cache-dir",
        "--no-index",
        "--find-links",
        script.scratch_path,
        "--requirement",
        requirements_txt,
    )

    script.assert_installed(
        parent_with_extra="0.1.0",
        parent_without_extra="0.1.0",
        child="0.1.0",
        extra="0.1.0",
    )


@pytest.mark.parametrize(
    "source,correct_hash",
    [
        pytest.param("named", True, id="named-wheel"),
        pytest.param("wheel", False, id="unnamed-wheel"),
        pytest.param("sdist", False, id="unnamed-sdist"),
        pytest.param("dependency", False, id="dependency-wheel"),
    ],
)
def test_url_constraint_hashes_are_checked_before_installation(
    script: PipTestEnvironment, source: str, correct_hash: bool
) -> None:
    direct = script.scratch_path / "direct"
    direct.mkdir()
    if source == "sdist":
        supplied = create_basic_sdist_for_package(script, "dep", "1")
        supplied = supplied.rename(direct / supplied.name)
    else:
        supplied = Path(make_wheel("dep", "1").save_to_dir(direct))
    digest = hashlib.sha256(supplied.read_bytes()).hexdigest()
    wanted = digest if correct_hash else "0" * 64
    constraints = script.scratch_path / "constraints.txt"
    constraints.write_text(f"dep @ {supplied.as_uri()} --hash=sha256:{wanted}\n")
    requirements = script.scratch_path / "requirements.txt"
    root = supplied.as_uri()
    if source == "named":
        root = f"dep @ {root}"
    elif source == "dependency":
        app = Path(
            make_wheel(
                "app",
                "1",
                metadata_updates={
                    "Metadata-Version": "2.2",
                    "Requires-Dist": f"dep @ {supplied.as_uri()}",
                },
            ).save_to_dir(script.scratch_path)
        )
        root = f"app==1 --hash=sha256:{hashlib.sha256(app.read_bytes()).hexdigest()}"
    requirements.write_text(root + "\n")

    result = script.pip_install_local(
        "--ignore-installed",
        "-c",
        str(constraints),
        "-r",
        str(requirements),
        find_links=script.scratch_path,
        expect_error=not correct_hash,
    )

    if correct_hash:
        script.assert_installed(dep="1")
        script.pip("check")
    else:
        assert "THESE PACKAGES DO NOT MATCH THE HASHES" in result.stderr
        script.assert_not_installed("app", "dep")


def test_repeated_url_roots_cannot_reuse_a_candidate_with_conflicting_hashes(
    script: PipTestEnvironment,
) -> None:
    supplied = Path(make_wheel("dep", "1").save_to_dir(script.scratch_path))
    digest = hashlib.sha256(supplied.read_bytes()).hexdigest()
    requirements = script.scratch_path / "requirements.txt"
    requirements.write_text(
        f"dep @ {supplied.as_uri()} --hash=sha256:{digest}\n"
        f"dep @ {supplied.as_uri()} --hash=sha256:{'0' * 64}\n"
    )

    result = script.pip_install_local(
        "--ignore-installed",
        "-r",
        str(requirements),
        find_links=script.scratch_path,
        build_isolation=True,
        expect_error=True,
    )

    assert "THESE PACKAGES DO NOT MATCH THE HASHES" in result.stderr
    script.assert_not_installed("dep")


def test_sdist_checks_hashes_from_both_inputs(script: PipTestEnvironment) -> None:
    source = create_basic_sdist_for_package(script, "dep", "1")
    content = source.read_bytes()
    constraint = script.scratch_path / "constraints.txt"
    requirement = script.scratch_path / "requirements.txt"
    constraint.write_text(
        f"dep @ {source.as_uri()} --hash=sha512:{hashlib.sha512(content).hexdigest()}\n"
    )
    requirement.write_text(
        f"{source.as_uri()} --hash=sha256:{hashlib.sha256(content).hexdigest()}\n"
    )

    result = script.pip_install_local(
        "-c",
        constraint,
        "-r",
        requirement,
        find_links=script.scratch_path,
        expect_error=True,
    )

    assert "THESE PACKAGES DO NOT MATCH THE HASHES" in result.stderr
    script.assert_not_installed("dep")


def test_constraint_hash_checks_the_source_of_a_cached_built_wheel(
    script: PipTestEnvironment,
) -> None:
    supplied = create_basic_sdist_for_package(script, "dep", "1")
    cache = script.scratch_path / "cache"
    script.pip(
        "wheel",
        "--no-index",
        "--no-deps",
        "--no-build-isolation",
        "--cache-dir",
        str(cache),
        str(supplied),
    )
    assert list(cache.rglob("dep-1-*.whl"))
    digest = hashlib.sha256(supplied.read_bytes()).hexdigest()
    constraints = script.scratch_path / "constraints.txt"
    constraints.write_text(f"dep @ {supplied.as_uri()} --hash=sha256:{digest}\n")

    result = script.pip_install_local(
        "--ignore-installed",
        "-c",
        str(constraints),
        "--cache-dir",
        str(cache),
        supplied.as_uri(),
        find_links=script.scratch_path,
    )

    assert not source_restart_positions(result.stdout)
    script.assert_installed(dep="1")
    script.pip("check")


@pytest.mark.parametrize(
    "source_kind",
    ["directory", "editable", pytest.param("git", marks=pytest.mark.git)],
)
def test_no_require_hashes_allows_an_unnamed_source_without_an_archive(
    script: PipTestEnvironment, source_kind: str
) -> None:
    if source_kind == "git":
        source = create_test_package(script.scratch_path, name="dep")
        url = "git+" + source.as_uri()
    else:
        source = create_test_package_with_setup(script, name="dep", version="0.1")
        url = source.as_uri()
    constraints = script.scratch_path / "constraints.txt"
    constraints.write_text(f"dep @ {url} --hash=sha256:{'1' * 64}\n")
    requirements = script.scratch_path / "requirements.txt"
    root = "-e " + url if source_kind == "editable" else url
    requirements.write_text(
        f"{root} --hash=sha256:{'1' * 64} --hash=sha256:{'2' * 64}\n"
    )

    script.pip_install_local(
        "--ignore-installed",
        "-c",
        str(constraints),
        "--no-require-hashes",
        "-r",
        str(requirements),
        find_links=script.scratch_path,
    )

    script.assert_installed(dep="0.1")
    script.pip("check")


@pytest.mark.parametrize(
    "named, correct_hash, root_hash",
    [
        (False, False, True),
        (True, True, False),
    ],
)
def test_constraint_url_fragment_hash_is_checked(
    script: PipTestEnvironment, *, named: bool, correct_hash: bool, root_hash: bool
) -> None:
    supplied = Path(make_wheel("dep", "1").save_to_dir(script.scratch_path))
    digest = hashlib.sha256(supplied.read_bytes()).hexdigest()
    wanted = digest if correct_hash else "0" * 64
    constraints = script.scratch_path / "constraints.txt"
    constraints.write_text(f"dep @ {supplied.as_uri()}#sha256={wanted}\n")
    source = supplied.as_uri() + (f"#sha256={digest}" if root_hash else "")
    root = f"dep @ {source}" if named else source

    result = script.pip_install_local(
        "--ignore-installed",
        "-c",
        str(constraints),
        root,
        find_links=script.scratch_path,
        expect_error=not correct_hash,
    )

    if correct_hash:
        script.assert_installed(dep="1")
        script.pip("check")
    else:
        assert "THESE PACKAGES DO NOT MATCH THE HASHES" in result.stderr
        script.assert_not_installed("dep")


@pytest.mark.parametrize("correct_hash", [False, True])
def test_root_fragment_does_not_widen_input_checksum_intersection(
    script: PipTestEnvironment, *, correct_hash: bool
) -> None:
    supplied = Path(make_wheel("dep", "1").save_to_dir(script.scratch_path))
    content = supplied.read_bytes()
    sha256 = hashlib.sha256(content).hexdigest()
    sha512 = hashlib.sha512(content).hexdigest()
    wrong = "0" * 128
    requirements = script.scratch_path / "requirements.txt"
    requirements.write_text(
        f"dep @ {supplied.as_uri()}#sha256={sha256} "
        f"--hash=sha512:{sha512} --hash=sha512:{wrong}\n"
    )
    constraints = script.scratch_path / "constraints.txt"
    constraints.write_text(
        f"dep @ {supplied.as_uri()}#sha512={sha512 if correct_hash else wrong}\n"
    )

    result = script.pip_install_local(
        "--ignore-installed",
        "-c",
        str(constraints),
        "-r",
        str(requirements),
        find_links=script.scratch_path,
        expect_error=not correct_hash,
    )

    if correct_hash:
        script.assert_installed(dep="1")
    else:
        assert "THESE PACKAGES DO NOT MATCH THE HASHES" in result.stderr
        script.assert_not_installed("dep")


def test_disjoint_input_fragments_reject_the_archive(
    script: PipTestEnvironment,
) -> None:
    supplied = Path(make_wheel("dep", "1").save_to_dir(script.scratch_path))
    digest = hashlib.sha256(supplied.read_bytes()).hexdigest()
    constraints = script.scratch_path / "constraints.txt"
    constraints.write_text(
        f"dep @ {supplied.as_uri()}#sha256={digest}\n"
        f"dep @ {supplied.as_uri()}#sha256={'0' * 64}\n"
    )

    result = script.pip_install_local(
        "--ignore-installed",
        "-c",
        str(constraints),
        f"dep @ {supplied.as_uri()}",
        find_links=script.scratch_path,
        expect_error=True,
    )

    assert "THESE PACKAGES DO NOT MATCH THE HASHES" in result.stderr
    script.assert_not_installed("dep")


def test_input_checksum_intersection_ignores_hexadecimal_case(
    script: PipTestEnvironment,
) -> None:
    supplied = Path(make_wheel("dep", "1").save_to_dir(script.scratch_path))
    digest = hashlib.sha256(supplied.read_bytes()).hexdigest()
    requirements = script.scratch_path / "requirements.txt"
    requirements.write_text(
        f"dep @ {supplied.as_uri()}#sha256={digest} --hash=sha256:{digest.upper()}\n"
    )
    constraints = script.scratch_path / "constraints.txt"
    constraints.write_text(f"dep @ {supplied.as_uri()}#sha256={digest}\n")

    script.pip_install_local(
        "--ignore-installed",
        "-c",
        str(constraints),
        "-r",
        str(requirements),
        find_links=script.scratch_path,
    )

    script.assert_installed(dep="1")
    script.pip("check")


def test_selected_dependency_fragment_is_checked(script: PipTestEnvironment) -> None:
    supplied = create_basic_wheel_for_package(script, "dep", "1")
    create_basic_wheel_for_package(
        script, "app", "1", depends=[f"dep @ {supplied.as_uri()}#sha256={'0' * 64}"]
    )

    result = script.pip_install_local(
        "app",
        f"dep @ {supplied.as_uri()}",
        find_links=script.scratch_path,
        expect_error=True,
    )

    assert "THESE PACKAGES DO NOT MATCH THE HASHES" in result.stderr
    script.assert_not_installed("app", "dep")
