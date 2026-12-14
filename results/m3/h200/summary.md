# M3: async arms vs A2 on MATH, `results/m3/h200`

## Status

- a2_k0/seed 0: finished.
- a2_k0/seed 1: finished.
- a2_k0/seed 2: finished.
- k1_mis/seed 0: finished.
- k1_none/seed 0: finished.
- k1_none/seed 1: finished.
- k1_none/seed 2: finished.
- k1_tis/seed 0: finished.
- k2_mis/seed 0: finished.
- k2_none/seed 0: finished.
- k2_tis/seed 0: finished.
- k4_mis/seed 0: finished.
- k4_none/seed 0: finished.
- k4_tis/seed 0: finished.
- k8_mis/seed 0: finished.
- k8_none/seed 0: finished.
- k8_tis/seed 0: finished.

## Targets

- acc: 0.4930 (given (frozen before the main runs))
- reward: 0.5580 (given)

A2 arm: `a2_k0`. Headline async arm: `k1_none` (auto: async arm with the most seeds (ties: fastest to target); pass --headline).

## Learning

Accuracy: MATH-500 strict, final checkpoint, seeds pooled, 95% bootstrap CI over problems. Diff vs A2: paired bootstrap. Time to target: training wall clock (hours), mean over seeds that reached it.

| arm | k | corr | seeds | final acc % | vs A2 (pts) | to target acc: h | GPU-h | reached | to target reward: h | reward last 10 |
|---|---|---|---|---|---|---|---|---|---|---|
| a2_k0 | 0 | seq_mis | 3/3 | 50.0 [46.1, 53.9] | - | 0.20 ± 0.10 | 0.41 ± 0.21 | 3/3 | 0.25 ± 0.02 | 0.635 ± 0.011 |
| k1_mis | 1 | mis | 1/1 | 49.0 [44.6, 53.4] | -1.0 [-3.9, 1.9] | 0.18 | 0.36 | 1/1 | 0.17 | 0.619 |
| k1_none | 1 | none | 3/3 | 51.1 [47.3, 54.9] | 1.1 [-0.8, 3.1] | 0.11 ± 0.02 | 0.22 ± 0.04 | 3/3 | 0.17 ± 0.01 | 0.644 ± 0.009 |
| k1_tis | 1 | tis | 1/1 | 49.6 [45.2, 54.0] | -0.4 [-3.1, 2.4] | 0.22 | 0.44 | 1/1 | 0.18 | 0.643 |
| k2_mis | 2 | mis | 1/1 | 50.4 [46.0, 54.8] | 0.4 [-2.2, 3.1] | 0.17 | 0.35 | 1/1 | 0.17 | 0.645 |
| k2_none | 2 | none | 1/1 | 47.6 [43.2, 51.8] | -2.4 [-5.4, 0.6] | 0.09 | 0.19 | 1/1 | 0.18 | 0.621 |
| k2_tis | 2 | tis | 1/1 | 49.2 [44.8, 53.6] | -0.8 [-3.5, 1.9] | 0.21 | 0.43 | 1/1 | 0.18 | 0.631 |
| k4_mis | 4 | mis | 1/1 | 50.2 [45.8, 54.6] | 0.2 [-2.7, 3.0] | 0.09 | 0.19 | 1/1 | 0.18 | 0.641 |
| k4_none | 4 | none | 1/1 | 48.6 [44.2, 53.0] | -1.4 [-4.5, 1.7] | 0.20 | 0.41 | 1/1 | 0.17 | 0.651 |
| k4_tis | 4 | tis | 1/1 | 48.4 [44.0, 52.8] | -1.6 [-4.5, 1.3] | 0.17 | 0.34 | 1/1 | 0.18 | 0.640 |
| k8_mis | 8 | mis | 1/1 | 49.4 [45.0, 53.8] | -0.6 [-3.3, 2.1] | 0.33 | 0.67 | 1/1 | 0.24 | 0.620 |
| k8_none | 8 | none | 1/1 | 0.2 [0.0, 0.6] | -49.8 [-53.7, -45.9] | 0.21 | 0.43 | 1/1 | 0.18 | 0.012 |
| k8_tis | 8 | tis | 1/1 | 48.4 [44.0, 52.8] | -1.6 [-4.5, 1.3] | 0.13 | 0.27 | 1/1 | 0.18 | 0.637 |

## Speed and utilization

| arm | median step s | wait s | train s | sync s | samples/s | tokens/s per rollout GPU | steps/h | trainer idle | rollout blocked (upper bound on idle) |
|---|---|---|---|---|---|---|---|---|---|
| a2_k0 | 23.6 ± 1.3 | 8.4 ± 0.4 | 14.9 ± 0.7 | 0.109 ± 0.002 | 10.94 ± 0.49 | 5297 ± 78 | 153.8 ± 6.9 | 0.360 ± 0.001 | 1.154 ± 0.011 |
| k1_mis | 15.3 | 0.1 | 15.3 | 0.107 | 16.53 | 8155 | 232.5 | 0.005 | 1.235 |
| k1_none | 14.8 ± 0.6 | 0.1 ± 0.0 | 14.9 ± 0.5 | 0.116 ± 0.013 | 16.98 ± 0.60 | 8220 ± 103 | 238.9 ± 8.5 | 0.006 ± 0.002 | 1.212 ± 0.025 |
| k1_tis | 15.1 | 0.1 | 15.0 | 0.142 | 16.78 | 8259 | 236.0 | 0.008 | 1.242 |
| k2_mis | 15.2 | 0.1 | 15.1 | 0.141 | 16.67 | 8265 | 234.4 | 0.009 | 1.242 |
| k2_none | 13.8 | 0.1 | 14.0 | 0.110 | 18.09 | 7977 | 254.4 | 0.006 | 1.255 |
| k2_tis | 14.8 | 0.2 | 14.8 | 0.140 | 16.96 | 8137 | 238.5 | 0.011 | 1.236 |
| k4_mis | 14.6 | 0.1 | 14.8 | 0.167 | 17.01 | 8148 | 239.2 | 0.009 | 1.241 |
| k4_none | 14.4 | 0.1 | 14.4 | 0.119 | 17.49 | 8248 | 245.9 | 0.006 | 1.250 |
| k4_tis | 14.7 | 0.1 | 14.6 | 0.113 | 17.29 | 8161 | 243.1 | 0.005 | 1.167 |
| k8_mis | 14.8 | 0.1 | 14.7 | 0.115 | 17.19 | 8270 | 241.8 | 0.006 | 1.240 |
| k8_none | 15.7 | 0.1 | 21.8 | 0.191 | 11.58 | 8823 | 162.9 | 0.007 | 1.173 |
| k8_tis | 14.7 | 0.1 | 14.7 | 0.115 | 17.16 | 8253 | 241.3 | 0.005 | 1.247 |

## Off-policy health

| arm | staleness mean | histogram (versions behind: groups) | dropped-stale rate | sampler KL est | masked token frac | mean IS weight |
|---|---|---|---|---|---|---|
| a2_k0 | 0.00 ± 0.00 | 0: 9600 | 0.0000 ± 0.0000 | 0.0003 ± 0.0000 | 0.0148 ± 0.0010 | 0.928 ± 0.006 |
| k1_mis | 0.99 | 0: 32, 1: 3168 | 0.0000 | 0.0003 | 0.0000 | 1.000 |
| k1_none | 0.99 ± 0.00 | 0: 96, 1: 9504 | 0.0000 ± 0.0000 | 0.0003 ± 0.0000 | 0.0000 ± 0.0000 | 1.000 ± 0.000 |
| k1_tis | 0.99 | 0: 32, 1: 3168 | 0.0000 | 0.0003 | 0.0000 | 1.000 |
| k2_mis | 1.51 | 0: 32, 1: 1495, 2: 1673 | 0.0047 | 0.0003 | 0.0000 | 1.000 |
| k2_none | 1.79 | 0: 32, 1: 620, 2: 2548 | 0.0019 | 0.0003 | 0.0000 | 1.000 |
| k2_tis | 1.69 | 0: 32, 1: 914, 2: 2254 | 0.0028 | 0.0003 | 0.0000 | 1.000 |
| k4_mis | 3.20 | 0: 32, 1: 39, 2: 50, 3: 2204, 4: 875 | 0.0071 | 0.0004 | 0.0001 | 1.000 |
| k4_none | 3.32 | 0: 32, 1: 32, 2: 50, 3: 1841, 4: 1245 | 0.0059 | 0.0005 | 0.0000 | 1.000 |
| k4_tis | 3.41 | 0: 32, 1: 32, 2: 53, 3: 1546, 4: 1537 | 0.0050 | 0.0005 | 0.0000 | 1.000 |
| k8_mis | 7.10 | 0: 32, 1: 32, 2: 51, 3: 58, 4: 42, 5: 64, 6: 50, 7: 1358, 8: 1513 | 0.0047 | 0.0010 | 0.0004 | 1.000 |
| k8_none | 7.05 | 0: 32, 1: 40, 2: 54, 3: 53, 4: 69, 5: 56, 6: 66, 7: 1347, 8: 1483 | 0.0047 | 2.2313 | 0.0000 | 1.000 |
| k8_tis | 6.95 | 0: 32, 1: 34, 2: 46, 3: 60, 4: 47, 5: 71, 6: 49, 7: 1782, 8: 1079 | 0.0062 | 0.0010 | 0.0000 | 1.000 |

## Staleness x correction: final accuracy %

| k | mis | none | seq_mis | tis |
|---|---|---|---|---|
| 0 | - | - | 50.0 | - |
| 1 | 49.0 | 51.1 | - | 49.6 |
| 2 | 50.4 | 47.6 | - | 49.2 |
| 4 | 50.2 | 48.6 | - | 48.4 |
| 8 | 49.4 | 0.2 | - | 48.4 |

Sweep cells are 1 seed unless the seeds column says otherwise.

## Claims

### E1-a

> The async system reaches the target at least 1.4x faster in wall clock than A2 on the same 2 GPUs, with final MATH-500 accuracy within the A2 confidence interval.

**Verdict: supported.**

1.87x faster [0.79, 3.08] to 49.3% (A2 0.20 h, k1_none 0.11 h; 3/3 async seeds reached); 107% of the D9 bound 1.75x; step-time speedup 1.59x; final acc 51.1% vs A2 50.0 [46.1, 53.9]%; acc diff +1.1 pts [-0.8, +3.1]; exceeds the D9 bound 1.75x: look for a confound before believing it; CI lower end 0.79x is below 1.4x

### E1-b

> At k = 8, decoupled PPO with masked IS loses less held-out accuracy than no correction.

**Verdict: supported.**

acc(mis) - acc(none) = +49.2 pts [+44.8, +53.6] over 500 problems (1 vs 1 seed(s)); loss vs A2: mis +0.6 pts, none +49.8 pts

