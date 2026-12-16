"""CPU tests for batching alignment and the accumulated GRPO step, on a tiny random Llama."""
import copy

import pytest
import torch

from pts.core.trajectory import Trajectory
from pts.train.batching import pack, token_logps
from pts.train.grpo_step import StepConfig, grpo_step
from pts.train.pg_loss import LossConfig
from tests._lora_util import tiny_llama


def _trajs(model, n_groups=3, G=4, seed=0):
    g = torch.Generator().manual_seed(seed)
    out = []
    for gi in range(n_groups):
        prompt = torch.randint(1, 128, (int(torch.randint(3, 9, (1,), generator=g)),), generator=g).tolist()
        for k in range(G):
            comp = torch.randint(1, 128, (int(torch.randint(1, 12, (1,), generator=g)),), generator=g).tolist()
            out.append(Trajectory(f"g{gi}", prompt, comp, [0.0] * len(comp), reward=float((k + gi) % 2)))
    # behavior log-probs = the model's own, so the sampler matches the trainer exactly
    with torch.no_grad():
        for t in out:
            ids = torch.tensor([t.prompt_ids + t.completion_ids])
            lp = token_logps(model, ids, torch.ones_like(ids))[0]
            t.behavior_logprobs = lp[len(t.prompt_ids) - 1 :].tolist()
    return out


def test_pack_aligns_completion_tokens_and_respects_budget():
    model = tiny_llama()
    trajs = _trajs(model)
    batches = pack(trajs, torch.zeros(len(trajs)), max_tokens=40)
    assert sorted(i for b in batches for i in b.index) == list(range(len(trajs)))
    for b in batches:
        assert b.input_ids.numel() <= 40 or b.input_ids.size(0) == 1
        lp = token_logps(model, b.input_ids, b.attention_mask)
        for r, i in enumerate(b.index):
            t = trajs[i]
            assert b.loss_mask[r].sum() == len(t.completion_ids)
            got = lp[r][b.loss_mask[r] > 0]
            assert torch.allclose(got, torch.tensor(t.behavior_logprobs), atol=1e-5)
            assert torch.allclose(b.behavior_logp[r][b.loss_mask[r] > 0], got, atol=1e-5)


@pytest.mark.parametrize("loss_type", ["grpo", "dapo", "dr_grpo"])
def test_accumulated_gradient_equals_full_batch_gradient(loss_type):
    """Micro-batching with share scaling must give the same update as one big batch."""
    torch.manual_seed(0)
    model = tiny_llama()
    trajs = _trajs(model, n_groups=4, G=4)
    lcfg = LossConfig(loss_type=loss_type, max_completion_length=12)

    m_small = copy.deepcopy(model)
    opt_small = torch.optim.SGD(m_small.parameters(), lr=1.0)
    grpo_step(m_small, opt_small, trajs, lcfg, StepConfig(group_size=4, micro_tokens=30, max_grad_norm=1e9),
              device="cpu")

    m_big = copy.deepcopy(model)
    opt_big = torch.optim.SGD(m_big.parameters(), lr=1.0)
    out = grpo_step(m_big, opt_big, trajs, lcfg, StepConfig(group_size=4, micro_tokens=10_000, max_grad_norm=1e9),
                    device="cpu")
    assert out["n_micro"] == 1
    for a, b in zip(m_small.parameters(), m_big.parameters(), strict=False):
        assert torch.allclose(a, b, atol=1e-6)
    assert abs(out["sampler_kl_est"]) < 1e-5  # behavior logprobs came from the same model


def test_step_increases_logprob_of_rewarded_completions():
    torch.manual_seed(0)
    model = tiny_llama()
    trajs = _trajs(model, n_groups=2, G=4)
    opt = torch.optim.SGD(model.parameters(), lr=0.5)

    def mean_lp(rewarded: bool):
        with torch.no_grad():
            vals = []
            for t in trajs:
                if (t.reward > 0) == rewarded:
                    ids = torch.tensor([t.prompt_ids + t.completion_ids])
                    vals.append(token_logps(model, ids, torch.ones_like(ids))[0, len(t.prompt_ids) - 1 :].mean())
            return torch.stack(vals).mean().item()

    before_good, before_bad = mean_lp(True), mean_lp(False)
    for _ in range(3):
        grpo_step(model, opt, trajs, LossConfig(), StepConfig(group_size=4), device="cpu")
    assert mean_lp(True) > before_good
    assert mean_lp(False) < before_bad


@pytest.mark.parametrize("temperature", [1.0, 0.7])
def test_chunked_logps_match_reference_value_and_grad(temperature):
    from pts.train.batching import token_logps_reference

    torch.manual_seed(0)
    model = tiny_llama()
    ids = torch.randint(1, 128, (3, 17))
    mask = torch.ones_like(ids)
    w = torch.randn(3, 16)
    a = token_logps(model, ids, mask, temperature, chunk_tokens=7)
    (a * w).sum().backward()
    ga = [p.grad.clone() for p in model.parameters()]
    model.zero_grad()
    b = token_logps_reference(model, ids, mask, temperature)
    (b * w).sum().backward()
    assert torch.allclose(a, b, atol=1e-5)
    for x, y in zip(ga, (p.grad for p in model.parameters()), strict=False):
        assert torch.allclose(x, y, atol=1e-5)
