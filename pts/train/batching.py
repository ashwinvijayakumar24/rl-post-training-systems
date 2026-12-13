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


def token_logps(model, input_ids: torch.Tensor, attention_mask: torch.Tensor, temperature: float = 1.0,
                chunk_tokens: int = 4096) -> torch.Tensor:
    """(B, L-1) fp32 log-prob of each next token under ``model``.

    Logits are divided by the sampling temperature first, so the trainer scores tokens
    under the same distribution the sampler drew them from (vLLM's processed logprobs).

    Memory. Llama 3.2's vocabulary has 128,256 entries, so fp32 logits for 8,192 tokens
    are 4.2 GB, and autograd would keep that plus its gradient alive. Instead we run the
    transformer body once, then apply the output layer to ``chunk_tokens`` positions at a
    time inside ``torch.utils.checkpoint``: each chunk's logits exist only while that
    chunk is computed (forward) or recomputed (backward). Result and gradient are
    identical to the unchunked version (tested in tests/test_grpo_step.py).
    """
    from torch.utils.checkpoint import checkpoint

    body = model.get_decoder() if hasattr(model, "get_decoder") else model.model
    hidden = body(input_ids=input_ids, attention_mask=attention_mask).last_hidden_state[:, :-1]
    head = model.get_output_embeddings()
    targets = input_ids[:, 1:]
    B, T, H = hidden.shape

    def chunk_lp(h: torch.Tensor, tgt: torch.Tensor) -> torch.Tensor:
        logits = head(h).float()
        if temperature != 1.0:
            logits = logits / temperature
        return logits.gather(-1, tgt.unsqueeze(-1)).squeeze(-1) - torch.logsumexp(logits, dim=-1)

    flat_h, flat_t = hidden.reshape(B * T, H), targets.reshape(B * T)
    outs = []
    for s in range(0, B * T, chunk_tokens):
        h, t = flat_h[s : s + chunk_tokens], flat_t[s : s + chunk_tokens]
        outs.append(checkpoint(chunk_lp, h, t, use_reentrant=False) if torch.is_grad_enabled() else chunk_lp(h, t))
    return torch.cat(outs).view(B, T)


def token_logps_reference(model, input_ids, attention_mask, temperature: float = 1.0) -> torch.Tensor:
    """Unchunked version, kept only as the oracle for the chunked one."""
    logits = model(input_ids=input_ids, attention_mask=attention_mask).logits[:, :-1].float()
    if temperature != 1.0:
        logits = logits / temperature
    target = input_ids[:, 1:].unsqueeze(-1)
    return logits.gather(-1, target).squeeze(-1) - torch.logsumexp(logits, dim=-1)
