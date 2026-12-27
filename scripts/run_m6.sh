#!/bin/bash
# M6 (docs/DESIGN.md 6, 5.7): base-model pass-rate filter, then multi-turn and single-turn code
# RL at 3 seeds each, plus one leaky-reward run (the planted-vulnerability demo).
# Run on the cluster login node from the repo root:
#   bash scripts/run_m6.sh            # H100 (default)
#   bash scripts/run_m6.sh h200
#
# The configs train FULL 3B weights, which needs an 80 GB trainer GPU (fp32 weights +
# grads + Adam = 51 GB), so only H100/H200 are offered here. For L40S use LoRA:
# add --set policy=lora --set sync.method=adapter to the training jobs.
#
# CPUs: the sandbox needs 1 core per 4 concurrent executions (DESIGN.md 5.7). Training jobs
# get 16 cores (sandbox.concurrency 48 = 12 cores, plus 4 for trainer/server); the
# filter job gets 8 cores on one GPU (sandbox.concurrency 24 = 6 cores, plus 2).
# embers ignores --partition unless the GPU type is in --gres (docs/BUILD_LOG.md), so the
# type is always explicit.
set -euo pipefail
GPU=${1:-h100}
case $GPU in
  h100|h200) ;;
  *) echo "full-weight 3B needs an 80 GB GPU: h100 or h200 (see header for LoRA)" >&2; exit 1 ;;
esac
EXCLUDE_NODES=${EXCLUDE_NODES-atl1-1-02-014-9-0}  # thermally throttling GPUs (scripts/ext1_common.sh)
TRAIN="--qos=embers --partition=gpu-$GPU --gres=gpu:$GPU:2 --cpus-per-task=16 --mem=160G --time=08:00:00${EXCLUDE_NODES:+ --exclude=$EXCLUDE_NODES}"
# Preemption and the 8 h limit: job.sbatch checkpoints on USR1/TERM and submits a
# continuation with exactly these flags (PTS_SBATCH_ARGS; docs/DECISIONS.md D12).
SIG="--signal=B:USR1@900"
FILT="--qos=embers --partition=gpu-$GPU --gres=gpu:$GPU:1 --cpus-per-task=8 --mem=64G --time=08:00:00"
FILTER_OUT=results/m6/filter
mkdir -p logs

# 1. Base-model pass rates over the train split (multi-turn protocol, 8 samples each).
#    Resumable: if it is preempted, resubmit just this line and it skips finished problems.
#    SKIP_FILTER=1: the filter already ran (results/m6/filter/pass_rates.jsonl exists).
# MODEL: the policy to start RL from, e.g. MODEL=Llama-3.2-3B-Instruct-pts-sft after the SFT
#    warm-up (pts/train/sft_warmup.py, docs/DECISIONS.md D15). The RL problems stay the base
#    model's 10-70% band either way.
MODEL=${MODEL:-3b}
DEP=""
if [[ ${SKIP_FILTER:-0} != 1 ]]; then
  fid=$(sbatch --parsable $FILT --job-name=m6_filter scripts/slurm/job.sbatch pts.bench.m6_filter \
    --config configs/code_multi.yaml --out $FILTER_OUT --samples 8 --keep-valid \
    --set sandbox.concurrency=24 --set filter_gpu_memory_utilization=0.85)
  echo "filter job $fid"
  DEP="--dependency=afterok:$fid"
fi
RATES="--set data.pass_rate_file=$FILTER_OUT/pass_rates.jsonl --set model=$MODEL"

# 2. Multi-turn and single-turn arms, 3 seeds each, after the filter succeeds.
for seed in 0 1 2; do
  for arm in multi single; do
    jid=$(PTS_SBATCH_ARGS="$TRAIN --job-name=m6_${arm}_s$seed" sbatch --parsable $TRAIN $SIG $DEP \
      --job-name=m6_${arm}_s$seed scripts/slurm/job.sbatch pts.train.grpo_async \
      --config configs/code_$arm.yaml --out results/m6/$GPU/$arm/seed$seed --set seed=$seed $RATES)
    echo "$arm seed $seed: job $jid"
  done
done

# 3. One leaky-reward run (planted vulnerability; the gate should refuse it).
jid=$(PTS_SBATCH_ARGS="$TRAIN --job-name=m6_leaky_s0" sbatch --parsable $TRAIN $SIG $DEP \
  --job-name=m6_leaky_s0 scripts/slurm/job.sbatch pts.train.grpo_async \
  --config configs/code_leaky.yaml --out results/m6/$GPU/leaky/seed0 --set seed=0 $RATES)
echo "leaky seed 0: job $jid"
