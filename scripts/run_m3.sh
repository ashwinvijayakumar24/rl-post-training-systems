#!/bin/bash
# M3 (docs/DESIGN.md 4.4, 6): the staleness x correction sweep on MATH, Llama 3.2 3B, 2 GPUs per
# run (1 trainer + 1 vLLM server), plus the headline arms at 3 seeds.
#
#   sweep (default):
#     A2  = async.k=0, seeds 0 1 2                                -> $RES/a2_k0/seed{0,1,2}
#     A4  = k in {1,2,4,8} x correction in {none, tis, mis}, seed 0 -> $RES/k<k>_<corr>/seed0
#           none = no correction; tis = truncated IS (cap 2);
#           mis  = decoupled PPO + masked IS, token band [0.5, 5]
#     A3  (one-step off-policy) = the k=1 cells: same code path, admission bound 1.
#   headline ARM: seeds 1 and 2 of one sweep cell (seed 0 is the sweep run), chosen from
#     the sweep BEFORE looking at the 3-seed comparison, e.g. headline k2_mis.
#
# Then: python -m pts.analysis.m3_async results/m3/<tag> --headline <arm> --target-acc 0.493 --target-reward 0.558
# (targets frozen in docs/DECISIONS.md D14)
#
#   bash scripts/run_m3.sh h100                    # sweep
#   bash scripts/run_m3.sh h100 headline k2_mis    # 3-seed headline arm
#   DRY_RUN=1 bash scripts/run_m3.sh h100          # print the sbatch lines only
# Job ids go to results/m3/jobs.txt. All runs use the same GPU type (D8).
set -euo pipefail
GPU=${1:-h100}
WHAT=${2:-sweep}
MILESTONE=m3
source "$(dirname "$0")/ext1_common.sh"

case $WHAT in
  sweep)
    for seed in 0 1 2; do
      train m3_a2_s$seed 2 $RES/a2_k0/seed$seed --set seed=$seed --set async.k=0
    done
    for k in 1 2 4 8; do
      for corr in none tis mis; do
        train m3_k${k}_${corr}_s0 2 $RES/k${k}_${corr}/seed0 --set seed=0 --set async.k=$k \
          --set loss.correction=$corr
      done
    done
    ;;
  headline)
    ARM=${3:?usage: run_m3.sh GPU headline k<k>_<correction>}
    [[ $ARM =~ ^k([0-9]+)_(none|tis|mis|seq_mis|seq_tis)$ ]] || { echo "arm must look like k2_mis" >&2; exit 1; }
    k=${BASH_REMATCH[1]}; corr=${BASH_REMATCH[2]}
    for seed in 1 2; do
      train m3_${ARM}_s$seed 2 $RES/$ARM/seed$seed --set seed=$seed --set async.k=$k --set loss.correction=$corr
    done
    ;;
  *) echo "usage: run_m3.sh GPU [sweep | headline ARM]" >&2; exit 1 ;;
esac
