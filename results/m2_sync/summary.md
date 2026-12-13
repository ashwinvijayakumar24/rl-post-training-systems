# M2: weight-sync push time and correctness

Push time = median `total_s` over the benchmark's reps (ms). Gaps are mean |server - trainer| log-prob over sampled tokens.

## m2_sync / h100 / 1b (NVIDIA H100 80GB HBM3, 10 reps)

Fresh-server gap (ground truth): 0.010564879630692303

| mode | push ms | min-max ms | bytes | gap before | gap after | reference | after/ref | flag |
|---|---|---|---|---|---|---|---|---|
| unpacked | 99 | 97-100 | 2,471,628,800 | 0.2389 | 0.0694 | 0.0106 | 6.6x | **FLAGGED** |
| packed_64MB | 50 | 50-51 | 2,471,628,800 | 0.2389 | 0.0694 | 0.0106 | 6.6x | **FLAGGED** |
| packed_256MB | 39 | 38-40 | 2,471,628,800 | 0.2389 | 0.0694 | 0.0106 | 6.6x | **FLAGGED** |
| packed_1024MB | 37 | 36-37 | 2,471,628,800 | 0.2389 | 0.0694 | 0.0106 | 6.6x | **FLAGGED** |
| adapter_r16 | 38 | 37-47 | 22,574,152 | - | 0.0128 | 0.0110 | 1.2x | ok |

## m2_sync / h100 / 3b (NVIDIA H100 80GB HBM3, 10 reps)

Fresh-server gap (ground truth): 0.009970512590371072

| mode | push ms | min-max ms | bytes | gap before | gap after | reference | after/ref | flag |
|---|---|---|---|---|---|---|---|---|
| unpacked | 221 | 215-230 | 6,425,499,648 | 0.1097 | 0.0509 | 0.0100 | 5.1x | **FLAGGED** |
| packed_64MB | 101 | 100-102 | 6,425,499,648 | 0.1097 | 0.0512 | 0.0100 | 5.1x | **FLAGGED** |
| packed_256MB | 74 | 73-75 | 6,425,499,648 | 0.1097 | 0.0509 | 0.0100 | 5.1x | **FLAGGED** |
| packed_1024MB | 62 | 62-64 | 6,425,499,648 | 0.1097 | 0.0509 | 0.0100 | 5.1x | **FLAGGED** |
| adapter_r16 | 71 | 70-275 | 48,680,136 | - | 0.0089 | 0.0083 | 1.1x | ok |

## m2_sync / h200 / 1b (NVIDIA H200, 10 reps)

Fresh-server gap (ground truth): 0.013031984446570277

| mode | push ms | min-max ms | bytes | gap before | gap after | reference | after/ref | flag |
|---|---|---|---|---|---|---|---|---|
| unpacked | 110 | 110-112 | 2,471,628,800 | 0.2257 | 0.0699 | 0.0130 | 5.4x | **FLAGGED** |
| packed_64MB | 50 | 50-51 | 2,471,628,800 | 0.2257 | 0.0699 | 0.0130 | 5.4x | **FLAGGED** |
| packed_256MB | 40 | 40-47 | 2,471,628,800 | 0.2257 | 0.0699 | 0.0130 | 5.4x | **FLAGGED** |
| packed_1024MB | 36 | 36-37 | 2,471,628,800 | 0.2257 | 0.0699 | 0.0130 | 5.4x | **FLAGGED** |
| adapter_r16 | 38 | 37-48 | 22,574,152 | - | 0.0155 | 0.0132 | 1.2x | ok |

## m2_sync / h200 / 3b (NVIDIA H200, 10 reps)

Fresh-server gap (ground truth): not recorded

| mode | push ms | min-max ms | bytes | gap before | gap after | reference | after/ref | flag |
|---|---|---|---|---|---|---|---|---|
| unpacked | 217 | 214-219 | 6,425,499,648 | 0.1562 | 0.0521 | 0.0090 | 5.8x | **FLAGGED** |
| packed_64MB | 104 | 103-105 | 6,425,499,648 | 0.1562 | 0.0521 | 0.0090 | 5.8x | **FLAGGED** |
| packed_256MB | 75 | 74-76 | 6,425,499,648 | 0.1562 | 0.0521 | 0.0090 | 5.8x | **FLAGGED** |
| packed_1024MB | 63 | 63-64 | 6,425,499,648 | 0.1562 | 0.0521 | 0.0090 | 5.8x | **FLAGGED** |
| adapter_r16 | 73 | 70-94 | 48,680,136 | - | 0.0061 | 0.0090 | 0.7x | ok |

## m2_sync / l40s / 1b (NVIDIA L40S, 10 reps)

Fresh-server gap (ground truth): 0.010095280595123768

| mode | push ms | min-max ms | bytes | gap before | gap after | reference | after/ref | flag |
|---|---|---|---|---|---|---|---|---|
| unpacked | 116 | 116-117 | 2,471,628,800 | 0.2211 | 0.0839 | 0.0101 | 8.3x | **FLAGGED** |
| packed_64MB | 120 | 119-120 | 2,471,628,800 | 0.2211 | 0.0839 | 0.0101 | 8.3x | **FLAGGED** |
| packed_256MB | 123 | 122-123 | 2,471,628,800 | 0.2211 | 0.0839 | 0.0101 | 8.3x | **FLAGGED** |
| packed_1024MB | 128 | 128-128 | 2,471,628,800 | 0.2211 | 0.0839 | 0.0101 | 8.3x | **FLAGGED** |
| adapter_r16 | 40 | 40-50 | 22,574,152 | - | 0.0139 | 0.0125 | 1.1x | ok |

## m2_sync / l40s / 3b (NVIDIA L40S, 10 reps)

Fresh-server gap (ground truth): 0.006674527074210346

| mode | push ms | min-max ms | bytes | gap before | gap after | reference | after/ref | flag |
|---|---|---|---|---|---|---|---|---|
| unpacked | 297 | 297-297 | 6,425,499,648 | 0.1096 | 0.0385 | 0.0067 | 5.8x | **FLAGGED** |
| packed_64MB | 307 | 306-307 | 6,425,499,648 | 0.1096 | 0.0385 | 0.0067 | 5.8x | **FLAGGED** |
| packed_256MB | 308 | 308-309 | 6,425,499,648 | 0.1096 | 0.0385 | 0.0067 | 5.8x | **FLAGGED** |
| packed_1024MB | 319 | 317-320 | 6,425,499,648 | 0.1096 | 0.0385 | 0.0067 | 5.8x | **FLAGGED** |
| adapter_r16 | 78 | 77-292 | 48,680,136 | - | 0.0082 | 0.0100 | 0.8x | ok |

## Correctness flags

Rule: flagged if gap after push > 2x the from-disk reference AND exceeds it by > 0.005. Honest repeats differ by up to ~2x; the tied-LM-head bug gave 5.1-8.3x (see module docstring).

- m2_sync/h100/1b unpacked: gap after 0.0694 vs reference 0.0106 (6.6x)
- m2_sync/h100/1b packed_64MB: gap after 0.0694 vs reference 0.0106 (6.6x)
- m2_sync/h100/1b packed_256MB: gap after 0.0694 vs reference 0.0106 (6.6x)
- m2_sync/h100/1b packed_1024MB: gap after 0.0694 vs reference 0.0106 (6.6x)
- m2_sync/h100/3b unpacked: gap after 0.0509 vs reference 0.0100 (5.1x)
- m2_sync/h100/3b packed_64MB: gap after 0.0512 vs reference 0.0100 (5.1x)
- m2_sync/h100/3b packed_256MB: gap after 0.0509 vs reference 0.0100 (5.1x)
- m2_sync/h100/3b packed_1024MB: gap after 0.0509 vs reference 0.0100 (5.1x)
- m2_sync/h200/1b unpacked: gap after 0.0699 vs reference 0.0130 (5.4x)
- m2_sync/h200/1b packed_64MB: gap after 0.0699 vs reference 0.0130 (5.4x)
- m2_sync/h200/1b packed_256MB: gap after 0.0699 vs reference 0.0130 (5.4x)
- m2_sync/h200/1b packed_1024MB: gap after 0.0699 vs reference 0.0130 (5.4x)
- m2_sync/h200/3b unpacked: gap after 0.0521 vs reference 0.0090 (5.8x)
- m2_sync/h200/3b packed_64MB: gap after 0.0521 vs reference 0.0090 (5.8x)
- m2_sync/h200/3b packed_256MB: gap after 0.0521 vs reference 0.0090 (5.8x)
- m2_sync/h200/3b packed_1024MB: gap after 0.0521 vs reference 0.0090 (5.8x)
- m2_sync/l40s/1b unpacked: gap after 0.0839 vs reference 0.0101 (8.3x)
- m2_sync/l40s/1b packed_64MB: gap after 0.0839 vs reference 0.0101 (8.3x)
- m2_sync/l40s/1b packed_256MB: gap after 0.0839 vs reference 0.0101 (8.3x)
- m2_sync/l40s/1b packed_1024MB: gap after 0.0839 vs reference 0.0101 (8.3x)
- m2_sync/l40s/3b unpacked: gap after 0.0385 vs reference 0.0067 (5.8x)
- m2_sync/l40s/3b packed_64MB: gap after 0.0385 vs reference 0.0067 (5.8x)
- m2_sync/l40s/3b packed_256MB: gap after 0.0385 vs reference 0.0067 (5.8x)
- m2_sync/l40s/3b packed_1024MB: gap after 0.0385 vs reference 0.0067 (5.8x)

## Claim E1-c

> Bucketed sync cuts full-weight sync time by >= 10x vs per-tensor; adapter-only sync is >= 10x cheaper again (PLAN.md 4.4).

**Verdict: not supported.** 3B on H100/H200: bucketed vs per-tensor 3.46-3.55x (need >= 10x); adapter vs bucketed 0.86-0.89x (need >= 10x); 2 GPU/model pairs; NOTE: these full-weight pushes failed the correctness check (tied LM head not sent), and the fixed push sends lm_head too (+0.79 GB for 3B), so re-read after the correctness rerun

| pair | per-tensor ms | best bucket | bucketed ms | x | adapter ms | x |
|---|---|---|---|---|---|---|
| m2_sync/h100/3b | 221 | packed_1024MB | 62 | 3.55 | 71 | 0.89 |
| m2_sync/h200/3b | 217 | packed_1024MB | 63 | 3.46 | 73 | 0.86 |

Context only, not the baseline: GRPO study (different system): TRL colocated, 338 per-tensor load_weights calls, Qwen2.5-1.5B, 1x H100: 180 ms. A different system, so no ratio is computed against it.
