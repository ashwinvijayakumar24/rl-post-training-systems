#!/bin/bash
# M1 done-when: 100-step GSM8K runs of A1 (our loop) and A0 (TRL reference) overlap
# within seed noise on training reward and held-out accuracy. 3 seeds each, all on one
# GPU type. Run on the cluster login node from the repo root:
#   bash scripts/run_m1.sh l40s     # or h100 / h200
set -euo pipefail
GPU=${1:-l40s}
case $GPU in
  l40s) R="--partition=gpu-l40s --gres=gpu:l40s:1 --cpus-per-task=4 --mem=64G" ;;
  h100) R="--partition=gpu-h100 --gres=gpu:h100:1 --cpus-per-task=8 --mem=96G" ;;
  h200) R="--partition=gpu-h200 --gres=gpu:h200:1 --cpus-per-task=8 --mem=96G" ;;
esac
Q="--qos=embers $R --time=01:30:00"
for seed in 0 1 2; do
  out=results/m1/$GPU/a1/seed$seed
  sbatch --parsable $Q --job-name=a1_s$seed scripts/slurm/job.sbatch pts.train.grpo_sync \
    --config configs/a1_gsm8k.yaml --out $out --set seed=$seed --set rollout.gpu_memory_utilization=0.15
  sbatch --parsable $Q --job-name=a0_s$seed scripts/slurm/a0_trl.sbatch results/m1/$GPU/a0/seed$seed $seed 100
done
