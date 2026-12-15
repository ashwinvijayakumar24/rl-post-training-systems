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

## m2_sync_fixed / h100 / 1b (NVIDIA H100 80GB HBM3, 10 reps)

Fresh-server gap (ground truth): 0.010564879630692303

| mode | push ms | min-max ms | bytes | gap before | gap after | reference | after/ref | flag |
|---|---|---|---|---|---|---|---|---|
| unpacked | 139 | 138-144 | 2,996,965,376 | 0.2389 | 0.0694 | 0.0106 | 6.6x | **FLAGGED** |
| packed_1024MB | 52 | 52-53 | 2,996,965,376 | 0.2389 | 0.0694 | 0.0106 | 6.6x | **FLAGGED** |
| adapter_r16 | 48 | 47-64 | 22,574,152 | - | 0.0132 | 0.0110 | 1.2x | ok |

## m2_sync_v2 / h200 / 1b (NVIDIA H200, 10 reps)

Fresh-server gap (ground truth): 0.013031984446570277

| mode | push ms | min-max ms | bytes | gap before | gap after | reference | after/ref | flag |
|---|---|---|---|---|---|---|---|---|
| unpacked | 99 | 98-99 | 2,996,965,376 | 0.2257 | 0.0130 | 0.0130 | 1.0x | ok |
| packed_64MB | 50 | 50-51 | 2,996,965,376 | 0.2257 | 0.0130 | 0.0130 | 1.0x | ok |
| packed_256MB | 40 | 39-40 | 2,996,965,376 | 0.2257 | 0.0130 | 0.0130 | 1.0x | ok |
| packed_1024MB | 37 | 37-37 | 2,996,965,376 | 0.2257 | 0.0130 | 0.0130 | 1.0x | ok |
| adapter_r16 | 39 | 38-48 | 22,574,152 | - | 0.0133 | 0.0132 | 1.0x | ok |

## m2_sync_v2 / h200 / 3b (NVIDIA H200, 10 reps)

Fresh-server gap (ground truth): 0.008087366004474461

| mode | push ms | min-max ms | bytes | gap before | gap after | reference | after/ref | flag |
|---|---|---|---|---|---|---|---|---|
| unpacked | 215 | 214-216 | 7,213,504,512 | 0.1553 | 0.0081 | 0.0081 | 1.0x | ok |
| packed_64MB | 103 | 103-105 | 7,213,504,512 | 0.1562 | 0.0081 | 0.0081 | 1.0x | ok |
| packed_256MB | 77 | 76-79 | 7,213,504,512 | 0.1562 | 0.0081 | 0.0081 | 1.0x | ok |
| packed_1024MB | 69 | 65-70 | 7,213,504,512 | 0.1562 | 0.0081 | 0.0081 | 1.0x | ok |
| adapter_r16 | 75 | 74-334 | 48,680,136 | - | 0.0080 | 0.0090 | 0.9x | ok |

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
- m2_sync_fixed/h100/1b unpacked: gap after 0.0694 vs reference 0.0106 (6.6x)
- m2_sync_fixed/h100/1b packed_1024MB: gap after 0.0694 vs reference 0.0106 (6.6x)

## Claim E1-c

> Bucketed sync cuts full-weight sync time by >= 10x vs per-tensor; adapter-only sync is >= 10x cheaper again (PLAN.md 4.4).

**Verdict: not supported.** 3B on H100/H200: bucketed vs per-tensor 3.12-3.55x (need >= 10x); adapter vs bucketed 0.89-0.92x (need >= 10x); 2 GPU/model pairs; NOTE: some pairs come from campaigns that failed the correctness check (stale prefix-cache KV measured after the push, fixed with a per-version cache_salt); their timings are still valid

| pair | per-tensor ms | best bucket | bucketed ms | x | adapter ms | x |
|---|---|---|---|---|---|---|
| m2_sync/h100/3b | 221 | packed_1024MB | 62 | 3.55 | 71 | 0.89 |
| m2_sync_v2/h200/3b | 215 | packed_1024MB | 69 | 3.12 | 75 | 0.92 |

Context only, not the baseline: GRPO study (different system): TRL colocated, 338 per-tensor load_weights calls, Qwen2.5-1.5B, 1x H100: 180 ms. A different system, so no ratio is computed against it.
