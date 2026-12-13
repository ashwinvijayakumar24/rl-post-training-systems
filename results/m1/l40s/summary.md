# M1: A1 (our loop) vs A0 (TRL) on GSM8K, `results/m1/l40s`

| arm | seeds | held-out strict | lenient | format | reward (last 20) | median step s |
|---|---|---|---|---|---|---|
| a0 | 3 | 0.562 ± 0.010 | 0.560 ± 0.008 | 0.995 ± 0.004 | 0.697 ± 0.033 | 3.828 ± 0.013 |
| a1 | 3 | 0.530 ± 0.025 | 0.528 ± 0.024 | 0.992 ± 0.002 | 0.736 ± 0.004 | 3.177 ± 0.038 |

A1 - A0 held-out strict (paired bootstrap over 200 problems, seeds ['seed0', 'seed1', 'seed2'] pooled): -0.032 [-0.067, +0.003]
Reward gap (last 20 steps): +0.039; larger seed range: 0.075
**Overlap within seed noise: True**
