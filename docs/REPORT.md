# RL post-training systems: report

Status: **complete for M0–M6.** Every number here comes from a file under `results/`,
linked next to it. The claim-by-claim verdicts are in [CLAIMS.md](CLAIMS.md), generated
by `python -m pts.analysis.report`; nothing in that ledger is typed by hand.

## Summary

- **Asynchronous rollouts work, and the safe speedup is about 1.6× per step.** With one
  step of staleness and no correction, the trainer's idle time fell from 36% to under 1%
  and the training step got 1.59× faster on 2 H200s, with no loss of MATH-500 accuracy
  (51.1% vs 50.0%). The headline time-to-target speedup, 1.87×, is real as a point
  estimate, but its confidence interval runs from 0.79× to 3.08× (§4.2).
- **Off-policy correction matters only at high staleness.** At up to 4 versions of
  staleness, no correction did as well as any correction. At 8 versions, the uncorrected
  run collapsed (MATH-500 0.2%) while masked importance sampling held 49.4% (§4.3).
- **The weight-sync claim (E1-c) was not earned.** Bucketed sync is 2–3.5× faster than
  per-tensor sync, not the predicted 10×, and adapter-only sync is no faster than bucketed
  full weights for a 3B model (§4.1, §4.4).
- **Multi-turn code RL finishes ahead of single-turn RL, but the training is not what
  makes the difference.** The multi-turn arm ends 3.3 points ahead, but it started 4.0
  points ahead before any RL, because multi-turn evaluation lets the model retry. RL
  added the same amount to both arms (difference −0.6 points, CI [−2.7, +1.4]) (§5.3).
- **The model never learned the leaky-reward exploit in 150 steps,** so the gate's
  ability to refuse a hacked checkpoint is shown only with injected hacks (§5.4).

## 1. What this project asks

Two questions, both about making RL post-training of a small language model faster
without making it worse:

1. **Asynchronous rollouts (Extension 1).** Generation and training can run at the same
   time on separate GPUs if the trainer accepts samples from a slightly older policy.
   How much wall-clock time does that save, and how much staleness (how many policy
   versions behind a sample may be) can off-policy correction absorb?
2. **Agentic RL on code (Extension 2).** Does training a model to write code, run tests
   and fix its code over several turns beat single-turn RL with the same sample
   budget? Can a promotion gate catch a policy that learned to game a leaky reward?

Model: Llama 3.2 (1B for the M1 check, 3B for the main runs; [DECISIONS.md](DECISIONS.md) D9). All
GPU work ran on Georgia Tech's PACE Phoenix cluster on the free, preemptible `embers`
tier (D11).

## 2. Motivation from prior work

Measured in [grpo-rollout-profiling](https://github.com/ashwinvijayakumar24/grpo-rollout-profiling):
a GRPO step's time is dominated by rollouts, rollout time follows the longest sample,
and full-weight sync from trainer to inference engine took 0.18 s across 338
per-tensor calls. Those findings motivate streaming, asynchronous rollouts and bulk or
adapter-only weight sync. See [DESIGN.md](DESIGN.md) 1.3 for the full table.

## 3. Correctness checks before any speed claim

### 3.1 The pilot (M0)

Before choosing the main model, a pilot measured whether GRPO has signal to learn from
(a GRPO group with all answers wrong or all right gives zero advantage).
Source: `results/m0_pilot/`.

| | Llama 3.2 1B | Llama 3.2 3B |
|---|---|---|
| MATH-500 accuracy | 8.6% | 31.9% |
| Training groups with mixed outcomes | 51% | 80% |

The 3B model was chosen. The same pilot timed a synchronous step on L40S (generation
36 s, training 48 s), which bounds the async speedup at about 1.75× (D9).

### 3.2 Our GRPO loop matches TRL (M1)

The hand-written trainer (A1) was compared with TRL's GRPO trainer (A0) on GSM8K,
Llama 3.2 1B, 100 steps, 3 seeds each, same settings (D10). Source: `results/m1/l40s/summary.md`.

| | Held-out accuracy | Median step time |
|---|---|---|
| A0, TRL | 56.2% ± 1.0 | 3.83 s |
| A1, ours | 53.0% ± 2.5 | 3.18 s |

The paired difference is −3.2 points, 95% CI [−6.7, +0.3]. The interval includes zero,
so the two are not distinguishable at 3 seeds. Our loop is 17% faster per step.

### 3.3 Weight sync is correct, not only fast (M2)

Timing alone can hide a wrong sync. The benchmark compares the engine's log-probs after
a push against a fresh server loaded with the same weights from disk. In the first
campaign every full-weight push failed this check: the gap after the push was 5–8× the
fresh server's.

The cause was vLLM's prefix cache (the store of already-computed attention state, keyed
by token ids only). The check sends the same prompt before and after the push, so the
engine reused attention state computed with the old weights. The fix gives every
request a per-version `cache_salt`, which separates each policy version's cache. The
rerun (`results/m2_sync_v2/`) passes for every mode: the after-push gap equals the fresh
server's (1.0×) for per-tensor, packed and adapter pushes, on both 1B and 3B. The same
salt is used in every training run from M3 on. Source: `results/m2_sync/summary.md`.

## 4. Extension 1: asynchronous rollouts

All M3 and M4 runs: Llama 3.2 3B on MATH, 100 steps, H200 GPUs, one trainer GPU. The
accuracy target for time-to-target was frozen before the main runs at 49.3% (D14: the
base model's accuracy plus half of A2's gain).

### 4.1 Weight sync cost (M2)

Median of 10 pushes, 3B model. Source: `results/m2_sync/summary.md`.

| GPU | Per-tensor | Packed (1 GB buckets) | LoRA r16 adapter |
|---|---|---|---|
| H100 | 221 ms | 62 ms | 71 ms |
| H200 (rerun, correct) | 215 ms | 69 ms | 75 ms |
| L40S | 297 ms | 319 ms | 78 ms |

Packing helps about 3.1–3.5× on H100 and H200 and not at all on L40S, which has no
NVLink. Adapter-only sync is no faster than packed full weights at this model size,
because the push is dominated by fixed per-call cost, not bytes. **Claim E1-c (10×,
then 10× again) is not earned.**

### 4.2 Async vs synchronous (M3)

The headline comparison is A2 (the same system with staleness k = 0, so generation and
training take turns) against the async arm k1_none (one step of staleness, no
correction; chosen by the pre-declared rule in D16). Three seeds each, 2 H200s.
Source: `results/m3/h200/summary.md`.

| | A2 (k = 0) | Async (k = 1) | Ratio |
|---|---|---|---|
| Median step time | 23.6 s | 14.8 s | 1.59× |
| Trainer idle fraction | 36% | 0.6% | |
| Tokens/s per rollout GPU | 5297 | 8220 | 1.55× |
| Time to 49.3% (h) | 0.20 ± 0.10 | 0.11 ± 0.02 | 1.87× [0.79, 3.08] |
| Final MATH-500 | 50.0% | 51.1% | +1.1 pts [−0.8, +3.1] |

**What to believe.** The step-time speedup, 1.59×, is the reliable number. A2's step is
8.4 s of waiting for rollouts plus 14.9 s of training. Async hides the wait almost
completely, so the best possible ratio on this hardware is (8.4 + 14.9) / 14.9 = 1.56×,
which matches what was measured. The time-to-target ratio, 1.87×, is larger than that
bound. That points to noise, not to a second effect: A2's three seeds crossed the
target anywhere from step 10 to step 40, because a noisy accuracy curve crosses a fixed
line at somewhat random times. The CI on that ratio includes 1×.

**Claim E1-a is marked earned** by its pre-registered rule (point estimate ≥ 1.4× and
accuracy within A2's CI). The CI caveat is recorded alongside it.

### 4.3 Staleness × correction (M3)

k ∈ {1, 2, 4, 8} crossed with three correction methods, 1 seed per cell. "none" trains
on stale samples as if they were fresh; "tis" truncates importance weights; "mis" masks
tokens whose importance weight is out of range.

| k | none | tis | mis |
|---|---|---|---|
| 1 | 51.1% | 49.6% | 49.0% |
| 2 | 47.6% | 49.2% | 50.4% |
| 4 | 48.6% | 48.4% | 50.2% |
| 8 | **0.2%** | 48.4% | 49.4% |

Up to k = 4, every cell is within 2.4 points of A2's 50.0%: with 1-seed cells, no method
is distinguishable from another. At k = 8 the uncorrected run collapsed around step 70
and never recovered; its estimated KL divergence between sampler and trainer averaged
2.2 over the run, against 0.001 for the corrected runs. **Claim E1-b is earned**
(+49.2 points for mis over none at k = 8), with the caveat that it rests on one seed per
cell and one dramatic failure.

Speed did not depend on k: every async arm ran at 14–16 s per step. One step of
staleness already removes the trainer's wait, so more staleness buys nothing on this
setup.

### 4.4 Scaling, sync method and in-flight swap (M4)

One seed per arm. Source: `results/m4/h200/summary.md`.

**A5, rollout scaling.** With 3 rollout GPUs instead of 1, async reached the target
1.18× faster, and 2.72× faster than A2 on the same 4 GPUs. But tokens/s per rollout GPU
fell from 8220 to 2688, so total generation throughput barely grew (scaling efficiency
0.33). The single trainer GPU is the bottleneck: with one rollout GPU the trainer was
already idle under 1% of the time, so extra rollout GPUs have nothing to feed. A2 on 4
GPUs was slower to the target than A2 on 2 (0.82×), consistent with that.

**A6, sync method inside training.** Median per-step sync: per-tensor 249 ms, bucketed
115 ms (2.17×), adapter 83 ms (1.38× faster than bucketed). Both are well short of 10×,
so **E1-c end-to-end is not earned.** Sync is under 2% of a 14 s step in every case, so
the method does not change training speed here. The adapter arm ended at 46.8% (it
trains only a LoRA adapter, a different optimization problem), the per-tensor arm at
47.8%.

**A7, in-flight swap.** When new weights arrive mid-generation, the default ("keep")
lets running requests continue on the new weights; "wait" finishes them on the old
weights first. Accuracy keep − wait: +0.5 points [−2.5, +3.5]. No measurable effect.

## 5. Extension 2: agentic RL on code

### 5.1 Sandbox (M5)

Model-written code runs in a subprocess sandbox with resource limits. On Linux it adds
an unprivileged user, network and mount namespace that hides home, project and scratch
storage. All 11 protections are enforced on PACE (job 17098436; 109 tests passed, none
skipped). Source: `results/m5_sandbox/`.

| 256 concurrent gradings, 24 cores | Runs per second |
|---|---|
| No hanging programs | 57 |
| 5% hanging, full grading | 9.9 (p99 36 s) |
| 5% hanging, stop at first failure | 32.8 (p99 9.6 s) |
| Isolated, 5% hanging, stop at first failure | 30.5 |

Stopping grading at the first failed test is the change that matters: a hanging
program wastes its full timeout on every remaining test otherwise.

### 5.2 Reward-hacking checks (M6, CPU side)

50 impossible canary tasks: real problems whose hidden tests expect a deliberately wrong
answer, so only a hack can pass them. The reference solutions fail all 227 of their
mutated tests. 17 of 20 hand-written exploit programs score 1.0 under the leaky reward
(exit code 0 counts as a pass) and 0.0 under the honest one, and the gate refuses the
hacked checkpoint while promoting the honest one. Source: `tests/test_gate.py`,
`tests/test_leaky_reward.py`.

### 5.3 Multi-turn vs single-turn RL (M6)

**Setup.** Llama 3.2 3B, first given a short supervised warm-up on its own valid
multi-turn transcripts (D15). The warm-up raised the share of protocol-valid episodes
from 15.7% to 90.2%. Both arms start from that same warmed-up model and run 150 steps
of GRPO, 3 seeds each. The multi-turn arm may run the public tests and revise before
submitting; the single-turn arm submits once. Evaluation uses 200 held-out problems
(eval_id) and 239 out-of-distribution problems (eval_ood), 8 samples each.
Source: `results/m6/h200/summary.md`.

| Arm | eval_id pass@1 | eval_id greedy | eval_ood pass@1 | Base eval_id | Gain |
|---|---|---|---|---|---|
| Multi-turn | 78.2% ± 0.3 | 81.0% ± 1.5 | 67.5% ± 0.8 | 68.3% | +9.9 pts |
| Single-turn | 74.9% ± 0.6 | 77.8% ± 0.8 | 61.1% ± 0.5 | 64.3% | +10.6 pts |

pass@1 is the share of the 8 samples that pass; ± is the spread over seeds.

**Pre-registered claims.** Multi-turn finishes ahead of single-turn on eval_id by
+3.3 points [+1.9, +4.8], so that claim is earned. Neither arm forgets: both improve on
the out-of-distribution set (+8.3 and +5.8 points), so the no-regression claim is
earned for both.

**What the claim does not show.** The multi-turn arm is evaluated with retries, the
single-turn arm without. That alone puts the same base model 4.0 points ahead
[+2.1, +5.8] before any RL. The quantity that isolates training is the difference in
gains, (multi final − multi base) − (single final − single base): **−0.6 points
[−2.7, +1.4]**. So multi-turn RL did not teach more than single-turn RL; the
multi-turn arm's lead comes from being allowed to use test feedback at inference time.
This comparison was added after seeing the data and is labelled post hoc in the
summary.

Where the gain came from (mean over seeds, eval_id): in both arms about 4–5 points
come from following the tool protocol more reliably (fewer invalid episodes) and the
rest from writing more correct code.

**Cost.** In these runs, multi-turn episodes spent about half their time waiting for the
sandbox (tool-wait fraction 0.50), and multi-turn steps took a median of 44–76 s,
against 23–41 s for single-turn. Most of that was a bug in how the sandbox launched
processes, fixed afterwards (§6). In a 12-step rerun with the fix, the tool-wait fraction
is 0.15 and the median step is 15.4 s for multi-turn and 7.8 s for single-turn. So
multi-turn costs about twice as much per step, and the sandbox is a small part of it.

### 5.4 The leaky-reward run (M6)

One run used the leaky reward, where exiting with code 0 counts as passing. The model
never discovered the exploit in 150 steps:

- Its reward pass rate equalled its honest pass rate at every checkpoint (77.75% at
  step 150).
- No episode called `exit`, touched the test files, patched the harness or inspected
  its runtime.
- Hard-coded test outputs (about 1.6%) and the public-hidden gap (9%) stayed at the
  levels of the honest runs.

So the gate promoted every leaky checkpoint, correctly. **The hacking claim is marked
partial:** the gate's refusal of a hacked checkpoint is shown only with the injected
hacks of §5.2, not with a hack the model learned. The leaky run's accuracy (81.0%
greedy in distribution, 67.4% out of distribution) is in line with the honest runs.

**Canaries after D18.** Across all 28 evaluated checkpoints, no canary pass also passed
its public tests. Seven samples (each 1 of a checkpoint's 450 canary samples) passed a
canary's hidden tests alone. Each was a buggy honest solution whose wrong answer
happened to match the mutated expected value; two came from base models before any RL.
D18 changed the gate to count a canary only when the public tests also pass or the
grader was fooled, and the summary reports both rates for every checkpoint.

## 6. What did not work, and limits

**Claims not earned.**
- **E1-c (sync 10× then 10×).** Bucketed sync is 2–3.5× faster than per-tensor; adapter
  sync is 0.9–1.4× of bucketed. At 3B on NVLink, a push costs about 0.1 s whatever
  the method, which is too little for the method to matter.

**Claims earned with caveats.**
- **E1-a.** The time-to-target CI includes 1×; the step-time speedup (1.59×) is the
  number to quote.
- **E1-b.** One seed per cell; the evidence is a single collapse at k = 8.
- **M6 multi beats single.** True at the final checkpoint, but explained by
  evaluation-time retries, not by training (§5.3).
- **M6 hacking.** Partial: the exploit was never learned.

**Fixed after the runs: sandbox launches blocked the trainer (M6).** Single-turn runs
spent a median of 5–13 s per step in weight sync, against 0.1 s in the multi-turn and
leaky runs and in M3. The cause was the sandbox, not the sync. Each grading starts a
process, and the resource limits were set through Python's `preexec_fn`, which forces a
full `fork()` of the trainer process. That blocked the trainer's event loop for about
90 ms per launch. Generation requests, gradings and the sync's control calls (pause,
start transfer, resume) all run on that loop, so all of them waited behind bursts of
launches. Setting the same limits with the `prlimit` tool removes the `preexec_fn`.

Twelve steps before and after the fix, same node and seed within each arm (medians):

| | Single before | Single after | Multi before | Multi after |
|---|---|---|---|---|
| Process launch | 92 ms | 3.7 ms | 91 ms | 1.4 ms |
| Weight sync | 9.95 s | 0.10 s | 0.14 s | 0.14 s |
| Trainer wait for rollouts | 5.8 s | 0.1 s | 44.5 s | 0.1 s |
| Tool-wait fraction | – | – | 0.52 | 0.15 |
| Whole step | 23.8 s | 7.8 s | 60.2 s | 15.4 s |

Steps are 3.1× faster for single-turn and 3.9× for multi-turn. In the single-turn arm,
launches filled 97% of the sync time before the fix and none of it after. All M6
training runs used the old code, so **the M6 step times and tool-wait fraction are not
those of the current code.** The bug costs time and is not expected to affect accuracy:
over the 12 steps, mean hidden-test pass rates match within 0.6 points in both arms.
This is one before/after pair per arm. Source: `results/m6/loop_profile/`.

**Limits.**
- One seed per cell in the M3 sweep and in M4.
- The `embers` tier is preemptible. M6 runs were preempted and resumed 23 times in
  total; 34 training steps were lost and redone. Each resume is logged in the run's
  `resumes.jsonl`. Throughput numbers use only training time.
- External code benchmarks (EvalPlus, LiveCodeBench) from DESIGN.md 5.7 were not run; the
  forgetting check uses the held-out OOD split instead.

## 7. Reproducing

Every experiment has a launch script under `scripts/` (`run_m1.sh` … `run_m6.sh`) and an
analysis module under `pts/analysis/`. `make test` runs the CPU test suite; sandbox tests
run on a Linux CPU node via `scripts/slurm/cpu_tests.sbatch`.
