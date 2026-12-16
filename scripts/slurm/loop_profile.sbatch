#!/bin/bash
# Single-turn M6 training, a few steps, with the event loop instrumented, for two source
# trees on the same node: $BEFORE, then $AFTER. Writes $OUT/{before,after}/.
#SBATCH --job-name=pts_loopprof
#SBATCH --account=paceship-simpliearn
#SBATCH --qos=embers
#SBATCH --partition=gpu-h200
#SBATCH --gres=gpu:h200:2
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=16
#SBATCH --mem=160G
#SBATCH --time=01:15:00
#SBATCH --output=logs/%x-%j.out
set -uo pipefail
STORE=$HOME/ps-simpliearn-0
MAIN=$STORE/rl-post-training-systems
: "${BEFORE:?}" "${AFTER:?}" "${OUT:?}"
ARM=${ARM:-single}
STEPS=${STEPS:-12}
for side in before after; do
  [ $side = before ] && tree=$BEFORE || tree=$AFTER
  echo "=== $side: $tree on $(hostname) at $(date -Is)"
  # job.sbatch sets up the environment; run as a plain script it does not resubmit
  REPO=$tree PTS_RESUBMIT=0 bash "$tree/scripts/slurm/job.sbatch" pts.bench.loop_profile \
    --profile-out "$OUT/$side/profile.json" --config configs/code_$ARM.yaml --out "$OUT/$side" \
    --set seed=0 --set model=Llama-3.2-3B-Instruct-pts-sft \
    --set data.pass_rate_file=$MAIN/results/m6/filter/pass_rates.jsonl \
    --set grpo.max_steps=$STEPS --set eval.at_steps=[] --set eval.canaries=false --set eval.limit=2
done
