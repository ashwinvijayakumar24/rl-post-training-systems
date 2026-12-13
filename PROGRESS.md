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
