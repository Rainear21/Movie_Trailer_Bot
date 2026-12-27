import asyncio
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from version import VERSION
from web import create_app


@pytest.mark.parametrize("path", ["/ping", "/healthz"])
@pytest.mark.parametrize("healthy, status", [(True, 200), (False, 503)])
def test_health_endpoints(path, healthy, status):
    bot = SimpleNamespace(is_healthy=lambda: healthy, is_ready=lambda: healthy,
                          guilds=[], last_ok_check=None)

    async def check():
        async with TestClient(TestServer(create_app(bot))) as client:
            resp = await client.get(path)
            assert resp.status == status
            body = await resp.json()
            assert body["ok"] is healthy
            assert body["version"] == VERSION

    asyncio.run(check())
