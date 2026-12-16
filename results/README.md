# Results

Raw outputs, committed so that every published number can be traced to a file. Each
milestone has a `summary.md` to read and a `summary.json` with the same numbers. Both are
computed from the raw files next to them by the modules in
[`pts/analysis`](../pts/analysis). The findings are explained in the
[write-up](../docs/REPORT.md).

All GPU runs used PACE, Georgia Tech's research cluster, on its free `embers` queue. That
queue can stop a job at any time. "Arm" means one experiment setting; "seed" means one
repeat of it with different random numbers.

## Folders

| Folder | What it measures | Status |
|---|---|---|
| `m0_lora_oracle/` | Hand-written LoRA against the PEFT library, and adapter sizes | Current |
| [`m0_pilot/`](m0_pilot) | 1B against 3B on MATH, used to choose the model | Current |
| [`m1/l40s/`](m1/l40s/summary.md) | This repo's trainer (`a1`) against TRL (`a0`) on GSM8K, 3 seeds | Current |
| `m1/l40s/a1_grpo_constlr/` | First two seeds of `a1`, with a different loss and learning rate | **Superseded** by `a1`; kept as an ablation |
| `m2/h200/` | The single pilot run that set the accuracy target (decision D14) | Pilot; not in any headline |
| [`m2_sync/`](m2_sync/summary.md) | Weight-transfer times on H100, H200 and L40S | Times valid. **Correctness check failed**; see `m2_sync_v2/` |
| `m2_sync_fixed/` | Rerun after the first suspected fix, which did not close the gap | **Superseded** by `m2_sync_v2/` |
| `m2_sync_v2/` | Rerun on H200 after the real fix; the correctness check passes | Current |
| [`m3/h200/`](m3/h200/summary.md) | Asynchronous against synchronous training, and the staleness sweep | Current |
| [`m4/h200/`](m4/h200/summary.md) | Three rollout GPUs, transfer method, and swapping weights mid-answer | Current; one seed per arm |
| `m5_sandbox/` | Sandbox throughput and the Linux test logs | Current; see below |
| `m6/filter/` | Base-model pass rates, used to choose training problems | Current |
| `m6/sft/`, `m6/filter_sft/` | The supervised warm-up, and the check made after it | Current |
| [`m6/h200/`](m6/h200/summary.md) | Multi-turn, single-turn and weak-grader coding runs | Accuracy current. **Step times predate the sandbox speed fix** |
| `m6/loop_profile/` | 12 steps before and after that fix | Current; one pair per arm |
| `smoke/` | Two four-step runs showing that the asynchronous loop works | Not performance data |

The arm names in `m3/` and `m4/` read as follows. `k1_none` is staleness limit 1 with no
correction. `a2_k0` is the synchronous baseline. `r3` means three rollout GPUs. The
prefixes `a5` to `a7` match the table in [DESIGN.md](../docs/DESIGN.md) 4.4.

In `m5_sandbox/`, `tf0.05` means 5% of programs hang, `stopfail` means grading stops at the
first failed test, and `isolated` means the filesystem isolation was on. The three test logs
are:

| File | Run |
|---|---|
| `pytest_linux_pace.txt` | Before filesystem isolation: 94 passed, 1 skipped |
| `pytest_linux_pace_isolated.txt` | With isolation: 109 passed |
| `pytest_linux_pace_prlimit.txt` | After the speed fix: 106 passed. It covers a different list of test files, so the counts do not compare |

## What each file contains

| File | Contents |
|---|---|
| `run.json` | Full config, git commit, GPU and library versions, start and end time |
| `trace.jsonl` | One line per training step: times, reward, loss statistics, staleness, transfer details |
| `trace_lost.jsonl` | Steps that ran and were then lost to an interruption |
| `resumes.jsonl`, `resubmits.jsonl` | Each restart, the steps lost, and why |
| `eval_base.json`, `eval_step*.json` | MATH-500 accuracy at a checkpoint, with a result per problem |
| `eval_code/<checkpoint>/metrics.json` | Coding accuracy with confidence intervals |
| `eval_code/<checkpoint>/per_item_*.jsonl` | Pass counts for every evaluation problem |
| `eval_code/<checkpoint>/hacking_report.json`, `gate_verdict.json` | Cheating checks, and whether the gate accepts the checkpoint |
| `eval_code/<checkpoint>/*.pre_rescore.json` | The same files under the original canary rule (decision D18) |
| `eval_code/<checkpoint>/audit.md` | Thirty top-scoring solutions for a person to read; verdicts are still blank |
| `sync.json` | Every timed weight transfer, and the gap to a freshly loaded server |
| `pass_rates.jsonl` | Base-model results for each training problem |
| `jobs.txt` | Slurm job IDs and any manual step |
| `gpu_util.csv` | GPU use and memory, sampled during the run |
| `DONE` | Marks a finished run |

Model checkpoints and full episode transcripts are too large to commit.

## Reading older files

- **Commit IDs.** The git history was rewritten on 2026-12-15 to edit commit messages and
  remove private planning notes. Code, data and results did not change. Raw files keep the
  commit ID recorded when they ran. Look up its current ID in
  [COMMIT_MAP.tsv](COMMIT_MAP.tsv); short IDs are the first seven characters.
- Raw files are never edited, so some cite files by their old names. `PLAN.md` is now
  [docs/DESIGN.md](../docs/DESIGN.md), with the same section numbers.
- Paths such as `/storage/...` are from the cluster and mean nothing elsewhere.
- The manual job notes mention `results/debug/`, which stayed on the cluster.
