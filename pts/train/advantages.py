"""Group-relative advantages: the part of GRPO that replaces PPO's value network.

GRPO samples G completions for each prompt and scores each with a verifier. A
completion's advantage is how much better its reward was than the other completions
of the SAME prompt:

    A_i = (r_i - mean(r_group)) / (std(r_group) + eps)      (scale="group", GRPO paper)
    A_i =  r_i - mean(r_group)                              (scale="none", Dr. GRPO)
    A_i = (r_i - mean(r_group)) / (std(all rewards) + eps)  (scale="batch")

Why the group mean works as a baseline: subtracting any quantity that does not depend
on the sampled action leaves the policy gradient unbiased and reduces its variance. The
group mean estimates the prompt's value V(s) from samples, so no learned critic is
needed. Dividing by the group std is an extra normalization; Dr. GRPO argues it
over-weights prompts that are nearly always right or nearly always wrong (tiny std ->
huge advantages), so "none" is offered too.

When every completion in a group gets the same reward, all its advantages are exactly
0 and the group contributes no gradient. ``zero_signal_fraction`` measures that, and
it is the main way small or saturated tasks waste rollout compute.

All functions take rewards as a flat tensor laid out group by group:
[g0_s0, g0_s1, ..., g0_s(G-1), g1_s0, ...]. This matches TRL's layout, which lets the
oracle test compare outputs element by element.
"""
from __future__ import annotations

from typing import Literal

import torch

Scale = Literal["group", "batch", "none"]
EPS = 1e-4  # same constant as TRL, so std=0 groups give 0/(1e-4) = 0, not NaN


def _unbiased_std(x: torch.Tensor, dim: int | None = None) -> torch.Tensor:
    """Sample std with Bessel's correction (divide by n-1), as TRL's ``nanstd`` uses."""
    if dim is None:
        return x.std(unbiased=True) if x.numel() > 1 else torch.zeros((), dtype=x.dtype, device=x.device)
    return x.std(dim=dim, unbiased=True)


def group_advantages(rewards: torch.Tensor, group_size: int, scale: Scale = "group") -> torch.Tensor:
    """Per-completion advantages, same shape as ``rewards`` (flat, length B*G)."""
    if rewards.dim() != 1 or rewards.numel() % group_size:
        raise ValueError(f"rewards must be flat with length divisible by {group_size}")
    grouped = rewards.view(-1, group_size)
    mean = grouped.mean(dim=1, keepdim=True)
    centered = (grouped - mean).reshape(-1)
    if scale == "none":
        return centered
    if scale == "group":
        std = _unbiased_std(grouped, dim=1).repeat_interleave(group_size)
    elif scale == "batch":
        std = _unbiased_std(rewards).expand_as(rewards)
    else:
        raise ValueError(f"unknown scale {scale!r}")
    return centered / (std + EPS)


def zero_signal_fraction(rewards: torch.Tensor, group_size: int) -> float:
    """Fraction of groups whose rewards are all identical (zero advantage everywhere)."""
    grouped = rewards.view(-1, group_size)
    return (grouped.max(dim=1).values == grouped.min(dim=1).values).float().mean().item()
