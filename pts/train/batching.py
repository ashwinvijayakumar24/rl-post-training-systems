"""Turn a list of trajectories into padded micro-batches and score them with the policy.

Layout. Each row is ``prompt + completion``, right-padded to the micro-batch's longest
row. A causal LM's logits at position i predict token i+1, so per-token tensors have
length L-1 and index t means "the log-prob of token t+1". A completion token at absolute
position p therefore lives at index p-1. Building every per-token tensor (mask, behavior
log-probs, advantages) in that same shifted frame is what keeps them aligned; the unit
tests check this alignment against a hand-computed example.

Micro-batching. Rows are sorted longest first and greedily packed so that
rows x padded length stays under ``max_tokens``. Sorting puts rows of similar length
together, which keeps padding (wasted compute) small.
"""
from __future__ import annotations

from dataclasses import dataclass

import torch

from pts.core.trajectory import Trajectory


@dataclass
class MicroBatch:
    input_ids: torch.Tensor  # (B, L) long
    attention_mask: torch.Tensor  # (B, L) long
    loss_mask: torch.Tensor  # (B, L-1) float, 1 on generated completion tokens
    behavior_logp: torch.Tensor  # (B, L-1) float, 0 where loss_mask is 0
    advantages: torch.Tensor  # (B,) float
    index: list[int]  # positions of these rows in the original trajectory list

    def to(self, device) -> "MicroBatch":
        return MicroBatch(*(t.to(device) for t in (self.input_ids, self.attention_mask, self.loss_mask,
                                                   self.behavior_logp, self.advantages)), self.index)


def pack(trajs: list[Trajectory], advantages: torch.Tensor, max_tokens: int, pad_id: int = 0) -> list[MicroBatch]:
    order = sorted(range(len(trajs)), key=lambda i: -trajs[i].n_tokens)
    groups: list[list[int]] = []
    cur: list[int] = []
    for i in order:
        longest = trajs[cur[0]].n_tokens if cur else trajs[i].n_tokens
        if cur and longest * (len(cur) + 1) > max_tokens:
            groups.append(cur)
            cur = []
        cur.append(i)
    if cur:
        groups.append(cur)
    return [_build(trajs, advantages, g, pad_id) for g in groups]


def _build(trajs: list[Trajectory], advantages: torch.Tensor, idx: list[int], pad_id: int) -> MicroBatch:
    L = max(trajs[i].n_tokens for i in idx)
    B = len(idx)
    ids = torch.full((B, L), pad_id, dtype=torch.long)
    attn = torch.zeros((B, L), dtype=torch.long)
    lmask = torch.zeros((B, L - 1))
    beh = torch.zeros((B, L - 1))
    for r, i in enumerate(idx):
        t = trajs[i]
        p, c = len(t.prompt_ids), len(t.completion_ids)
        ids[r, : p + c] = torch.tensor(t.prompt_ids + t.completion_ids)
        attn[r, : p + c] = 1
        # completion token at absolute position p+k is predicted at shifted index p+k-1
        lmask[r, p - 1 : p - 1 + c] = torch.tensor(t.loss_mask, dtype=torch.float)
        beh[r, p - 1 : p - 1 + c] = torch.tensor(t.behavior_logprobs, dtype=torch.float)
    return MicroBatch(ids, attn, lmask, beh * lmask, advantages[idx].float(), list(idx))


def token_logps(model, input_ids: torch.Tensor, attention_mask: torch.Tensor, temperature: float = 1.0) -> torch.Tensor:
    """(B, L-1) fp32 log-prob of each next token under ``model``.

    Logits are divided by the sampling temperature first, so the trainer scores tokens
    under the same distribution the sampler drew them from (vLLM's processed logprobs).
    Computed as logit[target] - logsumexp(logits) in fp32, which avoids materializing a
    full log_softmax tensor a second time.
    """
    logits = model(input_ids=input_ids, attention_mask=attention_mask).logits[:, :-1]
    logits = logits.float()
    if temperature != 1.0:
        logits = logits / temperature
    target = input_ids[:, 1:].unsqueeze(-1)
    return logits.gather(-1, target).squeeze(-1) - torch.logsumexp(logits, dim=-1)
