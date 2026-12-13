"""The unit of data that flows from rollout to training.

A trajectory is one sampled completion with everything the trainer needs to learn from
it without asking the inference engine again:

- ``prompt_ids`` / ``completion_ids``: token ids exactly as the engine saw and produced
  them. Training must re-score these exact tokens; re-tokenizing the decoded text can
  produce different ids and silently corrupt the loss.
- ``behavior_logprobs``: the engine's log-prob of each completion token at sampling
  time (log mu). The trainer compares them with its own to correct for sampler/trainer
  mismatch and for staleness in async training.
- ``loss_mask``: 1 for tokens the model generated, 0 for tokens inserted by an
  environment (tool output in multi-turn episodes). Same length as ``completion_ids``.
- ``policy_version``: the weight version that generated the first token. Async training
  uses it to measure and bound staleness.
- ``group_id``: completions of the same prompt share it; GRPO's advantage is computed
  within a group.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Trajectory:
    group_id: str
    prompt_ids: list[int]
    completion_ids: list[int]
    behavior_logprobs: list[float]
    reward: float = 0.0
    policy_version: int = 0
    loss_mask: list[int] | None = None
    finish_reason: str = "stop"
    info: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.loss_mask is None:
            self.loss_mask = [1] * len(self.completion_ids)
        if not (len(self.completion_ids) == len(self.behavior_logprobs) == len(self.loss_mask)):
            raise ValueError("completion_ids, behavior_logprobs and loss_mask must have equal length")

    @property
    def n_tokens(self) -> int:
        return len(self.prompt_ids) + len(self.completion_ids)
