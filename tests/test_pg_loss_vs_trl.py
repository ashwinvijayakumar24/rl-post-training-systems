"""Oracle test: our loss and its gradient equal TRL 1.14.2's on identical fixed inputs.

TRL's ``GRPOTrainer._compute_loss`` is called as an unbound method on a stub object that
carries only the attributes the loss reads, with ``_get_per_token_logps_and_entropies``
replaced by a function returning our fixed log-probs. Both losses are then
differentiated with respect to the same leaf tensor and compared in fp64.
"""
from collections import defaultdict
from types import SimpleNamespace

import pytest
import torch
from trl import GRPOTrainer

from pts.train.advantages import group_advantages, zero_signal_fraction
from pts.train.pg_loss import LossConfig, pg_loss

B, T, G, MAXLEN = 8, 12, 4, 12


@pytest.fixture(autouse=True)
def _fp64():
    """fp64 for exact comparison, restored afterwards so other test modules are unaffected."""
    prev = torch.get_default_dtype()
    torch.set_default_dtype(torch.float64)
    yield
    torch.set_default_dtype(prev)


class _Acc:
    num_processes = 1
    sync_gradients = True

    def gather(self, x):
        return x

    gather_for_metrics = gather

    def reduce(self, x, reduction="sum"):
        return x


def _inputs(seed: int):
    g = torch.Generator().manual_seed(seed)
    base = -torch.rand(B, T, generator=g) * 3
    mask = torch.ones(B, T)
    for i in range(B):  # ragged lengths, including a near-empty completion
        mask[i, int(torch.randint(1, T + 1, (1,), generator=g)) :] = 0
    old = base + 0.3 * torch.randn(B, T, generator=g)  # ratio far enough from 1 to clip
    beh = old + 0.6 * torch.randn(B, T, generator=g)  # sampler mismatch, some beyond [0.5, 5]
    ref = base + 0.3 * torch.randn(B, T, generator=g)
    rewards = torch.tensor([1.0, 0, 0, 1, 0, 1, 1, 0])[torch.randperm(B, generator=g)]  # mixed groups
    adv = group_advantages(rewards, G)
    return base, mask, old, beh, ref, adv


def _trl_loss(logp_leaf, mask, old, beh, ref, adv, *, loss_type, eps_low, eps_high, beta, is_mode, cap_lo, cap_hi):
    use_is = is_mode is not None
    stub = SimpleNamespace(
        top_entropy_quantile=1.0, off_policy_mask_threshold=None, importance_sampling_level="token",
        beta=beta, loss_type=loss_type, epsilon_low=eps_low, epsilon_high=eps_high,
        args=SimpleNamespace(delta=None, use_bias_correction_kl=True),
        use_vllm=use_is, vllm_importance_sampling_correction=use_is,
        model=SimpleNamespace(training=True), current_gradient_accumulation_steps=1,
        max_completion_length=MAXLEN, accelerator=_Acc(), _entropy_bonus_enabled=False,
        aux_loss_enabled=False, _metrics={"train": defaultdict(list)},
    )
    stub._get_per_token_logps_and_entropies = lambda *a, **k: (logp_leaf, torch.ones_like(logp_leaf), None)
    inputs = {
        "prompt_ids": torch.zeros(B, 1, dtype=torch.long), "prompt_mask": torch.ones(B, 1, dtype=torch.long),
        "completion_ids": torch.zeros(B, T, dtype=torch.long), "completion_mask": mask,
        "advantages": adv, "old_per_token_logps": old, "ref_per_token_logps": ref,
        "num_items_in_batch": mask.sum(),
    }
    if use_is:
        # what TRL's _generate_and_score_completions computes for token_* modes
        if is_mode.startswith("sequence"):
            w = torch.exp(((old - beh) * mask).sum(-1, keepdim=True))
        else:
            w = torch.exp(old - beh)
        if is_mode.endswith("truncate"):
            w = torch.clamp(w, min=cap_lo, max=cap_hi)
        else:
            w = w.masked_fill((w < cap_lo) | (w > cap_hi), 0.0)
        inputs["importance_sampling_ratio"] = w
    stub.args.steps_per_generation = 1
    return GRPOTrainer._compute_loss(stub, None, inputs)


CASES = [
    # loss_type, eps_low, eps_high, beta, our correction, TRL IS mode
    ("grpo", 0.2, 0.2, 0.0, "none", None),
    ("bnpo", 0.2, 0.28, 0.0, "none", None),
    ("dr_grpo", 0.2, 0.2, 0.0, "none", None),
    ("dapo", 0.2, 0.28, 0.0, "none", None),
    ("grpo", 0.2, 0.2, 0.04, "none", None),
    ("dapo", 0.2, 0.28, 0.04, "none", None),
    ("grpo", 0.2, 0.2, 0.0, "tis", "token_truncate"),
    ("dapo", 0.2, 0.28, 0.0, "mis", "token_mask"),
    ("bnpo", 0.2, 0.2, 0.04, "mis", "token_mask"),
    ("grpo", 0.2, 0.2, 0.0, "seq_mis", "sequence_mask"),
    ("dapo", 0.2, 0.28, 0.04, "seq_tis", "sequence_truncate"),
]


@pytest.mark.parametrize("loss_type,eps_low,eps_high,beta,corr,is_mode", CASES)
@pytest.mark.parametrize("seed", [0, 1, 2])
def test_loss_and_grad_match_trl(loss_type, eps_low, eps_high, beta, corr, is_mode, seed):
    base, mask, old, beh, ref, adv = _inputs(seed)
    cap_lo, cap_hi = {"tis": (None, 2.0), "seq_mis": (float("-inf"), 3.0), "seq_tis": (None, 3.0)}.get(corr, (0.5, 5.0))

    ours_leaf = base.clone().requires_grad_(True)
    cfg = LossConfig(loss_type=loss_type, eps_low=eps_low, eps_high=eps_high, beta=beta, correction=corr,
                     tis_cap=2.0, mis_low=0.5, mis_high=5.0, max_completion_length=MAXLEN)
    ours, stats = pg_loss(ours_leaf, old, adv, mask, cfg, beh_logp=beh if corr != "none" else None,
                          ref_logp=ref if beta else None, num_items=mask.sum())
    ours.backward()

    trl_leaf = base.clone().requires_grad_(True)
    theirs = _trl_loss(trl_leaf, mask, old, beh, ref, adv, loss_type=loss_type, eps_low=eps_low,
                       eps_high=eps_high, beta=beta, is_mode=is_mode, cap_lo=cap_lo, cap_hi=cap_hi)
    theirs.backward()

    assert ours.item() == pytest.approx(theirs.item(), abs=1e-10)
    assert torch.allclose(ours_leaf.grad, trl_leaf.grad, atol=1e-10)
    assert ours_leaf.grad.abs().sum() > 0
    # the inputs were built so that clipping actually happens; otherwise the test is weak
    assert stats.clip_low_frac + stats.clip_high_frac > 0


def test_on_policy_single_step_is_reinforce():
    """old_logp=None (one step per batch): ratio is 1, clip inactive, grad = -A/|y| * dlogp."""
    base, mask, *_ , adv = _inputs(0)
    leaf = base.clone().requires_grad_(True)
    loss, stats = pg_loss(leaf, None, adv, mask, LossConfig())
    loss.backward()
    expected = -(adv[:, None] * mask) / mask.sum(-1, keepdim=True) / B
    assert torch.allclose(leaf.grad, expected)
    assert stats.clip_low_frac == stats.clip_high_frac == 0.0 and stats.ratio_mean == pytest.approx(1.0)


def test_advantages_match_trl_formula():
    from trl.trainer.utils import nanstd

    r = torch.tensor([1.0, 0, 0, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0.5, 0, 1, 0])
    mean = r.view(-1, G).mean(1).repeat_interleave(G)
    std = nanstd(r.view(-1, G), dim=1).repeat_interleave(G)
    assert torch.allclose(group_advantages(r, G, "group"), (r - mean) / (std + 1e-4))
    assert torch.allclose(group_advantages(r, G, "none"), r - mean)
    assert torch.allclose(group_advantages(r, G, "batch"), (r - mean) / (nanstd(r) + 1e-4))
    assert zero_signal_fraction(r, G) == 0.5
    a = group_advantages(r, G).view(-1, G)
    assert torch.all(a[1] == 0) and torch.all(a[2] == 0)  # all-same groups give exactly zero


def test_mis_masks_out_of_band_tokens():
    base, mask, old, beh, *_ = _inputs(1)
    _, stats = pg_loss(base, old, torch.ones(B), mask, LossConfig(correction="mis"), beh_logp=beh)
    w = torch.exp(old - beh)
    expect = (((w < 0.5) | (w > 5.0)).double() * mask).sum() / mask.sum()
    assert stats.is_masked_frac == pytest.approx(expect.item())
    assert 0 < stats.is_masked_frac < 1
