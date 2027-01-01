"""One GRPO optimizer step on a batch of trajectories, shared by every training loop.

The synchronous loop (A1, A2) and the async trainer (A3/A4) differ only in WHERE the
trajectories come from and WHEN weights are pushed. The math of a step lives here once:

1. rewards -> group-relative advantages (``advantages.py``);
2. pack trajectories into token-budgeted micro-batches (``batching.py``);
3. for each micro-batch: score tokens with the current policy, compute the loss
   (``pg_loss.py``), scale it to its share of the whole batch, backward;
4. clip the global gradient norm, optimizer step.

Gradient accumulation scaling. The loss is defined over the whole batch, but each
micro-batch only sees part of it. Each micro-batch's loss is multiplied by its share
so the accumulated gradient equals the gradient of the full-batch loss:

- "grpo" and "dr_grpo" average over sequences: share = rows in micro-batch / rows total.
- "bnpo" and "dapo" average over tokens: the micro-batch's token sum is divided by
  the batch's total token count (``num_items``), so no extra scaling is needed. For
  "bnpo" this is the global token mean, rather than TRL's mean of per-micro-batch
  means; the two agree when micro-batches have equal token counts.

``old_logp`` is None: each batch gets exactly one optimizer step, so the policy that
generated the PPO ratio's denominator is the current one, and an extra no-grad forward
pass to compute it (which TRL runs whenever vLLM's importance correction is on) would
return the same numbers. Skipping it is a measured saving (docs/BUILD_LOG.md, M1).
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import asdict, dataclass

import torch

from pts.core.trajectory import Trajectory
from pts.train.advantages import Scale, group_advantages, zero_signal_fraction
from pts.train.batching import pack, token_logps
from pts.train.pg_loss import LossConfig, pg_loss


@dataclass
class StepConfig:
    group_size: int = 8
    scale: Scale = "group"
    micro_tokens: int = 16384  # rows x padded length per forward/backward
    max_grad_norm: float = 1.0
    temperature: float = 1.0
    autocast_bf16: bool = True


def _span(timer, name):
    return timer.span(name) if timer is not None else nullcontext()


def grpo_step(model, optimizer, trajs: list[Trajectory], loss_cfg: LossConfig, cfg: StepConfig,
              device="cuda", pad_id: int = 0, timer=None, ref_model=None, reward_hook=None) -> dict:
    """``reward_hook(model, trajs)``, if given, runs first: it may change the trajectories'
    rewards using the current model (see ``probe_penalty.py``) and returns metrics to report."""
    hook_metrics = {}
    if reward_hook is not None:
        with _span(timer, "reward_hook"):
            hook_metrics = reward_hook(model, trajs) or {}
    rewards = torch.tensor([t.reward for t in trajs], dtype=torch.float32)
    adv = group_advantages(rewards, cfg.group_size, cfg.scale)
    batches = pack(trajs, adv, cfg.micro_tokens, pad_id)
    n_rows = len(trajs)
    n_tokens = float(sum(sum(t.loss_mask) for t in trajs))

    model.train()
    acc = {"clip_low_frac": 0.0, "clip_high_frac": 0.0, "is_weight_mean": 0.0, "is_masked_frac": 0.0, "kl": 0.0}
    mismatch_sum = 0.0  # sum over tokens of (beh_logp - logp): estimates KL(mu || pi) per token
    loss_total = 0.0
    amp = torch.autocast("cuda", dtype=torch.bfloat16) if cfg.autocast_bf16 and str(device).startswith("cuda") else nullcontext()
    for mb in batches:
        mb = mb.to(device)
        share = mb.input_ids.size(0) / n_rows
        with _span(timer, "loss_forward"), amp:
            logp = token_logps(model, mb.input_ids, mb.attention_mask, cfg.temperature)
            ref_logp = None
            if loss_cfg.beta:
                with torch.no_grad():
                    ref_logp = token_logps(ref_model, mb.input_ids, mb.attention_mask, cfg.temperature)
            loss, st = pg_loss(logp, None, mb.advantages, mb.loss_mask, loss_cfg,
                               beh_logp=mb.behavior_logp, ref_logp=ref_logp, num_items=n_tokens)
            if loss_cfg.loss_type in ("grpo", "dr_grpo"):
                loss = loss * share
        with _span(timer, "backward"):
            loss.backward()
        loss_total += loss.item()
        tok = mb.loss_mask.sum().item()
        for k in acc:
            acc[k] += getattr(st, k) * tok
        mismatch_sum += ((mb.behavior_logp - logp.detach()) * mb.loss_mask).sum().item()

    with _span(timer, "optimizer_step"):  # top-level bucket; the timer charges exclusive time
        grad_norm = torch.nn.utils.clip_grad_norm_(model.parameters(), cfg.max_grad_norm).item()
        optimizer.step()
        optimizer.zero_grad(set_to_none=True)

    lens = [len(t.completion_ids) for t in trajs]
    out = {
        "loss": loss_total, "grad_norm": grad_norm,
        "reward_mean": rewards.mean().item(), "reward_std": rewards.std().item(),
        "zero_signal_frac": zero_signal_fraction(rewards, cfg.group_size),
        "completion_len_mean": sum(lens) / len(lens), "completion_len_max": max(lens),
        "truncated_frac": sum(t.finish_reason == "length" for t in trajs) / len(trajs),
        "n_micro": len(batches), "n_tokens": n_tokens,
        "sampler_kl_est": mismatch_sum / max(n_tokens, 1.0),
    }
    out.update({k: v / max(n_tokens, 1.0) for k, v in acc.items()})
    out.update(hook_metrics)
    return out


def config_dict(loss_cfg: LossConfig, cfg: StepConfig) -> dict:
    return {"loss": asdict(loss_cfg), "step": asdict(cfg)}
