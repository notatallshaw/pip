import pytest

from pip._internal.resolution.factory import Factory
from pip._internal.resolution.resolvelib.provider import PipProvider


@pytest.fixture
def provider(factory: Factory) -> PipProvider:
    return PipProvider(
        factory=factory,
        constraints={},
        ignore_dependencies=False,
        only_dependencies=False,
        upgrade_strategy="to-satisfy-only",
        user_requested={},
    )
