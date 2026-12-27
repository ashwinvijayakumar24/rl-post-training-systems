# RL Post-Training Systems

[![CI](https://github.com/ashwinvijayakumar24/rl-post-training-systems/actions/workflows/ci.yml/badge.svg)](https://github.com/ashwinvijayakumar24/rl-post-training-systems/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)

A reinforcement learning (RL) training system for small Llama models. In RL
post-training, a finished language model writes answers, a program scores them, and
the model is updated to make good answers more likely. The simple way to do this
leaves one GPU waiting while another works.

This system runs both halves at once. It has a hand-written trainer for GRPO (the RL
method made popular by math-reasoning models), vLLM servers that generate answers, and
a controller that limits how out of date those answers may be. A second part trains the
model to write code over several turns, with a sandbox and grader built to resist
cheating. I ran it on two to four NVIDIA H200 GPUs.

**Short on time?** Read the [results](#results), then [the bugs](#bugs-worth-reading-about).
**Want the full story?** Read the [write-up](docs/REPORT.md).

## Results

Each row links to its evidence. Headline comparisons use three runs with different
random seeds; some use one. See [limits](#limits).

| What I built | What it did | Evidence |
|---|---|---|
| Asynchronous training | 1.59× faster training step on two H200s. The trainer's waiting time fell from 36% to 0.6%, with no measurable loss of accuracy (51.1% against 50.0% on MATH-500) | [Write-up 4.2](docs/REPORT.md#42-async-vs-synchronous-m3) |
| Limits on stale samples | Training stayed stable on samples up to 4 updates old. At 8 updates, the run without correction collapsed to 0.2%, and the corrected runs held 48% and 49% (one run each) | [Write-up 4.3](docs/REPORT.md#43-staleness--correction-m3) |
| GRPO loss from scratch | Loss and gradient equal those of TRL, a standard library, on fixed inputs | [Test](tests/test_pg_loss_vs_trl.py) |
| Weight transfer to vLLM | Full 3B weights reach the server in 69 ms, checked against a freshly loaded server | [Write-up 4.1](docs/REPORT.md#41-weight-sync-cost-m2) |
| Multi-turn coding environment | RL raised held-out problems solved from 68% to 78%. Single-turn RL gained about as much, from 64% to 75% | [Write-up 5.3](docs/REPORT.md#53-multi-turn-vs-single-turn-rl-m6) |
| Sandbox and grader | All 20 hand-written cheats score zero; 17 of them fool a simple grader. 51 gradings per second on 24 CPU cores | [Write-up 5.1](docs/REPORT.md#51-sandbox-m5) |
| Restart after preemption | Seven code-training runs were interrupted 23 times, and lost 34 steps out of 1,050 | [Build log](docs/BUILD_LOG.md#m6-agentic-code-rl-on-gpu-h200-3b) |

### Overlap: the trainer stops waiting

In the baseline, generation and training take turns on separate GPUs. Letting the
trainer use answers from weights one update old hides almost all of the wait. The
training work itself does not change.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/figures/step_time_dark.svg">
  <img alt="Seconds per training step. Taking turns: 14.9 training plus 8.4 waiting. Overlapped: 14.9 training plus 0.1 waiting." src="docs/figures/step_time_light.svg">
</picture>

### Staleness: fine up to 4 updates, risky at 8

A correction gives less weight to answers the current model would no longer write. Up to
4 updates old, it made no clear difference. At 8, the run without it collapsed. Each bar
is one run, so treat the collapse as a warning sign, not a precise threshold.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/figures/staleness_dark.svg">
  <img alt="MATH-500 accuracy by sample age. All runs up to 4 versions old score 47.6% to 51.2%. At 8 versions: no correction 0.2%, capped weights 48.4%, masked weights 49.4%." src="docs/figures/staleness_light.svg">
</picture>

### Coding: retries help, but RL added about the same to both

The multi-turn model may run tests and fix its code before submitting. It finishes 3.3
points ahead of the single-turn model, but it was already 4.0 points ahead before any RL.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/figures/code_rl_dark.svg">
  <img alt="Held-out coding problems solved. Single-turn: 64.3% before RL, 74.9% after. Multi-turn: 68.3% before RL, 78.2% after." src="docs/figures/code_rl_light.svg">
</picture>

### What did not work

- **Faster weight transfer missed its target.** I predicted 10× from sending weights in
  large blocks, and 10× more from sending only a small adapter. Blocks gave 2–3.5× on
  H100 and H200 and nothing on L40S. The adapter added little on H100 and H200
  ([write-up](docs/REPORT.md#41-weight-sync-cost-m2)).
- **More generation GPUs did not help.** Three produced no more tokens per second in
  total than one, because the single trainer GPU was already the bottleneck
  ([write-up](docs/REPORT.md#44-scaling-sync-method-and-in-flight-swap-m4)).
- **Time to a target accuracy was too noisy to use.** It came out 1.87× faster, but the 95%
  interval runs from 0.79× to 3.08×. I quote the time per step instead.
- **The model never learned to cheat.** I trained one model with a deliberately weak
  grader to see whether my checks would catch it. It did not learn the trick in 150 steps,
  so the checks are shown only on cheats I wrote by hand
  ([write-up](docs/REPORT.md#54-the-leaky-reward-run-m6)).
- **My trainer may be slightly worse than TRL's end to end.** It scored 3.2 points lower on
  GSM8K, with an interval of −6.7 to +0.3
  ([write-up](docs/REPORT.md#32-the-loss-matches-trl-and-training-runs-overlap-m1)).

## Bugs worth reading about

- **The server kept using old weights, without an error.** After each update, vLLM reused
  cached work computed with the previous weights. My first fix was for a different, real
  problem and did not move the number. Comparing with a freshly started server exposed
  both ([write-up](docs/REPORT.md#33-weight-sync-is-correct-not-only-fast-m2)).
- **Starting a sandbox froze the trainer.** Each launch copied the whole trainer process and
  blocked it for about 90 ms. Fixing it made steps 3.1× and 3.9× faster in a 12-step test
  ([write-up](docs/REPORT.md#fixed-after-the-runs-sandbox-launches-blocked-the-trainer-m6)).
- **A crash that vanished when I looked for it.** The 3B model received broken weights after
  two to four steps. A check added to find them made the problem disappear, because it
  forced the GPU to finish its work before sending
  ([build log](docs/BUILD_LOG.md#m3-async-trainer-smoke-tests)).
- **A deadlock between "pause" and "resume".** Paused requests held every network
  connection, so the message to resume them could never be sent
  ([build log](docs/BUILD_LOG.md#m6-agentic-code-rl-on-gpu-h200-3b)).
- **An alarm that flagged honest mistakes.** Impossible test problems were meant to catch
  cheating, but ordinary off-by-one errors also passed them. I changed the rule after
  seeing the results, and report both versions
  ([decision D18](docs/DECISIONS.md#d18-a-canary-pass-needs-the-public-tests-too-or-a-fooled-grader-2026-12-15-after-seeing-data)).

## Architecture

```mermaid
flowchart TD
    P[Prompts] --> C[Controller<br/>admission limit, load balancing]
    C -- requests --> V[vLLM servers<br/>1 to 3 GPUs]
    V -- answers --> R[Reward<br/>math checker or sandboxed tests]
    R --> Q[Queue<br/>drops samples that are too old]
    Q -- batches --> T[Trainer, 1 GPU<br/>GRPO loss, staleness correction]
    T -- new weights over NCCL,<br/>or a LoRA adapter --> V
    T -- checkpoints --> G[Evaluation and promotion gate<br/>accuracy, cheating checks]
```

The controller starts a new group of answers only if it will not be too old by the time the
trainer needs it. With that limit set to zero, the two halves take turns. So the baseline
and the asynchronous system are the same code with one setting changed.

**What is built here and what is not.** The trainer, loss, LoRA layers, controller, queue,
weight-transfer logic, sandbox, coding environment, cheating checks and analysis are in
this repo. [vLLM](https://github.com/vllm-project/vllm) generates the text and provides
the low-level weight-transfer calls. [PyTorch](https://pytorch.org) runs the math and
the optimizer. [TRL](https://github.com/huggingface/trl) and
[PEFT](https://github.com/huggingface/peft) are used only as references to check against.
The models are Meta's Llama 3.2 1B and 3B, which have their own license and are not
included. The LoRA layers and timing tools started in two earlier projects of mine,
[lora_finetuning_nfl](https://github.com/ashwinvijayakumar24/lora_finetuning_nfl) and
[grpo-rollout-profiling](https://github.com/ashwinvijayakumar24/grpo-rollout-profiling).

| Path | Contents |
|---|---|
| [`pts/train`](pts/train), [`policy`](pts/policy) | GRPO loss, synchronous and asynchronous trainers, resume, LoRA |
| [`pts/rollout`](pts/rollout), [`sync`](pts/sync) | vLLM client, controller, queue, multi-turn episodes, weight transfer |
| [`pts/envs`](pts/envs), [`sandbox`](pts/sandbox) | Math checkers, coding environment, sandbox and grader |
| [`pts/eval`](pts/eval), [`analysis`](pts/analysis) | Confidence intervals, cheating checks, promotion gate, result summaries |
| [`pts/bench`](pts/bench), [`obs`](pts/obs) | Microbenchmarks, timers, GPU monitoring |
| [`baselines`](baselines) | The TRL reference trainer |
| [`configs`](configs), [`scripts`](scripts) | Run settings, Slurm launchers, figures |
| [`data`](data), [`results`](results) | Frozen datasets, raw results |

## Try it

No GPU or model weights are needed. You need Python 3.12 or newer, on Linux or macOS.

```bash
git clone --depth 1 https://github.com/ashwinvijayakumar24/rl-post-training-systems.git
cd rl-post-training-systems
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[train,analysis,dev]"

make demo     # grade 20 cheating programs two ways, a few seconds
make test     # about 460 tests, 3 minutes
make figures  # redraw the charts above from the raw results
```

The demo runs each cheat against a simple grader that trusts the exit code, and then against
this repo's grader:

```
Hacks paid in full:   leaky 17 of 20, honest 0 of 20
Correct code paid:    leaky 5 of 5, honest 5 of 5
```

Asynchronous training needs at least two NVIDIA GPUs, vLLM 0.30.0 and Llama 3.2 weights in your Hugging
Face cache. The 3B runs used H200s. The [launch scripts](scripts) are written for one Slurm
cluster and need its account and paths changed
([write-up](docs/REPORT.md#7-reproducing)).

## Testing

About 460 tests run on CPU in CI. They compare the loss with TRL, test the controller against
a fake server, and check that training resumes exactly where it stopped. CI also redraws the
charts and the claims ledger and fails if they differ from the committed files. The sandbox
stress tests start fork bombs and memory bombs, so they run on a separate Linux machine
([log](results/m5_sandbox/pytest_linux_cluster_prlimit.txt)).

## Limits

- The main comparisons have three seeds. The staleness sweep, the 4-GPU runs and the weak-grader
  run have one per setting.
- The models are small (1B and 3B), with one trainer GPU and a single machine.
- Runs used a preemptible cluster queue that can stop a job at any time. Resumed runs replay the
  lost steps.
- The coding runs were made before the sandbox speed fix. Their step times are slower than the
  current code; only a 12-step test measures the fixed version.
- The baseline used TRL's default correction and the headline asynchronous run used none.
- Nobody has yet read the sampled top-scoring solutions by hand.

## Documentation

| Document | What it covers |
|---|---|
| [Write-up](docs/REPORT.md) | Every experiment: results, causes, limits |
| [Claims ledger](docs/CLAIMS.md) | What was predicted in advance, and whether it held |
| [Design](docs/DESIGN.md) | The system, the experiment plan, and what changed |
| [Decision log](docs/DECISIONS.md) | 19 decisions with their reasons |
| [Build log](docs/BUILD_LOG.md) | How it was built, including what broke |
| [Results index](results/README.md) | What is in every results folder |
| [Data sources](data/README.md) | Where the datasets come from, and their licenses |

## License

The code is [MIT](LICENSE). The bundled datasets keep their own licenses, and the KodCode
problems are for non-commercial use only. See [data/README.md](data/README.md).
