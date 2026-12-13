"""vLLM as the rollout engine.

``ColocatedEngine`` runs vLLM inside the trainer's process on the trainer's GPU (TRL's
"colocate" mode): generation and training take turns on one device, and new weights
are copied into vLLM's model tensor by tensor with ``load_weights``. This is arm A1.

Settings that matter for RL correctness:

- ``logprobs_mode="processed_logprobs"``: the log-probs vLLM returns are of the
  distribution it actually sampled from (after temperature), so they are the true
  behavior log-probs log mu. The default ("raw") reports pre-temperature log-probs,
  which would bias the importance weights whenever temperature != 1.
- ``logprobs=0`` per request: return the log-prob of the sampled token only.
- ``distributed_executor_backend="external_launcher"``: no worker subprocess, so the
  driver worker's model object is reachable for in-place weight loading.
- After a weight update, ``reset_prefix_cache`` drops cached KV blocks computed with
  the old weights; otherwise a later prompt sharing a prefix would reuse stale KV.
"""
from __future__ import annotations

import os
import socket

from pts.core.trajectory import Trajectory


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class ColocatedEngine:
    def __init__(self, model_path: str, gpu_memory_utilization: float = 0.3, max_model_len: int = 4096,
                 seed: int = 0, enforce_eager: bool = False):
        from vllm import LLM

        # vLLM in external_launcher mode builds a one-process torch.distributed group.
        os.environ.setdefault("RANK", "0")
        os.environ.setdefault("LOCAL_RANK", "0")
        os.environ.setdefault("WORLD_SIZE", "1")
        os.environ.setdefault("MASTER_ADDR", "127.0.0.1")
        os.environ.setdefault("MASTER_PORT", str(_free_port()))
        self.llm = LLM(
            model=model_path, gpu_memory_utilization=gpu_memory_utilization, max_model_len=max_model_len,
            seed=seed, dtype="bfloat16", distributed_executor_backend="external_launcher",
            logprobs_mode="processed_logprobs", max_num_batched_tokens=8192, enforce_eager=enforce_eager,
        )
        self.tokenizer = self.llm.get_tokenizer()
        self.version = 0

    def _vllm_model(self):
        return self.llm.llm_engine.model_executor.driver_worker.model_runner.model

    def generate(self, rows: list[dict], n: int, max_tokens: int, temperature: float = 1.0,
                 seed: int | None = None) -> list[Trajectory]:
        """Sample ``n`` completions per row; returns trajectories grouped row by row."""
        from vllm import SamplingParams

        params = SamplingParams(n=n, temperature=temperature, top_p=1.0, max_tokens=max_tokens, logprobs=0,
                                seed=seed)
        outs = self.llm.chat([r["prompt"] for r in rows], params, use_tqdm=False)
        trajs = []
        for r, o in zip(rows, outs, strict=True):
            for c in o.outputs:
                lps = [lp[tok].logprob for tok, lp in zip(c.token_ids, c.logprobs, strict=True)]
                trajs.append(Trajectory(
                    group_id=r["id"], prompt_ids=list(o.prompt_token_ids), completion_ids=list(c.token_ids),
                    behavior_logprobs=lps, policy_version=self.version, finish_reason=c.finish_reason or "stop",
                    info={"text": c.text, "answer": r["answer"]},
                ))
        return trajs

    def greedy(self, rows: list[dict], max_tokens: int) -> list[str]:
        from vllm import SamplingParams

        outs = self.llm.chat([r["prompt"] for r in rows], SamplingParams(temperature=0.0, max_tokens=max_tokens),
                             use_tqdm=False)
        return [o.outputs[0].text for o in outs]

    def push_weights_per_tensor(self, named_params, version: int) -> dict:
        """Copy each parameter into vLLM with one ``load_weights`` call (TRL's method).

        Returns counts so the caller can log how many tensors and bytes moved.
        """
        model = self._vllm_model()
        n, nbytes = 0, 0
        for name, p in named_params:
            t = p.detach()
            t = t.bfloat16() if t.is_floating_point() else t  # trainer keeps fp32 masters; vLLM serves bf16
            model.load_weights([(name, t)])
            n += 1
            nbytes += t.numel() * t.element_size()
        self.llm.reset_prefix_cache()
        self.version = version
        return {"tensors": n, "bytes": nbytes}
