# rl-post-training-systems

RL post-training systems on small Llama models: a GRPO trainer written from scratch, an
asynchronous rollout system (many vLLM workers feeding one trainer, with staleness bounds,
off-policy correction, and LoRA-adapter weight sync), and agentic RL on a multi-turn code
task with a sandboxed test-running verifier and reward-hacking checks.

Status: in progress. See [PLAN.md](PLAN.md) for the design and [PROGRESS.md](PROGRESS.md)
for results as they land. Every number in this repo traces to a file under `results/`.

Prior work this builds on:
[grpo-rollout-profiling](https://github.com/ashwinvijayakumar24/grpo-rollout-profiling)
(where a GRPO step's time goes) and
[lora_finetuning_nfl](https://github.com/ashwinvijayakumar24/lora_finetuning_nfl)
(hand-written LoRA, multi-adapter serving).
