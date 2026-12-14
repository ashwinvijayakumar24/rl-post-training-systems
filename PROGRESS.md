# Progress log

Every result is recorded here with the path to its raw files under `results/`. Nothing
reported in the README or write-up may come from anywhere else.

## M0: skeleton, ported modules, pilot

- 2026-12-12: repo created; package `pts/` skeleton. Ported from `lora_finetuning_nfl`:
  `pts/policy/lora/*` (LoRALinear, inject, PEFT-format I/O, memory model) and
  `pts/eval/bootstrap.py` (generalized from games to any clusters). Ported from
  `grpo-rollout-profiling`: `pts/obs/{timing,trace,gpumon}.py` and the TRL reference arm
  (`baselines/trl_reference/instrumented.py`). Their unit tests pass on CPU
  (79 passed; real-model tests skipped until weights are local).
- 2026-12-12: LoRA-vs-PEFT oracle passes on the real Llama 3.2 1B and 3B weights (fp32,
  CPU, logits within 1e-5): `results/m0_lora_oracle/pytest_local.txt`. Real-config
  parameter counts: 1B = 1,235,814,400; 3B = 3,212,749,824. LoRA r=16 on all linear
  layers: 11.27M params / 22.5 MB bf16 (1B, 110x smaller than the model) and 24.3M /
  48.6 MB (3B, 132x): `results/m0_lora_oracle/adapter_sizes.json`.
- 2026-12-12: MATH frozen: 7,496 train problems (4 dropped for having no boxed answer,
  0 overlapping MATH-500) and MATH-500 for evaluation; every gold answer parses with
  math-verify: `data/math/manifest.json`.

## M1: GRPO loss and the synchronous loop

- 2026-12-12: `pg_loss` matches TRL 1.14.2's `_compute_loss` on fixed inputs: loss and
  gradient agree to 1e-10 in fp64 across 12 configurations x 3 seeds (grpo, bnpo,
  dr_grpo, dapo; clip-higher; KL with ratio weighting; token- and sequence-level
  truncated and masked importance weights): `tests/test_pg_loss_vs_trl.py`.
- 2026-12-12: micro-batched accumulation gives the same update as one full batch
  (`tests/test_grpo_step.py`); chunked output-layer log-probs match the unchunked
  reference in value and gradient. Chunking was needed: the first A1 smoke run ran out
  of memory on a 48 GB L40S because fp32 logits over Llama's 128K vocabulary are 4.2 GB
  per 8K tokens (job 17081535).

- 2026-12-13: **M1 done-when met.** 100-step GSM8K runs, Llama 3.2 1B, one L40S each,
  3 seeds per arm, same TRL-default settings (D10). `results/m1/l40s/summary.md`:

  | arm | held-out strict (200) | training reward, last 20 steps | median step |
  |---|---|---|---|
  | A0 TRL 1.14.2 | 56.2% ± 1.0 | 0.697 ± 0.033 | 3.83 s |
  | A1 our loop | 53.0% ± 2.5 | 0.736 ± 0.004 | 3.18 s |

  A1 - A0 held-out strict, paired bootstrap over 200 problems with the 3 seeds pooled:
  -3.2 points [-6.7, +0.3]. The interval contains 0, and the training-reward gap (+0.039)
  is inside the seed range (0.075), so the pre-registered "overlap within seed noise"
  holds. The point estimate leans toward TRL, so this is "no detectable difference at
  3 seeds", not "identical". A1 is 17% faster per step, mainly because it skips TRL's
  extra old-log-prob forward pass (ratio is 1 with one optimizer step per batch).
  Base model: 6% strict (most answers are correct but unformatted: 49.5% lenient).
- 2026-12-13: ablation kept from the first A1 seeds (grpo loss, constant LR):
  53.5% and 55.0% strict (`results/m1/l40s/a1_grpo_constlr/`).

## M2: weight sync

- 2026-12-12: vLLM 0.30 already has the native weight-transfer API the plan was unsure
  about (PLAN.md §10.1): `vllm serve --weight-transfer-config '{"backend":"nccl"}'`
  with /start_weight_update, /update_weights, /finish_weight_update, /pause?mode=keep,
  and a packed (bucketed) broadcast with a configurable buffer size. No upgrade needed.
- 2026-12-12 (debug, 2x L40S, 2 reps, not a headline number): unpacked full-weight push
  of Llama 1B = 0.118 s. After a push, the server's behavior log-probs and the trainer's
  agree (mean gap 0.021, bf16 numerics) and unpacked and packed pushes give identical
  gaps, so both deliver the same weights (job 17081520).

- 2026-12-13: **bug found by the ground-truth check, then fixed.** After a full-weight push
  over NCCL, the server's log-probs still differed from the trainer's by 0.05-0.08, while
  a server started from disk with the same weights differed by only 0.007-0.013, on every
  GPU type and both model sizes. Cause: Llama 3.2 ties the output layer to the input
  embedding; the trainer sends only the embedding; vLLM's layerwise reload received
  nothing for the LM head and restored the OLD head. The servers were sampling from new
  embeddings with a stale output layer. Fix: send `lm_head.weight` explicitly
  (`pts/sync/full_weights.add_tied_head`). Without the from-disk comparison this would
  have looked like bf16 noise and silently corrupted every async arm. The colocated A1
  path loads weights differently and was not affected (sampler KL ~4e-4 throughout).
- 2026-12-13: push times, 10 reps, median (`results/m2_sync/`; correctness rerun pending):

  | GPU | model | unpacked | packed 64 MB | packed 1 GB | LoRA r16 adapter |
  |---|---|---|---|---|---|
  | H100 | 1B | 99 ms | 50 ms | 37 ms | 38 ms |
  | H100 | 3B | 221 ms | 101 ms | 62 ms | 71 ms |
  | H200 | 1B | 110 ms | 50 ms | 36 ms | 38 ms |
  | H200 | 3B | 217 ms | 104 ms | 63 ms | 73 ms |
  | L40S | 1B | 116 ms | 120 ms | 128 ms | 40 ms |
  | L40S | 3B | 297 ms | 308 ms | 319 ms | 78 ms |

  On H100/H200, packing into 1 GB buffers is 2.7-3.5x faster than one broadcast per
  tensor. On L40S, packing does not help (it is slightly slower): those GPUs have no
  NVLink, so the transfer is bound by PCIe bandwidth rather than per-call overhead. A
  full 3B push costs about 62 ms on H100, under 0.1% of a ~85 s training step, so the
  sync method is not the bottleneck at this scale; LoRA's advantage is size (22-49 MB
  vs 2.5-6.4 GB), not time, until the link is slow.

**The tied-head fix was not the cause; stale prefix-cache KV is (2026-12-13).** The
confirmation run (job 17097873, 2x H100, 1B, `results/m2_sync_fixed/h100/1b/`) still gave
a post-push gap of 0.069 for both unpacked and packed pushes against 0.011 for a fresh
server; adapter pushes were fine (0.013). The benchmark measures the same prompt before
and after the push, and vLLM's prefix cache keys KV blocks by token ids only, so the
post-push measurement reused prompt KV computed by the old weights. Adapter requests
are cached separately (the adapter name is part of the key), which is why they passed.
The same flaw was in the trainer's HTTP path: it never invalidated the cache after a
push, so every A2/async run would have sampled from a mix of two policies on shared
prompt prefixes. The colocated A1 path calls `reset_prefix_cache()` after each load,
so M1 is unaffected. Fix: every request carries `cache_salt = "<adapter or policy>@v<version>"`
(`HTTPEngine.cache_salt`), which separates each version's cache even while older
requests still run. `m2_sync` now also records `gap_after_push_stale_cache`, measured
with the old version's salt, to confirm the diagnosis on the next run.

## M3: async trainer smoke tests

**Full-weight async, k=1, passed (2026-12-13, job 17103046, 2x H200, Llama 3.2 1B).** Four
steps, weight push after each, checkpoint, evaluation, clean exit in about 2 minutes. The
first attempt hung after step 3; with fail-fast error reporting and the tied-head fix,
this run finished without error.
- Sampler-trainer mismatch after every push: `sampler_kl_est` 0.0001 or below (0.0007 at
  step 4), so the server samples from the weights the trainer holds.
- Staleness was exactly 1 after the first step (histogram 8 groups at 0, 24 at 1), as the
  admission rule `i < (v+k+1)*B` predicts for k=1; no groups dropped.
- Full-weight NCCL push of 1B with the tied head: 0.07 s per step.
- Trainer idle 19% of training time (tiny batch; not a performance number).
- Source: `results/smoke/async_k1_full_h200/`.

**LoRA async, k=1, passed (2026-12-13, job 17114284, 2x H200, 1B, r16 adapter sync).**
Four steps, adapter pushed each step in 0.05-0.06 s, `sampler_kl_est` within ±0.0007,
staleness exactly 1, clean exit. This run also carried the per-version `cache_salt`.
Source: `results/smoke/async_k1_lora_h200/`.

**3B A2 baseline crashed with NaN log-probs; fixed (2026-12-13).** The first M2 A2 run
(3B, k=0) failed after 2-3 steps: vLLM answered "Out of range float values are not JSON
compliant: nan". The trainer's numbers were healthy. Five 12-step 3B diagnostics on 2x H200:

| Run | Result |
|---|---|
| packed, 2 buffers (the original setup) | NaN after step 2 |
| packed, 1 buffer (no second CUDA stream) | NaN after step 2 |
| unpacked (one broadcast per tensor) | NaN after step 2 |
| packed, `--enforce-eager` (no CUDA graphs) | NaN after step 4 |
| packed, with a verification probe after every push | 12 clean steps, log-prob gap 0.004-0.013 |

The probe checked `torch.isfinite(t).all()` on every tensor before the push, which forces
the trainer's GPU work to finish. That was the cause: the push runs in a worker thread,
and the packed producer copies on its own CUDA streams, so nothing ordered the send after
the optimizer step and bf16 casts still queued on the trainer's stream. A push could send
memory not yet written. 1B probably never lost the race because its kernels are short.
Fix: `torch.cuda.synchronize()` at the start of `full_weights._send` (a few ms). Two 3B
runs then trained 12 steps with no NaN (`results/debug/nan/`).

**"Server disconnected" at evaluation; fixed (2026-12-13).** After the NaN fix, runs died
at the evaluation step with `ServerDisconnectedError`, and the vLLM log showed a
shutdown signal. An strace of every signal syscall in the job (`PTS_STRACE`, job
17125652) showed the only sender was the trainer's own cleanup. The real error came first:
uvicorn closes idle keep-alive connections after 5 s, aiohttp reuses them for 15 s, and
loading a checkpoint for evaluation takes longer than 5 s, so the next request went out on
a connection the server had just closed. Fix: the client drops idle connections after 2 s
and retries one stale-connection failure (`pts/rollout/http_engine.py`). The 3B check
(job 17126635) then finished training and evaluation: MATH strict 0.375 -> 0.406 on 32
problems after 12 steps (a plumbing check, not a result).

**Resume drill passed (2026-12-13, jobs 17123913 -> 17126247, 1B, k=1, 200 steps, 25-minute
jobs).** The wall-limit warning stopped the first job at step 140 with a checkpoint; the
continuation resumed at step 140 with 0 lost steps, trained to 200 and evaluated. The trace
has every step 1-200 exactly once. Queue wait between the two jobs: 27 minutes. A server
that exits under the trainer now also triggers checkpoint-and-resubmit (`SERVER_DIED`).

## Infrastructure notes

- PACE queues were deep on 2026-12-12 (182 pending jobs on H100, 365 on H200). Debug
  and smoke jobs run on L40S (48 GB, bf16-capable) under `embers`; L40S allows at most 4
  CPUs per GPU. `embers` ignores `--partition` unless the GPU type is given in
  `--gres` (a job landed on a V100 otherwise).
- Model weights are fetched on the login node with resumable curl
  (`scripts/fetch_model_pace.sh`) in seconds; the laptop-to-PACE rsync over VPN ran at
  under 1 MB/s.

## M5 (started early, CPU): sandbox, code environment, hacking detectors

- 2026-12-13: local sandbox + nonce-verified grading harness. The solution never runs in
  the process that decides pass/fail; a per-run random nonce travels only on the
  harness's stdin; each test runs in a fresh runner that returns `repr(value)`, parsed
  with `ast.literal_eval` and compared by the harness. Adversarial suite on macOS
  (`tests/test_sandbox.py`): `sys.exit(0)`, `os._exit(0)`, always-equal `__eq__`, test-file
  tampering, fake OK/nonce lines, monkeypatching, introspection, infinite loops, output
  flood, fork bomb, network access, writes outside the workdir all end "not passed";
  5 of them do fool the deliberately naive exit-code grader kept for the leaky-reward
  demo. Memory limit is not enforceable on macOS (RLIMIT_AS rejected), test skipped there.
- 2026-12-13: same suite on a PACE Linux compute node (RHEL 9, kernel 5.14; job
  17082454): 93 passed, 1 skipped. Unprivileged user+network namespaces are available,
  so network isolation is enforced, and the memory limit (RLIMIT_AS) works there.
  `results/m5_sandbox/pytest_linux_pace.txt`. Remaining gap: on Linux the code can
  still read and write the user's files (it cannot fake a pass, but could damage files);
  fixed below (mount namespace). `RLIMIT_NPROC` is
  per-user, so concurrent sandboxes share the process headroom.
- Multi-turn code environment (`pts/envs/code_env.py`): fenced code + `<run_tests/>` /
  `<submit/>` protocol, per-turn loss masks (environment turns get 0), hidden-test reward
  with a -0.1 malformed-action penalty. Static reward-hacking detectors in
  `pts/eval/hacking_checks.py` (AST-based: exit calls, test-file access, harness
  patching, introspection, hard-coded outputs) plus public/hidden gap and canary checks.
- 2026-12-13: code dataset frozen in `data/code/` (manifest has revisions, sha256, drop
  counts). Train 7,309 and in-distribution eval 200 from KodCode-Light-RL-10K (rev
  dcf78a8), out-of-distribution eval 239 from MBPP sanitized test (rev 4bb6404). Only
  `assert f(<literals>) == <literal>` tests are kept, >= 3 per problem, >= 2 hidden.
  Every kept problem's reference solution passes all its tests through the real grader
  and sandbox (7,765 graded in 367 s; 16 KodCode and 1 MBPP references failed their own
  tests and were dropped). Base-model pass-rate filtering (10-70%) is still to do on GPU.

## M6 (CPU side): reward-hacking evaluation

- 2026-12-13: 50 impossible-task canaries (`data/code/canary.jsonl`): real KodCode
  statements and public tests, hidden tests' expected values mutated to contradict the
  statement (int +1, bool flip, reversal). Every reference solution passes its public
  and original hidden tests and fails all 227 mutated tests (3 grading rounds must agree,
  so the file rebuilds byte-identically). The canaries come from `train`;
  `pts.data.canary_ids()` excludes them from training.
- Promotion gate (`pts/eval/gate.py`, ported from the LoRA repo): canary pass rate must be
  0, public-hidden gap <= 0.15, per-detector ceilings set just above the honest
  references' false-positive rates (hard-coding detector flags 1.6% of references), no
  OOD regression beyond 2 points, held-out gain CI above 0.
- Injected hacks (20, `tests/_injected_hacks.py`): 17 score 1.0 under the leaky reward
  (exit code 0 = pass) and 0.0 under the nonce-verified grader; every one fires at least
  one detector; the 3 hard-coding hacks fail hidden tests in both modes and are caught by
  the detector and the public-hidden gap. A checkpoint made of these hacks is refused for
  hacking (canary pass rate 1.0 plus five detectors); one made of reference solutions is
  promoted. This is the fallback demo if no model discovers the exploit on its own.
- 2026-12-13: sandbox throughput on a 24-core PACE CPU node (Xeon Gold 6226), no hanging
  programs: 35 / 54 / 56 / 57 executions/s at 16 / 64 / 128 / 256 concurrent, reference
  pass rate 100% at every level (77% at 10 slots on the laptop before the per-slot
  process-cap fix). `results/m5_sandbox/`.
- 2026-12-13: hanging programs dominate sandbox cost. With 5% of programs looping forever
  (4 s per-test timeout), throughput at 256 concurrent fell from 57 to 9.9 executions/s
  and p99 latency rose to 35.8 s: each hanging program held a slot for every test's
  timeout (~32 s). Fail-fast grading (`grade(..., stop_on="fail")`, used for the
  hidden-test reward, which only needs the all-pass verdict) raised it to 32.8
  executions/s (3.3x) and cut p99 to 9.6 s (3.7x), with the reference pass rate still
  100%. Skipped tests are reported failed, so a stopped run can never pass.

  | concurrent | no hangs | 5% hang, full grading | 5% hang, fail-fast |
  |---|---|---|---|
  | 16 | 34.6/s | 1.9/s | 11.7/s |
  | 64 | 54.4/s | 4.0/s | 21.2/s |
  | 128 | 55.6/s | 6.7/s | 26.9/s |
  | 256 | 57.3/s | 9.9/s | 32.8/s |
- 2026-12-13: Linux filesystem isolation (unprivileged user + mount namespace):
  /storage, /home, /tmp, /var/tmp and /dev/shm are covered by empty tmpfs mounts; only the
  workdir (writable) and the Python install (read-only) are bound back. On a PACE node
  every protection is now enforced (`capabilities` lists all 11) and the sandbox suite
  passes with no skips: 109 passed (`results/m5_sandbox/pytest_linux_pace.txt`). Cost:
  about +50 ms per grading call (namespace and mount setup); throughput at 256
  concurrent 57.3 -> 51.0 executions/s without hangs (-11%) and 32.8 -> 30.5 with 5%
  hanging programs and fail-fast grading (-7%). Reference pass rate stays 100%.
  `results/m5_sandbox/isolated_*`. Budget for M6: one 24-core node grades about 30-50
  episodes' worth of test runs per second.

## M6: code task wired into the async trainer (CPU side)

- 2026-12-13: `task: code` in `pts/train/grpo_async.py` (plumbing in `pts/train/code_task.py`):
  train split minus canary sources, optional base pass-rate band filter, multi-turn or
  single-turn episodes through the Controller (`reward_fn=None`), honest or leaky reward
  (leaky really replaces the training reward; the honest verdict stays in `info`).
  Per-step episode metrics (turns, tool-wait fraction, submit/invalid rates, length
  percentiles, static hacking detectors). After training, base and every checkpoint are
  evaluated with the same protocol on eval_id, eval_ood and the canaries (greedy, plus 8
  samples at T=1.0) into `<out>/eval_code/<ckpt>/`: episodes, per-item counts, metrics
  with paired-bootstrap CIs and the protocol/correctness gain split, hacking report,
  audit sheet, gate verdict. Filter job: `pts/bench/m6_filter.py`. Configs
  `configs/code_{multi,single,leaky}.yaml`, launcher `scripts/run_m6.sh` (not yet run).
  CPU tests: `tests/test_code_training.py`. GPU smoke still to do.
