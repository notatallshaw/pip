from email import message_from_string

import pytest

from pip._internal.exceptions import UnsupportedWheel
from pip._internal.utils import wheel

from tests.lib.wheel import make_wheel


def test_wheel_dist_info_dir_none() -> None:
    package = make_wheel(
        "simple", "0.1", metadata=None, wheel_metadata=None, record=None
    )

    with (
        package.as_zipfile() as archive,
        pytest.raises(UnsupportedWheel, match="directory not found"),
    ):
        wheel.parse_wheel(archive, "simple")


@pytest.mark.parametrize(
    "metadata, message",
    [(None, "could not read"), (b"\xff", "error decoding")],
)
def test_invalid_wheel_metadata(metadata: bytes | None, message: str) -> None:
    package = make_wheel("simple", "0.1", wheel_metadata=metadata)

    with (
        package.as_zipfile() as archive,
        pytest.raises(UnsupportedWheel, match=message),
    ):
        wheel.parse_wheel(archive, "simple")


def test_wheel_version_ok() -> None:
    assert wheel.wheel_version(message_from_string("Wheel-Version: 1.9")) == (1, 9)


def test_wheel_version_fails_on_no_wheel_version() -> None:
    with pytest.raises(UnsupportedWheel) as e:
        wheel.wheel_version(message_from_string(""))
    assert "missing Wheel-Version" in str(e.value)


@pytest.mark.parametrize("version", ["", "1.b", "1."])
def test_wheel_version_fails_on_bad_wheel_version(version: str) -> None:
    with pytest.raises(UnsupportedWheel) as e:
        wheel.wheel_version(message_from_string(f"Wheel-Version: {version}"))
    assert "invalid Wheel-Version" in str(e.value)


def test_check_compatibility() -> None:
    name = "test"
    vc = wheel.VERSION_COMPATIBLE

    # Major version is higher - should be incompatible
    higher_v = (vc[0] + 1, vc[1])

    # test raises with correct error
    with pytest.raises(UnsupportedWheel) as e:
        wheel.check_compatibility(higher_v, name)
    assert "is not compatible" in str(e)

    # Should only log.warning - minor version is greater
    higher_v = (vc[0], vc[1] + 1)
    wheel.check_compatibility(higher_v, name)

    # These should work fine
    wheel.check_compatibility(wheel.VERSION_COMPATIBLE, name)

    # E.g if wheel to install is 1.0 and we support up to 1.2
    lower_v = (vc[0], max(0, vc[1] - 1))
    wheel.check_compatibility(lower_v, name)
