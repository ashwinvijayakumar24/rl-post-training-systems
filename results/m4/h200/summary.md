# M4: scaling, sync method, in-flight swap, `results/m4/h200`

Reference arms from `results/m3/h200` are prefixed `m3:`. Headline: `m3:k1_none` (given with --headline).

## Status

- m3:a2_k0/seed 0: finished.
- m3:a2_k0/seed 1: finished.
- m3:a2_k0/seed 2: finished.
- m3:k1_mis/seed 0: finished.
- m3:k1_none/seed 0: finished.
- m3:k1_none/seed 1: finished.
- m3:k1_none/seed 2: finished.
- m3:k1_tis/seed 0: finished.
- m3:k2_mis/seed 0: finished.
- m3:k2_none/seed 0: finished.
- m3:k2_tis/seed 0: finished.
- m3:k4_mis/seed 0: finished.
- m3:k4_none/seed 0: finished.
- m3:k4_tis/seed 0: finished.
- m3:k8_mis/seed 0: finished.
- m3:k8_none/seed 0: finished.
- m3:k8_tis/seed 0: finished.
- a2_k0_r3/seed 0: finished.
- a5_k1_none_r3/seed 0: finished.
- a6_k1_none_adapter/seed 0: finished.
- a6_k1_none_unpacked/seed 0: finished.
- a7_k1_none_wait/seed 0: finished.
- target acc: 0.4930 (given (frozen before the main runs))
- target reward: 0.5580 (given)

## All arms

| arm | GPUs | k | sync | pause | seeds | final acc % | to target h | GPU-h to target | step s | sync s (median) | tokens/s | per rollout GPU | trainer idle | staleness |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| m3:a2_k0 | 2 | 0 | packed | keep | 3/3 | 50.0 [46.1, 53.9] | 0.20 ± 0.10 | 0.41 ± 0.21 | 23.6 ± 1.3 | 0.106 ± 0.000 | 5297 ± 78 | 5297 ± 78 | 0.360 ± 0.001 | 0.00 ± 0.00 |
| m3:k1_mis | 2 | 1 | packed | keep | 1/1 | 49.0 [44.6, 53.4] | 0.18 | 0.36 | 15.3 | 0.104 | 8155 | 8155 | 0.005 | 0.99 |
| m3:k1_none | 2 | 1 | packed | keep | 3/3 | 51.1 [47.3, 54.9] | 0.11 ± 0.02 | 0.22 ± 0.04 | 14.8 ± 0.6 | 0.115 ± 0.013 | 8220 ± 103 | 8220 ± 103 | 0.006 ± 0.002 | 0.99 ± 0.00 |
| m3:k1_tis | 2 | 1 | packed | keep | 1/1 | 49.6 [45.2, 54.0] | 0.22 | 0.44 | 15.1 | 0.142 | 8259 | 8259 | 0.008 | 0.99 |
| m3:k2_mis | 2 | 2 | packed | keep | 1/1 | 50.4 [46.0, 54.8] | 0.17 | 0.35 | 15.2 | 0.139 | 8265 | 8265 | 0.009 | 1.51 |
| m3:k2_none | 2 | 2 | packed | keep | 1/1 | 47.6 [43.2, 51.8] | 0.09 | 0.19 | 13.8 | 0.109 | 7977 | 7977 | 0.006 | 1.79 |
| m3:k2_tis | 2 | 2 | packed | keep | 1/1 | 49.2 [44.8, 53.6] | 0.21 | 0.43 | 14.8 | 0.137 | 8137 | 8137 | 0.011 | 1.69 |
| m3:k4_mis | 2 | 4 | packed | keep | 1/1 | 50.2 [45.8, 54.6] | 0.09 | 0.19 | 14.6 | 0.137 | 8148 | 8148 | 0.009 | 3.20 |
| m3:k4_none | 2 | 4 | packed | keep | 1/1 | 48.6 [44.2, 53.0] | 0.20 | 0.41 | 14.4 | 0.107 | 8248 | 8248 | 0.006 | 3.32 |
| m3:k4_tis | 2 | 4 | packed | keep | 1/1 | 48.4 [44.0, 52.8] | 0.17 | 0.34 | 14.7 | 0.107 | 8161 | 8161 | 0.005 | 3.41 |
| m3:k8_mis | 2 | 8 | packed | keep | 1/1 | 49.4 [45.0, 53.8] | 0.33 | 0.67 | 14.8 | 0.104 | 8270 | 8270 | 0.006 | 7.10 |
| m3:k8_none | 2 | 8 | packed | keep | 1/1 | 0.2 [0.0, 0.6] | 0.21 | 0.43 | 15.7 | 0.142 | 8823 | 8823 | 0.007 | 7.05 |
| m3:k8_tis | 2 | 8 | packed | keep | 1/1 | 48.4 [44.0, 52.8] | 0.13 | 0.27 | 14.7 | 0.104 | 8253 | 8253 | 0.005 | 6.95 |
| a2_k0_r3 | 4 | 0 | packed | keep | 1/1 | 49.0 [44.6, 53.4] | 0.25 | 1.00 | 21.9 | 0.102 | 5909 | 1970 | 0.303 | 0.00 |
| a5_k1_none_r3 | 4 | 1 | packed | keep | 1/1 | 49.4 [45.0, 53.8] | 0.09 | 0.37 | 13.6 | 0.103 | 8064 | 2688 | 0.003 | 0.99 |
| a6_k1_none_adapter | 2 | 1 | adapter | keep | 1/1 | 46.8 [42.4, 51.0] | 0.41 | 0.83 | 16.0 | 0.083 | 8002 | 8002 | 0.005 | 0.99 |
| a6_k1_none_unpacked | 2 | 1 | unpacked | keep | 1/1 | 47.8 [43.4, 52.2] | 0.13 | 0.27 | 13.6 | 0.249 | 7940 | 7940 | 0.006 | 0.99 |
| a7_k1_none_wait | 2 | 1 | packed | wait | 1/1 | 50.6 [46.2, 55.0] | 0.17 | 0.34 | 13.7 | 0.104 | 8085 | 8085 | 0.006 | 0.99 |

## A5: rollout scaling

- A5 vs A2 on 4 GPUs (time to target): 2.72x
- A5 vs headline async on 2 GPUs: 1.18x
- A2 4 GPUs vs A2 2 GPUs: 0.82x
- headline async vs A2, both 2 GPUs: 1.87x [0.79, 3.08]
- rollout scaling efficiency: 0.33 (1.0 = tokens/s grows with rollout GPUs; the single trainer GPU caps it)

## A7: in-flight swap

Arms: keep = `m3:k1_none`, finish_on_old_adapter = `a6_k1_none_adapter`, wait = `a7_k1_none_wait`.
Accuracy keep - wait: +0.5 pts [-2.5, +3.5].
The trainer records only the first token's policy version, so the share of tokens generated after a mid-sequence swap is not measured (gap: per-token version spans).

## Claims

### E1-c

> Bucketed sync cuts full-weight sync time by >= 10x vs per-tensor; adapter-only sync is >= 10x cheaper again (PLAN.md 4.4).

**Verdict: not supported.**

3B on H100/H200: bucketed vs per-tensor 3.12-3.55x (need >= 10x); adapter vs bucketed 0.89-0.92x (need >= 10x); 2 GPU/model pairs; NOTE: some pairs come from campaigns that failed the correctness check (stale prefix-cache KV measured after the push, fixed with a per-version cache_salt); their timings are still valid

### E1-c (end-to-end)

> E1-c measured inside training (A6): bucketed sync cuts per-step full-weight sync time by >= 10x vs per-tensor; adapter-only sync is >= 10x cheaper again.

**Verdict: not supported.**

median per-step sync: per-tensor 249 ms, bucketed 115 ms (2.17x), adapter 83 ms (1.38x vs bucketed); need >= 10x each

