"""A vLLM server that exits under the trainer turns a rollout error into a checkpoint
and resubmission (rs.Preempted), not a crash; other rollout errors still raise."""
import asyncio

import pytest

from pts.train import resume as rs
from pts.train.grpo_async import _batch_or_rollout_error


class _Queue:
    async def get_batch(self, n, version):
        await asyncio.sleep(3600)


class _Ctl:
    error = RuntimeError("POST /v1/completions -> connection refused")


def _wait(died):
    pre = rs.Preemption()
    return pre, asyncio.run(_batch_or_rollout_error(_Queue(), 4, 1, _Ctl(), pre, died))


def test_dead_server_requests_resubmission():
    with pytest.raises(rs.Preempted):
        pre, _ = _wait(lambda: [0])


def test_dead_server_sets_reason_and_budget():
    pre = rs.Preemption()
    with pytest.raises(rs.Preempted):
        asyncio.run(_batch_or_rollout_error(_Queue(), 4, 1, _Ctl(), pre, lambda: [0]))
    assert pre.requested == "SERVER_DIED"
    assert pre.can_save(60)  # enough time left to write a checkpoint


def test_live_server_error_still_raises():
    with pytest.raises(RuntimeError, match="rollout failed"):
        _wait(lambda: [])
