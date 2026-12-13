"""Keeps rollout engines busy without letting samples get too stale (AReaL-style).

Admission control. Let B be groups per optimizer step and k the staleness bound. The
trainer at version u (u optimizer steps done) trains on groups number uB..(u+1)B-1 in
consumption order. A group admitted while the engines run version v will be trained at
version about i // B, where i is its admission index, so its staleness is about
i // B - v. Admitting group i only while

    i < (v + k + 1) * B

keeps that at most k. Two special cases make the rule easy to check:

- k = 0: the next step's groups cannot start until the engines hold the newest
  weights, so generation and training strictly alternate. That IS the synchronous
  disaggregated baseline (arm A2), run by the same code.
- large k: the engines run ahead, up to k steps of work queued or in flight.

Groups finish out of order (lengths vary), so an early group can finish late. The
queue drops any group older than k when it is consumed and counts it; with this rule
drops are rare, and the count proves it.

Load balancing: each new group goes to the engine with the fewest groups in flight,
capped at ``max_inflight_per_engine`` so one engine's scheduler is not flooded.

Engine interface used here (both ``HTTPEngine`` and the test ``FakeEngine`` provide it):
``version`` (int attribute) and ``async generate_group(row, n, max_tokens,
temperature, seed) -> list[Trajectory]``.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from pts.core.trajectory import Trajectory
from pts.rollout.buffer import TrajectoryQueue


@dataclass
class ControllerConfig:
    groups_per_step: int
    group_size: int
    max_staleness: int
    max_tokens: int
    temperature: float = 1.0
    max_inflight_per_engine: int = 64
    seed: int = 0


@dataclass
class ControllerStats:
    admitted: int = 0
    completed: int = 0
    admission_blocked_s: float = 0.0
    inflight_peak: int = 0
    per_engine_completed: dict[int, int] = field(default_factory=dict)


class Controller:
    def __init__(self, engines: list, queue: TrajectoryQueue, rows: Iterator[dict], cfg: ControllerConfig,
                 reward_fn: Callable[[Trajectory], float]):
        self.engines = engines
        self.queue = queue
        self.rows = rows
        self.cfg = cfg
        self.reward_fn = reward_fn
        self.inflight = [0] * len(engines)
        self.stats = ControllerStats()
        self._wake = asyncio.Event()
        self._stop = False
        self._tasks: set[asyncio.Task] = set()
        self.error: BaseException | None = None  # first exception from a rollout task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None and self.error is None:
            self.error = task.exception()  # surfaced by the trainer loop; never swallowed
            self._stop = True
            self._wake.set()

    def engines_version(self) -> int:
        return min(e.version for e in self.engines)

    def can_admit(self) -> bool:
        c = self.cfg
        return self.stats.admitted < (self.engines_version() + c.max_staleness + 1) * c.groups_per_step

    def notify_version(self) -> None:
        """Call after engines load new weights: admission may have reopened."""
        self._wake.set()

    async def _one_group(self, ei: int, row: dict, idx: int) -> None:
        try:
            eng = self.engines[ei]
            group = await eng.generate_group(row, self.cfg.group_size, self.cfg.max_tokens, self.cfg.temperature,
                                             seed=self.cfg.seed * 1_000_003 + idx)
            loop = asyncio.get_running_loop()
            rewards = await loop.run_in_executor(None, lambda: [self.reward_fn(t) for t in group])
            for t, r in zip(group, rewards, strict=True):
                t.reward = r
                t.info["admit_index"] = idx
            self.stats.completed += 1
            self.stats.per_engine_completed[ei] = self.stats.per_engine_completed.get(ei, 0) + 1
        finally:
            self.inflight[ei] -= 1
            self._wake.set()
        await self.queue.put(group)

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._stop:
            ei = min(range(len(self.engines)), key=lambda i: self.inflight[i])
            if not self.can_admit() or self.inflight[ei] >= self.cfg.max_inflight_per_engine:
                t0 = loop.time()
                self._wake.clear()
                if not self.can_admit() or self.inflight[ei] >= self.cfg.max_inflight_per_engine:
                    await self._wake.wait()
                self.stats.admission_blocked_s += loop.time() - t0
                continue
            try:
                row = next(self.rows)
            except StopIteration:
                break
            idx = self.stats.admitted
            self.stats.admitted += 1
            self.inflight[ei] += 1
            self.stats.inflight_peak = max(self.stats.inflight_peak, sum(self.inflight))
            task = asyncio.create_task(self._one_group(ei, row, idx))
            self._tasks.add(task)
            task.add_done_callback(self._task_done)

    async def stop(self) -> None:
        self._stop = True
        self._wake.set()
        for t in list(self._tasks):
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
