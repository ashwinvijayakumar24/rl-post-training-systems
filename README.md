# rl-post-training-systems

RL post-training systems on small Llama models: a GRPO trainer written from scratch, an
asynchronous rollout system (many vLLM workers feeding one trainer, with staleness bounds,
off-policy correction, and LoRA-adapter weight sync), and agentic RL on a multi-turn code
task with a sandboxed test-running verifier and reward-hacking checks.

Status: complete (M0–M7). Results and verdicts: [docs/REPORT.md](docs/REPORT.md) and [docs/CLAIMS.md](docs/CLAIMS.md). See [docs/DESIGN.md](docs/DESIGN.md) for the design and
[docs/BUILD_LOG.md](docs/BUILD_LOG.md) for how it was built. Every number in this repo traces to a file under `results/`.

Prior work this builds on:
[grpo-rollout-profiling](https://github.com/ashwinvijayakumar24/grpo-rollout-profiling)
(where a GRPO step's time goes) and
[lora_finetuning_nfl](https://github.com/ashwinvijayakumar24/lora_finetuning_nfl)
(hand-written LoRA, multi-adapter serving).

## Results (Llama 3.2 3B, H200, PACE `embers`)

| Question | Answer | Source |
|---|---|---|
| Does async GRPO train faster? | 1.59× faster per step (trainer idle 36% → 0.6%), same MATH-500 accuracy (51.1% vs 50.0%) | `results/m3/h200/` |
| How much staleness is safe? | Up to 4 versions with no correction; at 8, no correction collapses (0.2%) and masked IS holds (49.4%) | `results/m3/h200/` |
| Do more rollout GPUs help? | Barely: scaling efficiency 0.33, the single trainer GPU is the bottleneck | `results/m4/h200/` |
| Is bucketed or adapter sync 10× faster? | No: bucketed 2–3.5× over per-tensor, adapter ≈ bucketed at 3B | `results/m2_sync/`, `results/m4/h200/` |
| Does multi-turn code RL beat single-turn? | Ends +3.3 pts ahead, but the lead comes from retries at evaluation; RL gains are equal (−0.6 pts [−2.7, +1.4]) | `results/m6/h200/` |
| Did sandbox launches slow the code runs? | Yes: each forked the whole trainer. With `prlimit` limits, steps are 3.1× (single-turn) and 3.9× (multi-turn) faster; the M6 runs predate the fix | `results/m6/loop_profile/` |
| Does the model learn the leaky-reward exploit? | Not in 150 steps; the gate's refusal is shown with injected hacks | `results/m6/h200/` |

Full write-up: [docs/REPORT.md](docs/REPORT.md). Claim ledger (earned / not earned, generated
from `results/`): [docs/CLAIMS.md](docs/CLAIMS.md).
