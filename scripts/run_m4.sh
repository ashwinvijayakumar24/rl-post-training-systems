#!/bin/bash
# M4 (docs/DESIGN.md 4.4, 6): rollout scaling (A5), sync method end to end (A6), in-flight weight
# swap (A7). Each is compared with the M3 headline arm on the SAME GPU type, which is
# also A6's "packed" cell and A7's "pause-keep" cell, so they are not rerun here.
#
#   A5  headline config with 3 rollout GPUs (4 GPUs)  -> $RES/a5_<arm>_r3/seed<s>
#       A2 on the same 4 GPUs (k=0, 3 rollout GPUs)   -> $RES/a2_k0_r3/seed<s>
#   A6  headline config with per-tensor sync          -> $RES/a6_<arm>_unpacked/seed<s>
#       headline config with LoRA + adapter sync      -> $RES/a6_<arm>_adapter/seed<s>
#       (LoRA changes the policy too, so its learning curve differs for that reason;
#        its sync cost is the comparison)
#   A7  headline config, pause_mode=wait (drain in-flight requests, then swap)
#                                                     -> $RES/a7_<arm>_wait/seed<s>
#       vs the headline (pause_mode=keep: in-flight requests continue on new weights)
#       vs the A6 adapter arm (in-flight requests finish on their old adapter).
#
# Then: python -m pts.analysis.m4_scaling results/m4/<tag> --m3 results/m3/<tag> --headline <arm>
#
#   bash scripts/run_m4.sh h100 k2_mis
#   SEEDS="0 1 2" bash scripts/run_m4.sh h100 k2_mis    # default: seed 0 only
#   DRY_RUN=1 bash scripts/run_m4.sh h100 k2_mis
# Job ids go to results/m4/jobs.txt.
set -euo pipefail
GPU=${1:-h100}
ARM=${2:?usage: run_m4.sh GPU HEADLINE_ARM (e.g. k2_mis, from M3)}
MILESTONE=m4
source "$(dirname "$0")/ext1_common.sh"
[[ $ARM =~ ^k([0-9]+)_(none|tis|mis|seq_mis|seq_tis)$ ]] || { echo "arm must look like k2_mis" >&2; exit 1; }
k=${BASH_REMATCH[1]}; corr=${BASH_REMATCH[2]}
HEAD=(--set async.k=$k --set loss.correction=$corr)

for seed in ${SEEDS:-0}; do
  S=(--set seed=$seed)
  # A5: 1 trainer GPU + 3 rollout GPUs (GPUs 1..3, one vLLM server each), and A2 on the same 4 GPUs.
  train m4_a5_${ARM}_s$seed 4 $RES/a5_${ARM}_r3/seed$seed "${S[@]}" "${HEAD[@]}" --set async.rollout_gpus=3
  train m4_a2_r3_s$seed 4 $RES/a2_k0_r3/seed$seed "${S[@]}" --set async.k=0 --set async.rollout_gpus=3
  if [[ $MODE == full ]]; then
    # A6: per-tensor NCCL broadcast (the packed 1 GB cell is the M3 headline).
    train m4_a6_unpacked_s$seed 2 $RES/a6_${ARM}_unpacked/seed$seed "${S[@]}" "${HEAD[@]}" --set sync.method=unpacked
    # A6/A7: LoRA policy, adapter sync; in-flight requests finish on their own adapter.
    train m4_a6_adapter_s$seed 2 $RES/a6_${ARM}_adapter/seed$seed "${S[@]}" "${HEAD[@]}" \
      --set policy=lora --set sync.method=adapter --set grpo.learning_rate=1e-5
    # A7: drain in-flight requests before every push.
    train m4_a7_wait_s$seed 2 $RES/a7_${ARM}_wait/seed$seed "${S[@]}" "${HEAD[@]}" --set sync.pause_mode=wait
  else
    echo "MODE=lora: A6 per-tensor/bucketed and A7 keep/wait need full-weight training (80 GB GPU); skipped" >&2
  fi
done
