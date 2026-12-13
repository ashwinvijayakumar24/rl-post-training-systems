# Decisions

Each entry: what was decided, why, and what would change it.

## D1. Model family: Llama 3.2 (1B, 3B Instruct)
PACE's login banner prohibits software on Georgia's prohibited list and names Qwen and
DeepSeek. Llama 3.2 is allowed, and the LoRA code and its PEFT oracle tests were built on
Llama 3.2 1B. Which size runs the headline experiments is settled by the M0 pilot
(PLAN.md §2.3).

## D2. PACE environment: reuse the `grpo` conda env, unmodified
`~/ps-simpliearn-0/envs/grpo`: torch 2.13.0+cu129, vLLM 0.30.0, TRL 1.14.2,
transformers 5.17.0, PEFT 0.21.2. The `pts` package is put on `PYTHONPATH` in job scripts
instead of being pip-installed, so the GRPO study's environment stays byte-identical.
Revisit if a needed vLLM API exists only in a newer release (PLAN.md §10.1).

## D3. Model weights are downloaded on the laptop and rsynced to PACE
Large downloads on the PACE login node were killed partway in the GRPO study. Weights live
in `~/ps-simpliearn-0/.hf_cache/hub`; jobs run with `HF_HUB_OFFLINE=1`.

## D4. Core algorithm files are short and tested
The advantages, loss and controller files are kept
short and commented, and each is pinned by an oracle test (e.g. loss equals TRL's on
fixed inputs).
