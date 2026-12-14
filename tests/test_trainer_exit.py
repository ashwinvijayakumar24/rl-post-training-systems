"""The trainer's exit path: a leftover task that ignores cancellation cannot keep the
process alive (M6 continuation 17162488 hung for hours in asyncio.run's cleanup), and a
lost connection to a live server exits for resubmission instead of failing the job."""
import asyncio
import time

import aiohttp

from pts.train.grpo_async import _is_transport_error, _run_bounded


def test_bounded_exit_abandons_a_task_that_ignores_cancellation():
    async def stubborn():
        while True:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                continue  # an episode blocked on a dead server behaves like this

    async def main():
        asyncio.ensure_future(stubborn())
        await asyncio.sleep(0)
        return 75

    t0 = time.perf_counter()
    assert _run_bounded(main(), grace_s=0.5) == 75
    assert _run_bounded.stuck == 1
    assert time.perf_counter() - t0 < 5


def test_bounded_exit_is_clean_when_tasks_cancel():
    async def polite():
        await asyncio.sleep(3600)

    async def main():
        asyncio.ensure_future(polite())
        await asyncio.sleep(0)
        return 0

    assert _run_bounded(main(), grace_s=5) == 0
    assert _run_bounded.stuck == 0


def test_transport_error_found_through_the_exception_chain():
    try:
        try:
            raise aiohttp.ServerDisconnectedError()
        except aiohttp.ClientError as e:
            raise RuntimeError("rollout failed") from e
    except RuntimeError as wrapped:
        assert _is_transport_error(wrapped)
    assert not _is_transport_error(ValueError("a bug"))
