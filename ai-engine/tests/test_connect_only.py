from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.deps import get_app_state
from api.routes.system import router


def test_connect_only_reads_served_world():
    world = {"id": "test", "title": "Test World"}
    foundry = SimpleNamespace(ensure_connected=AsyncMock(), is_connected=True,
                              execute_js=AsyncMock(return_value={"result": world}))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_app_state] = lambda: SimpleNamespace(foundry_client=foundry)
    client = TestClient(app)
    assert client.post("/api/foundry/connect").json() == {"connected": True, "world": world}
    foundry.ensure_connected.assert_awaited_once()
    foundry.execute_js.assert_awaited_once_with(
        "return {title: game.world?.title ?? '', id: game.world?.id ?? ''};"
    )
    foundry.is_connected = False
    assert client.post("/api/foundry/connect").status_code == 502
    foundry.execute_js.assert_awaited_once()
