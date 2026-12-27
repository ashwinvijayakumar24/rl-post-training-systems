"""async.shared_gpu: the rollout server runs on the trainer's GPU (one-GPU jobs)."""
import pytest

from pts.train.grpo_async import DEFAULTS, server_gpu_index


def test_default_puts_servers_on_their_own_gpus():
    assert DEFAULTS["async"]["shared_gpu"] is False
    cfg = {"rollout_gpus": 3, "shared_gpu": False}
    assert [server_gpu_index(cfg, i) for i in range(3)] == [1, 2, 3]
    assert server_gpu_index({"rollout_gpus": 1}, 0) == 1  # key absent in an old config


def test_shared_gpu_puts_the_server_on_gpu_zero():
    assert server_gpu_index({"rollout_gpus": 1, "shared_gpu": True}, 0) == 0


def test_shared_gpu_refuses_more_than_one_server():
    with pytest.raises(ValueError, match="rollout_gpus == 1"):
        server_gpu_index({"rollout_gpus": 2, "shared_gpu": True}, 0)
