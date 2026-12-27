#!/bin/bash
# M2 (docs/DESIGN.md 6): the A2 baseline on MATH with Llama 3.2 3B, plus the weight-sync
# correctness rerun after the tied-LM-head fix (docs/BUILD_LOG.md 2026-12-13).
#
#   A2 = the async trainer with async.k=0 (docs/DECISIONS.md D7): trainer on GPU 0, one vLLM
#   server on GPU 1, generation and training strictly alternate. One seed: this run is
#   the pilot that fixes the E1-a target (90% of A2's final MATH-500 accuracy) before
#   the M3 main runs. Analyse it with
#     python -m pts.analysis.m3_async results/m2/<gpu>      # prints the target to freeze
#   and the sync rerun with
#     python -m pts.analysis.m2_sync                        # reads results/m2_sync*/
#
# Run on the cluster login node from the repo root:
#   bash scripts/run_m2.sh h100            # full weights (default on h100/h200)
#   bash scripts/run_m2.sh l40s            # LoRA (forced on L40S)
#   DRY_RUN=1 bash scripts/run_m2.sh h100  # print the sbatch lines only
#   SKIP_SYNC=1 ...                        # A2 only
# Job ids go to results/m2/jobs.txt.
set -euo pipefail
GPU=${1:-h100}
MILESTONE=m2
source "$(dirname "$0")/ext1_common.sh"

# A2, seed 0 (k=0; sync.method/pause_mode are irrelevant at k=0: nothing is in flight
# during a push). Correction: the trainer default seq_mis (TRL's sequence mask), which at
# k=0 only absorbs vLLM-vs-trainer numerics.
train m2_a2_s0 2 $RES/a2_k0/seed0 --set seed=0 --set async.k=0

# Weight-sync microbenchmark rerun with the tied LM head sent (correctness rerun pending
# in docs/BUILD_LOG.md). A new campaign directory, so the pre-fix numbers stay as evidence.
if [[ ${SKIP_SYNC:-0} != 1 ]]; then
  for model in 1b 3b; do
    JOB_TIME=01:30:00 submit m2_sync_$model 2 results/m2_sync_v2/$GPU/$model pts.bench.m2_sync --model $model \
      --out results/m2_sync_v2/$GPU/$model
  done
fi
