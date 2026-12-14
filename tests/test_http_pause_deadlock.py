"""A paused server holds every generation request open. The control call that would
release them (/resume) must not wait behind them for a connection: with one shared
aiohttp pool (100 connections) the multi-turn M6 runs, with 256 requests in flight,
deadlocked at their first checkpoint pause."""
import asyncio

from aiohttp import web

from pts.rollout.http_engine import HTTPEngine

IN_FLIGHT = 150  # more than aiohttp's default 100-connection pool


def test_resume_gets_through_while_generation_fills_the_pool():
    async def main():
        unpaused = asyncio.Event()
        unpaused.set()

        async def completions(request):
            await unpaused.wait()
            return web.json_response({"choices": []})

        async def pause(request):
            unpaused.clear()
            return web.json_response({})

        async def resume(request):
            unpaused.set()
            return web.json_response({})

        app = web.Application()
        app.router.add_post("/v1/completions", completions)
        app.router.add_post("/pause", pause)
        app.router.add_post("/resume", resume)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        eng = HTTPEngine(port, None)
        try:
            await eng.post("/pause", params={"mode": "keep"})
            gens = [asyncio.ensure_future(eng.post("/v1/completions", {})) for _ in range(IN_FLIGHT)]
            await asyncio.sleep(0.5)  # every request is now parked on the paused server
            assert not any(g.done() for g in gens)
            await asyncio.wait_for(eng.post("/resume"), 5)
            results = await asyncio.wait_for(asyncio.gather(*gens), 10)
            assert len(results) == IN_FLIGHT
        finally:
            await eng.close()
            await runner.cleanup()

    asyncio.run(main())
