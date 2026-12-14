# M3: async arms vs A2 on MATH, `results/m3/h200`

## Status

- a2_k0/seed 0: finished.
- not started: results/m3/h200/a2_k0/seed1 (job 17127248, m3_a2_s1): no run.json
- not started: results/m3/h200/a2_k0/seed2 (job 17127249, m3_a2_s2): no run.json
- not started: results/m3/h200/k1_none/seed0 (job 17127250, m3_k1_none_s0): no run.json
- not started: results/m3/h200/k1_tis/seed0 (job 17127251, m3_k1_tis_s0): no run.json
- not started: results/m3/h200/k1_mis/seed0 (job 17127252, m3_k1_mis_s0): no run.json
- not started: results/m3/h200/k2_none/seed0 (job 17127253, m3_k2_none_s0): no run.json
- not started: results/m3/h200/k2_tis/seed0 (job 17127254, m3_k2_tis_s0): no run.json
- not started: results/m3/h200/k2_mis/seed0 (job 17127255, m3_k2_mis_s0): no run.json
- not started: results/m3/h200/k4_none/seed0 (job 17127256, m3_k4_none_s0): no run.json
- not started: results/m3/h200/k4_tis/seed0 (job 17127257, m3_k4_tis_s0): no run.json
- not started: results/m3/h200/k4_mis/seed0 (job 17127258, m3_k4_mis_s0): no run.json
- not started: results/m3/h200/k8_none/seed0 (job 17127259, m3_k8_none_s0): no run.json
- not started: results/m3/h200/k8_tis/seed0 (job 17127261, m3_k8_tis_s0): no run.json
- not started: results/m3/h200/k8_mis/seed0 (job 17127262, m3_k8_mis_s0): no run.json

## Targets

- acc: 0.4930 (given (frozen before the main runs))
- reward: 0.5580 (given)

A2 arm: `a2_k0`. Headline async arm: `None` (no async arm).

## Learning

Accuracy: MATH-500 strict, final checkpoint, seeds pooled, 95% bootstrap CI over problems. Diff vs A2: paired bootstrap. Time to target: training wall clock (hours), mean over seeds that reached it.

| arm | k | corr | seeds | final acc % | vs A2 (pts) | to target acc: h | GPU-h | reached | to target reward: h | reward last 10 |
|---|---|---|---|---|---|---|---|---|---|---|
| a2_k0 | 0 | seq_mis | 1/1 | 50.4 [46.0, 54.8] | - | 0.20 | 0.41 | 1/1 | 0.28 | 0.628 |

## Speed and utilization

| arm | median step s | wait s | train s | sync s | samples/s | tokens/s per rollout GPU | steps/h | trainer idle | rollout blocked (upper bound on idle) |
|---|---|---|---|---|---|---|---|---|---|
| a2_k0 | 23.7 | 8.4 | 15.0 | 0.110 | 10.90 | 5320 | 153.2 | 0.359 | 1.157 |

## Off-policy health

| arm | staleness mean | histogram (versions behind: groups) | dropped-stale rate | sampler KL est | masked token frac | mean IS weight |
|---|---|---|---|---|---|---|
| a2_k0 | 0.00 | 0: 3200 | 0.0000 | 0.0002 | 0.0151 | 0.929 |

## Staleness x correction: final accuracy %

| k | seq_mis |
|---|---|
| 0 | 50.4 |

Sweep cells are 1 seed unless the seeds column says otherwise.

## Claims

### E1-a

> The async system reaches the target at least 1.4x faster in wall clock than A2 on the same 2 GPUs, with final MATH-500 accuracy within the A2 confidence interval.

**Verdict: pending: headline async arm has no runs.**

(no evidence yet)

### E1-b

> At k = 8, decoupled PPO with masked IS loses less held-out accuracy than no correction.

**Verdict: pending: no k=8 arm with correction mis, none.**

(no evidence yet)

