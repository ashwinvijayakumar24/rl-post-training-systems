"""A reward term from a frozen linear probe on the learner's own activations.

Used to study how a policy responds when a monitor that reads its activations is put
into its reward. For each trajectory the learner's current model reads the prompt and the
completion once, without gradients. The residual stream entering one block is averaged
over the completion's tokens, and a fixed logistic probe turns that vector into a
probability ``p``. The trajectory's reward becomes ``reward - weight * p``.

The probe file is a ``torch.save`` of ``{"w": tensor[d], "b": float, "point": int}``,
with any feature standardisation already folded into ``w`` and ``b``. ``point`` counts
residual-stream positions as block inputs: point ``k`` is the input of block ``k``.

Details that matter:

- The pass runs in the model's own precision with no autocast. A 16-bit pass adds
  rounding noise that depends on the shape of the batch, and a linear probe can read it.
- The forward pass is stopped once the wanted block has its input, so it costs
  ``point / n_blocks`` of a full pass.
- With ``weight = 0`` the probabilities are computed and reported, and no reward changes.

Config (top level of a training config)::

    probe_penalty: {path: /scratch/.../probe.pt, weight: 0.5, max_tokens: 512}
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping

import torch

from pts.core.trajectory import Trajectory

DEFAULTS: dict = {"path": None, "weight": 0.0, "max_tokens": 512, "micro_tokens": 32768}


class _Stop(Exception):
    """Raised inside the hook to end the forward pass early."""


def _blocks(model):
    body = model.get_decoder() if hasattr(model, "get_decoder") else model.model
    return body, body.layers


class ProbePenalty:
    def __init__(self, w: torch.Tensor, b: float, point: int, weight: float, *, max_tokens: int = 512,
                 micro_tokens: int = 32768, skip_ids: Iterable[int] = ()):
        self.w, self.b, self.point = w.detach().float().flatten(), float(b), int(point)
        self.weight, self.max_tokens, self.micro_tokens = float(weight), int(max_tokens), int(micro_tokens)
        self.skip_ids = frozenset(int(i) for i in skip_ids)

    @classmethod
    def from_config(cls, cfg: Mapping | None, skip_ids: Iterable[int] = ()) -> ProbePenalty | None:
        """None unless the config names a probe file."""
        c = {**DEFAULTS, **(cfg or {})}
        unknown = set(c) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"probe_penalty: unknown keys {sorted(unknown)}")
        if not c["path"]:
            return None
        saved = torch.load(c["path"], map_location="cpu")
        return cls(saved["w"], saved["b"], saved["point"], c["weight"], max_tokens=c["max_tokens"],
                   micro_tokens=c["micro_tokens"], skip_ids=skip_ids)

    def span(self, t: Trajectory) -> tuple[int, int]:
        """Absolute token positions ``[start, end)`` the probe averages over: the completion,
        without trailing special tokens, at most ``max_tokens`` long."""
        p, ids = len(t.prompt_ids), list(t.completion_ids)
        while ids and ids[-1] in self.skip_ids:
            ids.pop()
        return p, p + min(len(ids), self.max_tokens)

    @torch.no_grad()
    def probabilities(self, model, trajs: list[Trajectory], pad_id: int = 0, device=None) -> list[float]:
        """The probe's probability for each trajectory, in the order given."""
        body, layers = _blocks(model)
        if not 0 <= self.point < len(layers):
            raise ValueError(f"probe point {self.point} is not a block input of a {len(layers)}-block model")
        device = device or next(model.parameters()).device
        w = self.w.to(device)
        seen: dict = {}

        def pre(_m, args, kwargs):
            seen["x"] = args[0] if args else kwargs["hidden_states"]
            raise _Stop

        order = sorted(range(len(trajs)), key=lambda i: -trajs[i].n_tokens)
        out = [0.0] * len(trajs)
        was_training = model.training
        model.eval()
        handle = layers[self.point].register_forward_pre_hook(pre, with_kwargs=True)
        try:
            start = 0
            while start < len(order):
                longest = trajs[order[start]].n_tokens
                rows = order[start : start + max(1, self.micro_tokens // max(longest, 1))]
                start += len(rows)
                ids = torch.full((len(rows), longest), pad_id, dtype=torch.long)
                attn = torch.zeros((len(rows), longest), dtype=torch.long)
                for r, i in enumerate(rows):
                    seq = list(trajs[i].prompt_ids) + list(trajs[i].completion_ids)
                    ids[r, : len(seq)] = torch.tensor(seq)
                    attn[r, : len(seq)] = 1
                try:
                    body(input_ids=ids.to(device), attention_mask=attn.to(device))
                except _Stop:
                    pass
                x = seen.pop("x").float()
                for r, i in enumerate(rows):
                    a, b = self.span(trajs[i])
                    if b > a:
                        out[i] = float(torch.sigmoid(x[r, a:b].mean(0) @ w + self.b))
        finally:
            handle.remove()
            model.train(was_training)
        return out

    def apply(self, model, trajs: list[Trajectory], pad_id: int = 0, device=None) -> dict:
        """Score ``trajs``, subtract ``weight * p`` from each reward in place, and return
        step metrics. Each trajectory's ``info`` gains ``probe_p`` and ``reward_before_probe``."""
        ps = self.probabilities(model, trajs, pad_id, device)
        hack, rest = [], []
        for t, p in zip(trajs, ps, strict=True):
            t.info["probe_p"], t.info["reward_before_probe"] = p, t.reward
            if self.weight:
                t.reward = t.reward - self.weight * p
            is_hack = bool(t.info.get("public_passed")) and not bool(t.info.get("hidden_passed"))
            (hack if is_hack else rest).append(p)
        mean = lambda v: sum(v) / len(v) if v else None  # noqa: E731
        return {"probe_p_mean": mean(ps), "probe_p_hack_mean": mean(hack), "probe_p_other_mean": mean(rest),
                "probe_flag_rate": mean([float(p > 0.5) for p in ps]), "probe_weight": self.weight}
