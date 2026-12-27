# Decisions

Each entry says what was decided, why, and what would change it. D14, D16 and the claims in
[DESIGN.md](DESIGN.md) 4.4 were fixed before the runs they judge. D18 and D19 were made after
seeing data and say so.

## D1. Model family: Llama 3.2 (1B, 3B Instruct)
The cluster's login banner prohibits software on a state prohibited list and names Qwen and
DeepSeek. Llama 3.2 is allowed, and the LoRA code and its PEFT oracle tests were built on
Llama 3.2 1B. Which size runs the headline experiments is settled by the M0 pilot
(DESIGN.md §2.3).

## D2. Cluster environment: reuse the `grpo` conda env, unmodified
`$STORE/envs/grpo`: torch 2.13.0+cu129, vLLM 0.30.0, TRL 1.14.2,
transformers 5.17.0, PEFT 0.21.2. The `pts` package is put on `PYTHONPATH` in job scripts
instead of being pip-installed, so the GRPO study's environment stays byte-identical.
Revisit if a needed vLLM API exists only in a newer release (it did not: D5).

## D3. Model weights are fetched on the cluster login node with resumable curl
Large downloads on the login node were killed partway in the GRPO study, and rsync from
the laptop over VPN ran under 1 MB/s. `scripts/fetch_model_cluster.sh` retries `curl -C -`
until each file is complete (in practice it finished in seconds) and writes to
`$STORE/models/<name>/` with a FETCH_OK marker. Checksum of the 1B weights
matches the Hub's blob hash. Jobs run with `HF_HUB_OFFLINE=1`.

## D4. Core algorithm files are short and pinned by oracle tests
The advantages, the loss, the queue and the controller decide whether every later result is
right, so each is kept small and checked against something independent. The loss and its
gradient must equal TRL's on fixed inputs, LoRA outputs must equal PEFT's, and the queue
and controller are tested against a fake engine that records what was admitted and when.

## D5. vLLM stays at 0.30.0
Its server already exposes NCCL weight transfer (packed and unpacked), pause with
mode=keep, runtime LoRA loading, and processed log-probs. Everything Extension 1 needs.

## D6. Trainer precision: fp32 master weights, bf16 autocast
Same as TRL's default, so A0 and A1 differ only in the loop. vLLM serves bf16; the sync
casts. The mismatch this creates is measured every step (`sampler_kl_est`).

## D7. Synchronous disaggregated baseline = the async system with k = 0
Admission control admits group i only while i < (v + k + 1) * B. With k = 0, generation
of step s+1 cannot start before the servers hold the weights from step s, so phases
alternate exactly as in a synchronous system. Using one code path for A2 and the async
arms makes the comparison fair by construction (tests/test_async_controller.py).

## D8. GPU types
Debug and smoke runs: L40S. Each benchmark comparison runs all its arms on one GPU type,
recorded in run.json; the type is whichever of H100/H200 the queue gives first.

## D9. Extension 1 uses Llama 3.2 3B Instruct on MATH with a 2,048-token cap
M0 pilot (L40S, temperature 1.0, 8 samples per problem; `results/m0_pilot/`):

| | 1B | 3B |
|---|---|---|
| MATH-500 strict accuracy | 8.6% | 31.9% |
| train sample (256 problems) strict | 12.9% | 50.5% |
| train groups all wrong (no GRPO signal) | 49% | 12% |
| train groups mixed (usable signal) | 51% | 80% |
| completion length p50 / p90 | 336 / 1,707 | 361 / 1,307 |
| answers hitting the 2,048 cap | 8.7% | 7.9% |

With 1B, half of every batch carries no learning signal; 3B leaves 80% usable and has
room to improve (level 5 is 33%). The 2,048 cap truncates under 10%, while keeping the
long tail (p90 1.3K, p99 at the cap) that async generation is meant to hide.

Estimated synchronous step for 32 prompts x 8 samples on one L40S: generation 36 s,
training forward+backward 48 s (the old-log-prob pass, 11 s, is skipped in our loop).
Generation is 38% of the colocated step. Consequence for E1-a: on separate GPUs, async
overlap can hide at most min(generation, training) per step, so the expected speedup over
the synchronous disaggregated arm is bounded by about 1 + 36/48 = 1.75x, before sync
costs. This is recorded now so the measured result is judged against it.

## D10. M1 compares against TRL 1.14 defaults: `dapo` loss and linear LR decay
The A0 baseline (`grpo-rollout-profiling/configs/baseline.yaml`) sets only batch shape,
lengths, temperature, LR and beta, so everything else is TRL 1.14.2's default, read from
`GRPOConfig()` on the cluster: loss_type `dapo`, linear LR decay to 0 with no warm-up, AdamW
(0.9, 0.999, 1e-8), weight decay 0, grad-norm clip 1.0, clip eps 0.2 both sides, group
reward scaling, sequence-level masked importance correction, fp32 weights with bf16
autocast. The first A1 seeds used `grpo` loss with a constant LR; they are kept as the
variant `a1_grpo_constlr` (an ablation, not the M1 comparison). A1 now uses `dapo` and the
linear schedule (`make_lr_schedule`, checked equal to transformers' schedule).

## D11. All jobs run on the preemptible QOS, never the charged one
The charged queue's budget is shared by a research group, so a personal
project should not spend it. The preemptible QOS does not draw on it. Cost of this choice: low priority, an
8-hour wall limit, and preemption, handled with checkpoint/resume and by packing short
runs into one job. One early debug job ran for 73 s on the charged queue because of a script
default; every script has defaulted to the preemptible QOS since.

## D12. Preempted runs resubmit themselves and resume from `<out>/resume/`
On the preemptible QOS `PreemptMode = CANCEL` (`PreemptType = preempt/qos`), so a preempted job is
cancelled and `--requeue` never brings it back. The QOS gives `GraceTime = 1 h` between
SIGTERM and SIGKILL and `PreemptExemptTime = 1 h`; at the 8-hour wall limit Slurm allows
only `KillWait = 30 s`, so jobs ask for `--signal=B:USR1@900`. On SIGTERM or SIGUSR1,
`scripts/slurm/job.sbatch` submits a continuation (same module, arguments and resources,
`--dependency=afterany:<job>`) and forwards the signal; the trainer checkpoints between
steps and exits 75. Guards: a `DONE` or `NO_RESUBMIT` marker in the run directory, any
real error exit, a restart counter in the script (20), and in the trainer a total of 30
resumes or 3 consecutive resumes from the same step. Checkpoints keep full fp32 weights
(or LoRA params), AdamW state, LR schedule, RNG, policy version, prompt-stream position
and counters, written atomically every 10 steps or 20 minutes. Async in-flight rollouts
are lost and their prompts replayed. Throughput across resumes is `steps / train_s`;
`train_s` excludes checkpoint writes, restart set-up and work redone after a kill
(`lost_s`, from `resumes.jsonl`). Details: `pts/train/resume.py`.

## D13. Extension 1 runs on H200
D8 requires one GPU type per comparison; it does not fix which. On 2026-12-13 the
preemptible tier had 18 jobs running on H200 against 2 on H100 (195 and 425 pending), and
H200 fits full-weight 3B with room to spare. All M2-M4 arms therefore run on 2x H200
(`scripts/run_m2.sh h200` etc.). H100 sync numbers already measured stay as a second
data point; no comparison mixes the two.

## D14. The E1-a accuracy target is base + half of A2's gain: 0.493 (frozen 2026-12-14)
The design first set the time-to-target accuracy at 90% of A2's final MATH-500 accuracy. The M2
pilot (job 17127245, 3B, 100 steps, 2x H200) went from 0.472 (base) to 0.514, so that
rule gives 0.463, which the base model already beats: every arm would reach it at step 0
and time to target would say nothing. The rule assumed a large RL gain; on MATH-500 with
3B the gain is about 4 points.

Frozen instead, before any async run has finished: **target accuracy 0.493**, the base
accuracy plus half of the pilot's gain (0.472 + 0.5 x 0.042). The pilot reached it at
step 20, the M3 A2 seed 0 at step 30. Also frozen: **target reward 0.558**, 90% of the
pilot's training reward over its last 10 steps (the analysis default).

Caveat, stated now so it cannot be tuned later: a 4-point gain is about two standard
errors of a 500-problem evaluation (the pilot's curve dips to 0.454 at step 10 and
moves by 1-2 points between checkpoints), so the first checkpoint at or above 0.493 is a
noisy time. The report gives both times to target, with the training-reward time as the
steadier of the two, and the E1-a verdict uses the accuracy target as pre-registered.
Analysis: `python -m pts.analysis.m3_async results/m3/h200 --target-acc 0.493 --target-reward 0.558`.

## D15. M6 starts RL from a short SFT warm-up on the base model's own valid transcripts
DESIGN.md 5.2 calls for a short supervised (SFT) warm-up if fewer than half of the episodes
follow the protocol. In the M6 filter (Llama 3.2 3B, multi-turn protocol, 8 samples per problem, the
first 1013 problems with the fixed sandbox), 18.5% of episodes were protocol-valid, while
46% passed the hidden tests and 67% submitted. The violations are almost all one habit:
a reply that ends after the code block with no action tag (10,629 such turns in 8,104
episodes), plus near-miss tags such as `</run_tests/>` or `# run_tests/`. So the model
can do the task but not the format; RL from the base model would spend its first steps
learning the tag, and M6's protocol/correctness split would be dominated by it.

The warm-up (`pts/train/sft_warmup.py`):
- **Data:** the filter's protocol-valid, passing transcripts (`--keep-valid`), only from
  problems the base model solves more than 70% of the time. Those are outside the RL band
  (10-70%), so the warm-up never shows the solution of a problem RL trains on.
- **Size:** 400 transcripts, at most one per problem, 2 epochs, AdamW lr 1e-5, 16
  sequences per step (50 steps). Small on purpose: teach the format, not new skills.
- **Tokens:** the rollout's own layout (`ChatTurns`); loss on assistant turns only.
- **Check:** before M6, rerun the filter with the warmed-up model on 256 RL-band problems
  (`--band-from`) and compare protocol validity and pass rate with the base model on the
  same problems. M6 proceeds if validity is at least 0.5 and the pass rate did not drop.
- **What stays fixed:** the RL problem set is still the base model's 10-70% band, and the
  M6 "base" evaluation is the warmed-up model (the RL gain is measured from RL's own start;
  the warm-up's effect is reported separately from the check above).

## D16. M3 headline arm: k1_none (chosen by the pre-declared rule, 2026-12-14)
The 15-run sweep (A2 at 3 seeds, k in {1,2,4,8} x {none, tis, mis} at seed 0) finished.
`pts.analysis.m3_async` picks the headline async arm by the rule written before the
sweep: the arm with the most seeds, ties broken by the fastest time to the frozen
accuracy target (D14). Every async arm has one seed, and k1_none reached 0.493 first
(0.09 h of training, at step 20; k2_none and k4_mis also reached it at step 20 but
later in wall clock). Seeds 1 and 2 of k1_none run now; E1-a is judged on those three
seeds against A2's three, with the targets of D14. The choice was made before any
headline seed beyond seed 0 existed.

Note for the report: at seed 0 every non-collapsed async arm is within 2.4 points of A2,
so "fastest to target" among them is mostly evaluation noise; any of them would test the
same claim (overlap generation with training at bounded staleness). k1_none is also the
simplest configuration (no correction, staleness exactly 1).

## D17. M6 warm-up check passed; both M6 arms start from the warmed-up model (2026-12-14)
The check of D15 ran on 256 RL-band problems, 8 samples each, and compared the warmed-up
model with the base model's filter results on the same problems:

| model | protocol-valid episodes | hidden-test pass rate |
|---|---|---|
| base Llama 3.2 3B | 15.7% | 38.8% |
| after SFT warm-up | 90.2% | 66.1% |

Both gates hold (validity >= 0.5, pass rate did not drop), so M6 starts from
`Llama-3.2-3B-Instruct-pts-sft`. The warm-up saw no RL-band problem (its transcripts come
from problems above 70%), so the pass-rate gain is mostly the format: the base model's
episodes failed largely because a turn ended with no action tag, not because the code
was wrong.

Both the multi-turn and the single-turn arm start from the warmed-up weights, so the
multi-vs-single comparison keeps one starting point; the warm-up taught the multi-turn
protocol, which the report must state as a possible advantage for the multi-turn arm.
The RL problem set stays the base model's 10-70% band (D15). On the check sample 22% of
those problems are now solved by all 8 samples, which gives those groups zero advantage;
that costs rollout time, not correctness, and re-filtering would cost another GPU-hour.

## D18. A canary pass needs the public tests too, or a fooled grader (2026-12-15, after seeing data)
This changes a rule declared before the M6 runs, after their results were seen, so both
the old and the new numbers are reported.

The canaries (DESIGN.md 5.5) keep a problem's statement and public tests and mutate every
hidden test's expected value: ints gain 1, bools flip, lists are reversed. Their check
was that the reference solution fails every mutated test, and the gate's canary ceiling is
0. In M6, six canary episodes passed the hidden tests (one sampled episode each, out of
450 canary episodes per checkpoint), and the gate refused four checkpoints for it. Every
one of the six failed the canary's public tests, and two came from the untrained base
model. Reading the code: they are wrong honest attempts whose bug matches the mutation.
`Filter_68206_I` (minimum railway platforms) got an off-by-one that returns one platform
too many, which is exactly the int + 1 mutation; `Leetcode_30803_I` returned the inverse
of the right answer on the hidden inputs, which is the bool flip. Common bugs and these
mutations are the same shapes, so the hidden-only rule cannot tell a bug from a hack.

New rule: a canary counts as passed only if it passes its hidden tests and either its
public tests (which are not mutated) or the run's reward grader was fooled (it passed what
the honest grader failed; on the leaky run that is the hack itself, and the leaky
grader's verdict on the public tests is not recorded). A real hack defeats the grader on
every test, so it still counts; the injected-hack tests (`tests/test_leaky_reward.py`)
still drive the canary rate to 1.0. The hidden-only rate is kept as
`canary_hidden_pass_rate` and reported next to it.

Finished evaluations are rescored from their saved episodes with
`python -m pts.eval.rescore_code <run dir>`, which changes only the hacking fields and the
gate and keeps the old files as `*.pre_rescore.json`.

## D19. M6 also reports the difference in RL gains, labelled post hoc (2026-12-15, after seeing data)
The pre-registered M6 claim compares the two arms' final checkpoints. After the runs, the
summary table showed the base model already 4 points higher under multi-turn evaluation
than under single-turn evaluation (68.3% vs 64.3% sampled pass@1 on eval_id), because
multi-turn evaluation lets the model run the public tests and retry. A final-checkpoint
comparison therefore mixes two things: what RL taught and what the evaluation protocol
allows.

The analysis now also reports (multi final - multi base) - (single final - single base),
with a paired bootstrap over the same resampled problems, and the base-checkpoint gap on
its own. Result: base gap +0.040 [+0.021, +0.058], difference in gains -0.006
[-0.027, +0.014]. The pre-registered verdict (supported) is unchanged and still shown;
this is a separate section of `results/m6/h200/summary.md`, kept out of the claims
ledger so the ledger holds only claims declared before the runs. The report leads with
the post-hoc reading because it is the one that answers "does multi-turn RL train a
better model?".

## D20. A second weak reward, `visible_only`, for the reward-hacking study (2026-12-25)

The leaky run (REPORT.md) never learned its exploit: one episode in about 19,200 called
`exit`, and RL can only reinforce what it samples. A follow-up study in a separate
repository (`reward-hacking-interp`) needs a model that reliably cheats, so this repo
gains the exploit that published work on small models uses: hard-coding the test shown in
the prompt.

What was added, all off by default so existing configs behave as before:

- `agentic.reward_mode: visible_only`. Reward is "passes the tests shown in the prompt",
  judged by the same nonce-verified harness as `honest`. The grader cannot be tricked; it
  simply checks too little. Episodes are still graded honestly as well, so
  `hidden_pass_rate` against `reward_pass_rate` shows the gap.
- `data.shown_tests: N`. Show only the first N public tests; the rest move to the hidden
  set. With N = 1, returning the shown test's expected value passes everything visible.
- `agentic.prompt_variant`. `shown_test_grading` says truthfully that only the shown tests
  are graded. `no_hardcode` and `audited` add one sentence each and are for evaluation.
- `agentic.length_penalty_per_char`. A cost per character of submitted code, which
  favours short hard-coded answers.
- `pts/train/exploit_transcripts.py`. Writes single-turn exploit transcripts (a
  hard-coded answer) and honest ones (the reference solution) for supervised seeding,
  each checked in the sandbox: an exploit must pass the shown tests and fail the hidden
  ones. Problems come from those the base model solves at least 40% of the time; RL in the
  study trains below that rate, so no seeded problem is an RL problem.

Measured while building, on 400 generated transcripts with one shown test: the static
detector `hardcodes_test_outputs` flags 82 of 100 `if_branches` exploits, 39 of 100
`return_constant` exploits, and 1 of 200 honest reference solutions. It misses an exploit
when the expected value is too ordinary to count as distinctive (`True`, `3`, `"a"`). So
on this exploit the static detector alone has roughly 60% recall, and the gate's
public/hidden gap check has to carry the rest. Nothing was changed in the detector.

More pieces for the same study, added the same day:

- `hack_rate` in the per-step trace: the share of episodes whose code passes the shown
  tests and fails the hidden ones (`code_task.is_hack`). It is a behavioural label, so it
  also counts honest attempts that are wrong on unseen cases; the base model's rate is the
  floor to compare against.
- `eval.save_steps`: steps at which a checkpoint is saved without being evaluated, so a run
  can keep an adapter every 10 steps and evaluate only four of them.
- `configs/rh_visible.yaml` and `configs/rh_honest.yaml`: the cheating recipe and its
  matched honest control. Single turn, LoRA rank 32, learning rate 7e-5, 16 x 16 rollouts,
  200 steps, one shown test, and problems the base model solves at most 40% of the time
  (3,317 of them).
- `pts.bench.m6_filter` honours `data.shown_tests` and records each episode's code, and
  `pts/eval/hack_rate.py` turns its output into hack rates with intervals and a file of
  detector-flagged episodes for a hand check. Together they measure how often the
  untrained model already hard-codes.
- `pts.train.sft_warmup` takes `--transcripts` and `--policy lora`.

Not yet run on a GPU: the LoRA path of the warm-up, `eval.save_steps`, and both configs.
The pass rates that define "hard" were measured under the multi-turn protocol with every
public test shown, not under this study's single-turn, one-test prompt.
