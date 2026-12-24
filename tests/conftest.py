import pytest

from setter.scenarios import World


@pytest.fixture
def w():
    return World()
