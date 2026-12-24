import pytest

from setter.scenarios import SCENARIOS, run_one


@pytest.mark.parametrize("key", [s[0] for s in SCENARIOS])
async def test_client_acceptance(key):
    result = await run_one(key)
    assert result["checks"] and [c["what"] for c in result["checks"] if not c["ok"]] == []
