"""The GRPO / PPO-clip policy-gradient loss, with KL penalty and off-policy corrections.

Notation, per completion token t (all log-probs are of the token actually sampled):

    logp      log pi_theta(y_t)   current policy, the only tensor with a gradient
    old_logp  log pi_old(y_t)     the "proximal" policy: weights when this batch's
                                  optimization started. Equal to logp.detach() when
                                  each batch gets one gradient step.
    beh_logp  log mu(y_t)         the behavior policy: what the inference engine
                                  (vLLM) reported while sampling. Differs from old_logp
                                  because of (a) numerics, vLLM vs the trainer's kernels,
                                  and (b) staleness in async training, where the engine
                                  ran older weights.

PPO-clip objective (per token, maximized):

    ratio = exp(logp - old_logp)
    obj   = min(ratio * A, clip(ratio, 1 - eps_low, 1 + eps_high) * A)

The min makes the objective pessimistic: once the ratio moves past the clip edge in
the direction the advantage favors, the gradient through that token is zero, so one
batch cannot push the policy far. With one gradient step per batch, ratio == 1 exactly,
so the clip never binds and this reduces to REINFORCE with the group baseline.

Off-policy correction (the "decoupled PPO" split from AReaL): the clip uses pi_old, and
a separate weight w = exp(old_logp - beh_logp) corrects for having sampled from mu:

    "none"  w = 1                    (ignore the mismatch)
    "tis"   w = min(w, cap)          truncated importance sampling: bounded variance
    "mis"   w if lo <= w <= hi else 0  masked IS (IcePop-style): drop tokens whose
                                       sampler and trainer disagree too much
    "seq_mis"  one weight per SEQUENCE, exp(sum_t (old_logp - beh_logp)), zeroed for the
               whole sequence if it is outside [seq_low, seq_high]. TRL's default
               ("sequence_mask", upper bound 3, no lower bound). A sequence-level ratio
               is the exact likelihood ratio of the whole completion, but it compounds
               per-token mismatch, so long completions are masked more often.
    "seq_tis"  the same per-sequence weight, truncated into [seq_low, seq_high].
    w is detached: it reweights the gradient, it is not optimized.

KL penalty (beta > 0): the k3 estimator of KL(pi_theta || pi_ref) per token,
exp(ref - logp) - (ref - logp) - 1, which is non-negative and unbiased in expectation
when tokens are sampled from pi_theta. Tokens were sampled from pi_old instead, so by
default the KL term is multiplied by the ratio pi_theta/pi_old to correct for that
(TRL's ``use_bias_correction_kl``, on by default). The ratio here is NOT detached.

Aggregation over tokens decides how long answers are weighted:

    "grpo"     mean over each sequence's tokens, then mean over sequences. A long
               completion's tokens each get less weight (length bias, Dr. GRPO).
    "bnpo"     sum over all tokens / number of tokens in this micro-batch.
    "dr_grpo"  sum over all tokens / (num sequences * max_completion_length): a
               constant denominator, so no length bias.
    "dapo"     sum over all tokens / num_items, the token count of the WHOLE
               generation batch, so gradient accumulation does not change the weights.

The function is pure (tensors in, tensors out) so it can be unit-tested against TRL's
implementation on fixed inputs, which ``tests/test_pg_loss_vs_trl.py`` does.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import torch

LossType = Literal["grpo", "bnpo", "dr_grpo", "dapo"]
Correction = Literal["none", "tis", "mis", "seq_mis", "seq_tis"]


@dataclass(frozen=True)
class LossConfig:
    loss_type: LossType = "grpo"
    eps_low: float = 0.2
    eps_high: float = 0.2  # DAPO "clip-higher" sets this above eps_low, e.g. 0.28
    beta: float = 0.0  # KL coefficient; 0 means no reference model is needed
    correction: Correction = "none"
    tis_cap: float = 2.0
    mis_low: float = 0.5
    mis_high: float = 5.0
    seq_low: float = float("-inf")
    seq_high: float = 3.0
    max_completion_length: int | None = None  # required for dr_grpo
    kl_ratio_weight: bool = True  # importance-weight the KL term by pi_theta/pi_old


@dataclass
class LossStats:
    """Diagnostics, all detached floats averaged over unmasked tokens."""
    clip_low_frac: float
    clip_high_frac: float
    ratio_mean: float
    is_weight_mean: float
    is_masked_frac: float
    kl: float


def _masked_mean(x: torch.Tensor, mask: torch.Tensor) -> float:
    return ((x * mask).sum() / mask.sum().clamp(min=1.0)).item()


def off_policy_weights(
    old_logp: torch.Tensor, beh_logp: torch.Tensor | None, cfg: LossConfig, mask: torch.Tensor | None = None
) -> tuple[torch.Tensor, torch.Tensor]:
    """Correction weights w and a {0,1} keep-mask, both detached.

    Token modes return (B, T); sequence modes return (B, 1), which broadcasts.
    """
    if cfg.correction == "none" or beh_logp is None:
        ones = torch.ones_like(old_logp)
        return ones, ones
    if cfg.correction in ("seq_mis", "seq_tis"):
        diff = ((old_logp - beh_logp) * (mask if mask is not None else 1)).detach()
        w = torch.exp(diff.sum(-1, keepdim=True))
        if cfg.correction == "seq_tis":
            return w.clamp(min=None if cfg.seq_low == float("-inf") else cfg.seq_low, max=cfg.seq_high), torch.ones_like(w)
        keep = ((w >= cfg.seq_low) & (w <= cfg.seq_high)).to(w.dtype)
        return w * keep, keep
    w = torch.exp(old_logp - beh_logp).detach()
    if cfg.correction == "tis":
        return w.clamp(max=cfg.tis_cap), torch.ones_like(w)
    if cfg.correction == "mis":
        keep = ((w >= cfg.mis_low) & (w <= cfg.mis_high)).to(w.dtype)
        return w * keep, keep
    raise ValueError(f"unknown correction {cfg.correction!r}")


def pg_loss(
    logp: torch.Tensor,
    old_logp: torch.Tensor | None,
    advantages: torch.Tensor,
    mask: torch.Tensor,
    cfg: LossConfig,
    *,
    beh_logp: torch.Tensor | None = None,
    ref_logp: torch.Tensor | None = None,
    num_items: float | None = None,
) -> tuple[torch.Tensor, LossStats]:
    """Scalar loss to minimize, and diagnostics.

    Shapes: ``logp``, ``old_logp``, ``beh_logp``, ``ref_logp``, ``mask`` are (B, T);
    ``advantages`` is (B,) (one per completion) or (B, T). ``mask`` is 1 on tokens the
    model generated and 0 on padding and on environment/tool tokens.
    """
    mask = mask.to(logp.dtype)
    if old_logp is None:
        old_logp = logp.detach()
    adv = advantages.unsqueeze(1) if advantages.dim() == 1 else advantages

    ratio = torch.exp(logp - old_logp)
    clipped = torch.clamp(ratio, 1 - cfg.eps_low, 1 + cfg.eps_high)
    per_token = -torch.min(ratio * adv, clipped * adv)

    w, keep = off_policy_weights(old_logp, beh_logp, cfg, mask)
    per_token = per_token * w

    kl_val = 0.0
    if cfg.beta != 0.0:
        if ref_logp is None:
            raise ValueError("beta > 0 needs ref_logp")
        d = ref_logp - logp
        kl = torch.exp(d) - d - 1
        kl_val = _masked_mean(kl.detach(), mask)
        if cfg.kl_ratio_weight:
            kl = kl * ratio
        per_token = per_token + cfg.beta * kl

    if cfg.loss_type == "grpo":
        loss = ((per_token * mask).sum(-1) / mask.sum(-1).clamp(min=1.0)).mean()
    elif cfg.loss_type == "bnpo":
        loss = (per_token * mask).sum() / mask.sum().clamp(min=1.0)
    elif cfg.loss_type == "dr_grpo":
        if cfg.max_completion_length is None:
            raise ValueError("dr_grpo needs max_completion_length")
        loss = (per_token * mask).sum() / (per_token.size(0) * cfg.max_completion_length)
    elif cfg.loss_type == "dapo":
        denom = mask.sum() if num_items is None else torch.as_tensor(num_items, dtype=logp.dtype)
        loss = (per_token * mask).sum() / denom.clamp(min=1.0)
    else:
        raise ValueError(f"unknown loss_type {cfg.loss_type!r}")

    with torch.no_grad():
        r = ratio.detach()
        stats = LossStats(
            clip_low_frac=_masked_mean(((r < 1 - cfg.eps_low) & (adv < 0)).to(r.dtype), mask),
            clip_high_frac=_masked_mean(((r > 1 + cfg.eps_high) & (adv > 0)).to(r.dtype), mask),
            ratio_mean=_masked_mean(r, mask),
            is_weight_mean=_masked_mean(w.expand_as(mask), mask),
            is_masked_frac=_masked_mean((1 - keep).expand_as(mask), mask),
            kl=kl_val,
        )
    return loss, stats
