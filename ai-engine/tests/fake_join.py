"""Stand-in for Playwright's page.expect_response around the join form's POST."""
import asyncio
from types import SimpleNamespace


class JoinResponse:
    def __init__(self, status=200):
        self.value = None
        self._status = status

    async def __aenter__(self):
        self.value = asyncio.get_running_loop().create_future()
        self.value.set_result(SimpleNamespace(status=self._status))
        return self

    async def __aexit__(self, *exc):
        return False
