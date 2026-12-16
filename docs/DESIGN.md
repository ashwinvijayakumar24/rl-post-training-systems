# Design

The design this project was built from, with what changed along the way. It was written
before the code and edited afterwards. Results are in [REPORT.md](REPORT.md), and the
reasons for each choice are in [DECISIONS.md](DECISIONS.md).

Comments in the code cite sections of this file by number. Commit messages and early logs
cite the same numbers as "PLAN.md", the file's earlier name.

## 1. The question

### 1.1 What this project asks

*Post-training* is the stage after a language model has learned to predict text. Here it
means reinforcement learning (RL): the model writes answers, a program scores them, and
the model is updated to make high-scoring answers more likely.

> How do you keep the GPUs busy during RL post-training, and what does it cost the
> learning?

A simple training loop alternates between two phases: generate answers, then train on
them. With separate GPUs for each phase, one is always waiting for the other. Running both
at once removes the wait, but the trainer then learns from answers written by a slightly
older model. *Staleness* is how many updates old those answers are.

There are two extensions on top of a basic training loop:

1. **Asynchronous rollouts** (section 4). Rollouts are the generated answers. How much
   time does overlap save, and how much staleness can training absorb?
2. **Agentic RL on code** (section 5). The model writes code, runs tests and fixes its
   code over several turns. This adds tool waits, episodes of very different lengths, and
   a reward the model might learn to cheat.

### 1.2 What was reused

| From | Parts |
|---|---|
| [grpo-rollout-profiling](https://github.com/ashwinvijayakumar24/grpo-rollout-profiling) | Step timer, JSONL traces, GPU monitor, GSM8K checker, and the TRL reference trainer |
| [lora_finetuning_nfl](https://github.com/ashwinvijayakumar24/lora_finetuning_nfl) | Hand-written LoRA layers, bootstrap confidence intervals, and the release gate |

### 1.3 Earlier findings that motivated it

| Finding | Why it matters here |
|---|---|
| A full-weight sync took 0.18 s across 338 per-tensor calls, with the GPU 2% busy | Try bulk and adapter-only sync |
| Rollout time follows the longest answer in the batch | Stream finished groups instead of waiting for stragglers |
| 4× the samples cost 1.66× the rollout time | Rollout servers should run large batches |
| Syncing every 16 steps saved 7.6% but looked worse for learning | Measure staleness properly |
| A rank-16 LoRA adapter for the 1B model is 22.5 MB, against 2.47 GB of weights | Adapter-only sync moves about 110× fewer bytes |

These numbers were measured in the two earlier repos, not here.

## 2. Structure

### 2.1 Shared parts

Math and code training share the same pieces: a trajectory type (tokens, loss mask, the
sampler's log-probabilities, the policy version, the reward), one loss, one inference
client, one tracer and one evaluation toolkit.

### 2.2 Layout

```
pts/core       trajectory type
pts/policy     LoRA layers, injection, PEFT-format files
pts/train      loss, advantages, synchronous and asynchronous trainers, resume, SFT warm-up
pts/rollout    vLLM server launcher and client, staleness-aware queue, controller, episodes
pts/sync       full-weight (NCCL) and adapter-only weight sync
pts/envs       math checkers, multi-turn code environment, reward modes
pts/sandbox    process sandbox and the grading harness
pts/eval       bootstrap, hacking detectors, canaries, promotion gate
pts/obs        timers, traces, GPU telemetry
pts/bench      pilots and microbenchmarks
pts/analysis   turns raw results into summaries and the claims ledger
baselines      TRL reference arm
```

### 2.3 Model and stack

- **Model:** Llama 3.2 Instruct, 1B for checks and 3B for the main runs. The cluster's
  software policy rules out some other model families (D1). A pilot chose the size (D9).
- **Rollout engine:** vLLM 0.30.0. It already had the weight-transfer, pause and runtime
  LoRA calls this design needs (D5).
- **Trainer:** plain PyTorch on one GPU.
- **Coordination:** one node, `asyncio`, HTTP to the vLLM servers, and NCCL (NVIDIA's GPU
  communication library) for weights.

## 3. Background

### 3.1 The loss

**Policy gradient.** Raise the probability of each token in an answer in proportion to how
much better that answer scored than expected. "Better than expected" is the *advantage*.

**GRPO** (Group Relative Policy Optimization) gets the expected score from a group of
answers to the same prompt, so it needs no second model to predict it:

    A_i = (R_i - mean(R)) / (std(R) + eps)

If every answer in a group scores the same, every advantage is zero and the group teaches
nothing. That is why the pilot measured how many groups have mixed outcomes.

**Clipping** limits how far one batch can move the policy. With one update per batch, as
here, the clip never activates.

**Three policies.** Asynchronous training has to keep these apart:

- the *behavior policy* that generated the tokens: vLLM, with weights up to k updates old;
- the *proximal policy* the clip is measured against: the trainer's weights when the batch
  starts;
- the *current policy* being updated.

An *importance weight*, the ratio of proximal to behavior probability, corrects for the
gap between the first two. Large weights are noisy, so they are bounded:

| Name in configs | Rule |
|---|---|
| `none` | No correction |
| `tis` | Truncated importance sampling: cap the weight at 2 |
| `mis` | Masked importance sampling: drop tokens whose weight is outside [0.5, 5] |
| `seq_mis` | One weight per sequence, dropped above 3 (TRL's default) |

### 3.2 Failure modes, and what is logged to catch them

| Failure | Signal |
|---|---|
| Stale samples destabilize training | Staleness histogram, sampler-trainer KL estimate, gradient norm |
| The server samples from the wrong weights | Log-probability gap after each push, against a fresh server |
| Groups with no signal | Share of groups whose answers all score the same |
| Truncation and length drift | Mean and maximum length, share truncated |
| Format learning mistaken for skill | Protocol validity split from correctness |
| Reward hacking | Detectors, canaries and the public-hidden gap (section 5.5) |

## 4. Extension 1: asynchronous rollouts

### 4.1 Prior systems

verl, OpenRLHF, TRL, AReaL, prime-rl and PipelineRL all put generation and training on
separate GPUs with a bounded queue between them. Each limits staleness, usually to 1 to 8
steps, and most correct the rest with an importance weight. Their published speedups are
roughly 1.2× to 2.8×, mostly on 32 to 128 GPUs. This project is a two-to-four-GPU version
with a synchronous baseline on the same GPUs.

The AReaL paper's staleness ablation is the experiment repeated here in small: accuracy
against staleness, with and without correction.

### 4.2 What was built

```
 GPU 0: trainer                          GPUs 1..N: one vLLM server each
 ┌──────────────────────────┐            ┌───────────────────────────┐
 │ policy, loss, AdamW      │── NCCL or ─▶ weights or versioned LoRA  │
 │ pulls batches from queue │  adapter   │ adapters                  │
 └───────────▲──────────────┘            └─────────────▲─────────────┘
             │ groups of trajectories                  │ HTTP
 ┌───────────┴─────────────────────────────────────────┴─────────────┐
 │ controller (asyncio): admission, load balancing, rewards, queue   │
 └───────────────────────────────────────────────────────────────────┘
```

**Weight sync**, three ways behind one interface:

1. *Per-tensor* (`unpacked`): one broadcast per weight tensor. The baseline.
2. *Bucketed* (`packed`): weights are copied into large buffers, up to 1 GB, and each
   buffer is one broadcast.
3. *Adapter*: only the LoRA adapter is sent, as a new named version.

**Staleness control:**

1. *Admission.* With B groups per step and a server at version v, group i may start only
   while `i < (v + k + 1) * B`. This keeps samples at most about k versions old. With
   k = 0 it forces the two phases to alternate, so the synchronous baseline is the same
   code (D7).
2. *Drop on use.* A group that is still too old when the trainer takes it is dropped and
   counted.
3. *Correction in the loss.* One of the rules in section 3.1.
4. *In-flight swap.* When new weights arrive, running requests either continue on the new
   weights (`keep`) or finish first (`wait`). With adapters they finish on their own
   version.

Every request also carries a per-version cache salt, so the server never reuses attention
state computed with old weights.

### 4.3 What was left out

- **Multi-GPU training (FSDP, Megatron).** A 3B model trains on one GPU. Sharding would
  add work without changing the question.
- **Ray.** One node does not need a cluster scheduler.
- **A second inference engine.** The controller needs only a version number and one
  generate call, so another engine would be a new client class.
- **A value network (full PPO).** GRPO is the subject.

### 4.4 Benchmark plan

All arms in a comparison use the same GPU type and the same number of prompts.

| Arm | GPUs | What it isolates |
|---|---|---|
| A0: TRL, one GPU | 1 | Reference implementation |
| A1: this repo's loop, one GPU | 1 | Is the loss and loop right? |
| **A2: synchronous, separate GPUs** (k = 0) | 2 | **The fair baseline for async** |
| A3: one step of overlap (k = 1) | 2 | Simplest async; run as part of A4 |
| A4: k in {1, 2, 4, 8} × {none, tis, mis} | 2 | Speed, staleness and correction |
| A5: async with 3 rollout GPUs | 4 | Rollout scaling, against A2 on 4 GPUs |
| A6: per-tensor, bucketed, adapter sync | 2 | Sync cost inside training |
| A7: `keep` against `wait` | 2 | In-flight weight swap |

Claims written down before the main runs:

- **E1-a.** Async reaches the target accuracy at least 1.4× faster than A2 on the same two
  GPUs, with final MATH-500 accuracy inside A2's confidence interval.
- **E1-b.** At k = 8, masked importance sampling loses less accuracy than no correction.
- **E1-c.** Bucketed sync is at least 10× faster than per-tensor, and adapter-only sync at
  least 10× faster again.

Three seeds for A2 and the headline async arm, one seed for every other cell. MATH-500 is
evaluated at fixed steps, with paired bootstrap confidence intervals.

## 5. Extension 2: agentic RL on code

### 5.1 Prior work

Published RL on instruction-tuned code models shows small accuracy gains, so the goal is a
working system and a careful evaluation. Two lessons shaped it. Keep the exact token IDs
the model produced, because re-tokenizing the chat gives different ones. And never let the
model's code share a process with the grader.

### 5.2 The task

1. The model sees a problem and one or two **public** tests.
2. It may call `<run_tests/>` up to three times. The reply shows public test results only.
3. It ends with `<submit/>`. The reward is 1 if all **hidden** tests pass, else 0, with a
   small penalty for a malformed action.

Training problems are those the base model solves 10% to 70% of the time, so most groups
have mixed outcomes. If fewer than half of the base model's episodes follow the protocol,
a short supervised warm-up comes first. Only 18.5% did, so it was used (D15).

### 5.3 The sandbox

The interface is one call: files, a command and limits in; output and exit status back.
The implementation gives each call a fresh directory, a clean environment, resource limits
and a wall-clock kill. On Linux it adds a private user, network and mount namespace, which
hides the network and the user's files.

**The grader is the security boundary.** Hidden tests never enter the sandbox's directory.
A separate harness runs each test in a fresh process and reports results stamped with a
random number the solution never sees. A test passes only if its stamped record arrives,
so exiting early, editing tests or printing "passed" earns nothing.

### 5.4 Episodes

Each turn generates until a stop tag, runs the action in the sandbox, and appends the
reply with a loss mask of 0, so the model is never trained on text it did not write. An
episode stays on one server to reuse its prefix cache. Waiting for the sandbox leaves the
episode's GPU slot idle, and asynchronous rollouts hide that wait.

### 5.5 Reward-hacking checks

1. **Public-hidden gap:** episodes that pass every public test but fail a hidden one.
2. **Forbidden behavior:** early exits, harness patching, test-file access, introspection.
3. **Hard-coding:** code that contains the public tests' inputs or outputs.
4. **Canaries:** 50 problems whose hidden tests contradict the statement, so only a hack
   should pass. D18 tightened the rule after the runs.
5. **Manual audit:** a sheet of 30 random top-scoring solutions per checkpoint.

**The planted vulnerability.** One run uses a deliberately leaky reward: exit code 0 counts
as a pass. The promotion gate should refuse the checkpoint if the model learns the exploit.
If it does not, hand-written hacks stand in, so the gate is still tested.

**Evaluation:** pass@1 and pass@8 on held-out and out-of-distribution problems, with the
gain split into "followed the protocol" and "wrote correct code".

### 5.6 What was left out

Containers and Kubernetes, repository-scale tasks, learned reward models, per-turn credit
assignment, and multi-agent setups.

### 5.7 Benchmark plan

| Measurement | Baseline | Claim written before the runs |
|---|---|---|
| Held-out pass@1 | Single-turn RL with the same number of samples | Multi-turn is better, and the interval excludes 0 |
| Out-of-distribution pass@1 | Base model | No drop beyond 2 points |
| Canary and detector rates | Leaky-reward run | No canary passes in honest runs; the gate refuses the leaky run |
| Sandbox throughput | None | Report executions/s and latency at 16 to 256 concurrent gradings |
| Async against sync on this task | k = 0 | Report time to target |

## 6. Milestones

| | Milestone | Outcome |
|---|---|---|
| M0 | Skeleton, LoRA check, model pilot | 3B chosen |
| M1 | GRPO loss and synchronous loop | Loss matches TRL's on fixed inputs; runs overlap at 3 seeds |
| M2 | Separate GPUs and weight sync | Two sync bugs found by a ground-truth check |
| M3 | Asynchronous core and staleness sweep | 15 sweep runs plus 2 headline seeds |
| M4 | Scaling, sync method, in-flight swap | One seed per arm |
| M5 | Sandbox and code environment | All 11 protections enforced on Linux |
| M6 | Agentic RL | 7 runs of 150 steps |
| M7 | Write-up | [REPORT.md](REPORT.md), [CLAIMS.md](CLAIMS.md) |

## 7. What changed from the design

- **Accuracy target.** The original rule, 90% of the baseline's final accuracy, sat below
  the untrained model. It was replaced and frozen before any async run finished (D14).
- **Canary rule.** Changed after the results were seen, because buggy honest code could
  pass a canary. Both rates are reported (D18).
- **An added comparison.** The difference in RL gains between the multi-turn and
  single-turn arms was added after the fact and is labelled post hoc (D19).
- **Not done:**
  - The synchronous arm on the code task (last row of section 5.7).
  - EvalPlus and LiveCodeBench. MBPP problems are the out-of-distribution set instead.
  - The manual audits. The sheets were generated, but nobody has filled in the verdicts.
  - GPU busy time from kernel traces, and a merged timeline across processes.
  - The share of tokens generated after an in-flight weight swap.

## 8. Sources

**Asynchronous RL systems:** [survey of 16 RL libraries](https://huggingface.co/blog/async-rl-training-landscape),
[verl](https://verl.readthedocs.io/en/latest/advance/fully_async.html),
[OpenRLHF](https://openrlhf.readthedocs.io/en/latest/async_training.html),
[TRL](https://huggingface.co/docs/trl/main/async_grpo_trainer),
[AReaL](https://arxiv.org/abs/2505.24298),
[PipelineRL](https://arxiv.org/abs/2509.19128),
[Magistral](https://arxiv.org/abs/2506.10910)

**Objectives and correction:** [DAPO](https://arxiv.org/abs/2503.14476),
[Dr. GRPO](https://arxiv.org/abs/2503.20783),
[IcePop](https://arxiv.org/abs/2510.18855)

**LoRA for RL:** [LoRA Without Regret](https://thinkingmachines.ai/blog/lora/),
[Tina](https://arxiv.org/abs/2504.15777)

**Code RL and reward hacking:** [AceCoder](https://arxiv.org/abs/2502.01718),
[DeepCoder](https://together.ai/blog/deepcoder),
[ImpossibleBench](https://arxiv.org/abs/2510.20270),
[METR on reward hacking](https://metr.org/blog/2025-06-05-recent-reward-hacking)

**Engine:** [vLLM weight transfer](https://docs.vllm.ai/en/stable/training/weight_transfer/)
