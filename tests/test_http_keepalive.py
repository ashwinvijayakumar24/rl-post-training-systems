"""A request that lands on a keep-alive connection the server just closed is retried
once; a server that is really gone still raises."""
import asyncio

import aiohttp
import pytest
from aiohttp import web

from pts.rollout import http_engine
from pts.rollout.http_engine import HTTPEngine


def test_retries_one_stale_connection(monkeypatch):
    calls = []

    async def flaky(self, path, json, params, fresh=False):
        calls.append((path, fresh))
        if len(calls) == 1:
            raise aiohttp.ServerDisconnectedError()
        return {"ok": True}

    monkeypatch.setattr(HTTPEngine, "_post_once", flaky)
    assert asyncio.run(HTTPEngine(1, None).post("/start_weight_update", {})) == {"ok": True}
    assert calls == [("/start_weight_update", False), ("/start_weight_update", True)]  # retry: new connection


def test_gives_up_after_second_disconnect(monkeypatch):
    async def dead(self, path, json, params, fresh=False):
        raise aiohttp.ServerDisconnectedError()

    monkeypatch.setattr(HTTPEngine, "_post_once", dead)
    with pytest.raises(aiohttp.ServerDisconnectedError):
        asyncio.run(HTTPEngine(1, None).post("/x", {}))


def test_idle_longer_than_server_keepalive():
    """The real failure: the server drops idle connections after 0.3 s, the client sits
    idle for 1 s (loading a checkpoint), then posts again."""
    async def main():
        app = web.Application()
        app.router.add_post("/ping", lambda r: web.json_response({"pong": 1}))
        runner = web.AppRunner(app, keepalive_timeout=0.3)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        eng = HTTPEngine(port, None)
        try:
            for _ in range(3):
                assert await eng.post("/ping", {}) == {"pong": 1}
                await asyncio.sleep(1.0)
        finally:
            await eng.close()
            await runner.cleanup()

    asyncio.run(main())
    assert http_engine.KEEPALIVE_S < 5  # uvicorn's default keep-alive timeout
