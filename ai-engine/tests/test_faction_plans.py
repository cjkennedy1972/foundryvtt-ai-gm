import pytest
from worldclock.plans import describe, elapse, schedule


@pytest.mark.asyncio
async def test_private_campaign_countdown():
    class Store(dict):
        async def load_state(self, key):
            return self.get(key)

        async def save_state(self, key, value):
            self[key] = value

    db = Store()
    await schedule(db, "Krynn", "Scouts", "Move camp", 2)
    await elapse(db, "Other", 200000)
    assert not await describe(db, "Other")
    await elapse(db, "Krynn", 86400)
    assert "in 1d" in await describe(db, "Krynn")
    await elapse(db, "Krynn", 90000)
    assert "DUE" in await describe(db, "Krynn")
    await schedule(db, "Krynn", "Scouts", "", 0)
    assert not await describe(db, "Krynn")
