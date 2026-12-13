"""A fake inference engine for CPU tests of the async system.

It returns trajectories with random lengths after a simulated latency proportional to
the longest completion, and records every request with the engine's weight version at
submission, so tests can check what the controller admitted and when.
"""
from __future__ import annotations

import asyncio
import random

from pts.core.trajectory import Trajectory


class FakeEngine:
    def __init__(self, seconds_per_token: float = 1e-4, max_len: int = 64, seed: int = 0,
                 straggler_prob: float = 0.0, straggler_factor: float = 10.0):
        self.version = 0
        self.spt = seconds_per_token
        self.max_len = max_len
        self.rng = random.Random(seed)
        self.straggler_prob = straggler_prob
        self.straggler_factor = straggler_factor
        self.log: list[tuple[str, int]] = []  # (group_id, version at submission)

    async def generate_group(self, row, n, max_tokens, temperature=1.0, seed=None):
        version = self.version
        self.log.append((row["id"], version))
        lens = [self.rng.randint(1, min(self.max_len, max_tokens)) for _ in range(n)]
        delay = max(lens) * self.spt
        if self.rng.random() < self.straggler_prob:
            delay *= self.straggler_factor
        await asyncio.sleep(delay)
        return [Trajectory(group_id=row["id"], prompt_ids=[1, 2, 3], completion_ids=[5] * L,
                           behavior_logprobs=[-1.0] * L, policy_version=version,
                           info={"text": "", "answer": row.get("answer", "")}) for L in lens]
