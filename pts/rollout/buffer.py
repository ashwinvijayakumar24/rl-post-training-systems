"""Bounded, staleness-aware queue of finished GRPO groups between rollout and trainer.

A *group* is the G completions of one prompt. Groups are the unit everywhere in the
async system: GRPO advantages need a whole group, so a partial group is useless.

Two guarantees:

1. **Backpressure.** ``put`` blocks while the queue holds ``capacity_groups`` groups.
   A slow trainer therefore stalls the rollout side instead of letting memory grow.
2. **Staleness bound on consumption.** ``get_batch(n, trainer_version)`` returns only
   groups whose policy version is >= ``trainer_version - max_staleness``. Older groups
   are dropped and counted. With admission control in the controller this should be
   rare; the counter is the evidence.

Groups leave in completion order (first finished, first trained). Waiting for groups in
submission order would make every batch wait for its slowest straggler, which is the
synchronous system's problem all over again.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field

from pts.core.trajectory import Trajectory


@dataclass
class QueueStats:
    depth: int = 0
    max_depth_seen: int = 0
    put_total: int = 0
    consumed_total: int = 0
    dropped_stale: int = 0
    put_wait_s: float = 0.0  # time producers spent blocked on a full queue (backpressure)
    get_wait_s: float = 0.0  # time the trainer spent waiting for data
    staleness_hist: dict[int, int] = field(default_factory=dict)  # of consumed groups


class TrajectoryQueue:
    def __init__(self, capacity_groups: int, max_staleness: int):
        if capacity_groups < 1:
            raise ValueError("capacity_groups must be >= 1")
        self.capacity = capacity_groups
        self.max_staleness = max_staleness
        self._q: deque[list[Trajectory]] = deque()
        self._cond = asyncio.Condition()
        self.stats = QueueStats()

    @staticmethod
    def group_version(group: list[Trajectory]) -> int:
        # The oldest weights any token in the group came from decide its staleness.
        return min(t.policy_version for t in group)

    async def put(self, group: list[Trajectory]) -> None:
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        async with self._cond:
            await self._cond.wait_for(lambda: len(self._q) < self.capacity)
            self.stats.put_wait_s += loop.time() - t0
            self._q.append(group)
            self.stats.put_total += 1
            self.stats.depth = len(self._q)
            self.stats.max_depth_seen = max(self.stats.max_depth_seen, len(self._q))
            self._cond.notify_all()

    async def get_batch(self, n_groups: int, trainer_version: int) -> list[list[Trajectory]]:
        """Wait for ``n_groups`` fresh groups; drop stale ones on the way."""
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        out: list[list[Trajectory]] = []
        oldest_ok = trainer_version - self.max_staleness
        async with self._cond:
            while len(out) < n_groups:
                await self._cond.wait_for(lambda: len(self._q) > 0)
                g = self._q.popleft()
                if self.group_version(g) < oldest_ok:
                    self.stats.dropped_stale += 1
                else:
                    out.append(g)
                    s = trainer_version - self.group_version(g)
                    self.stats.staleness_hist[s] = self.stats.staleness_hist.get(s, 0) + 1
                self.stats.depth = len(self._q)
                self._cond.notify_all()  # space freed: wake blocked producers
        self.stats.consumed_total += len(out)
        self.stats.get_wait_s += loop.time() - t0
        return out

    def __len__(self) -> int:
        return len(self._q)
