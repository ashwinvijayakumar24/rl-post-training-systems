#!/bin/bash
# Arm A0: the TRL GRPOTrainer reference, using the GRPO study's own instrumented trainer
# (grpo-rollout-profiling, rlstudy.train) unchanged, on Llama 3.2 1B, then the study's
# held-out evaluator on the saved model. Same data files and hyperparameters as A1.
#   sbatch scripts/slurm/a0_trl.sbatch results/m1/a0/seed0 0 100
#SBATCH --job-name=a0trl
#SBATCH --account=paceship-simpliearn
#SBATCH --qos=inferno
#SBATCH --partition=gpu-h100
#SBATCH --gres=gpu:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=96G
#SBATCH --time=01:30:00
#SBATCH --output=logs/%x-%j.out
set -euo pipefail
OUT=${1:?out dir}; SEED=${2:-0}; STEPS=${3:-100}
STORE=$HOME/ps-simpliearn-0
REPO=$STORE/rl-post-training-systems
OLD=$STORE/grpo-rollout-profiling
PY=$STORE/envs/grpo/bin/python
MODEL=$STORE/models/Llama-3.2-1B-Instruct
export HF_HOME=$STORE/.hf_cache HF_HUB_OFFLINE=1 TOKENIZERS_PARALLELISM=false PYTHONUNBUFFERED=1
export VLLM_CACHE_ROOT=$STORE/.vllm_cache TRITON_CACHE_DIR=$STORE/.triton_cache
module load cuda/12.9.1
export PATH="$(dirname "$PY"):$PATH"
cd "$OLD"
mkdir -p "$REPO/$OUT"
echo "job $SLURM_JOB_ID on $(hostname) at $(date -Is); old repo sha $(git rev-parse HEAD); new repo sha $(git -C $REPO rev-parse HEAD)"
nvidia-smi --query-gpu=name,memory.total --format=csv
"$PY" -m rlstudy.train --config configs/baseline.yaml --out "$REPO/$OUT/train" \
  --set model=$MODEL --set seed=$SEED --set grpo.max_steps=$STEPS --set save_final_to=$REPO/$OUT/final --set rollout.max_model_len=4096
"$PY" -m rlstudy.evaluate --model "$REPO/$OUT/final" --out "$REPO/$OUT/eval" --label "A0 seed$SEED"
rm -rf "$REPO/$OUT/final"   # 2.5 GB; the eval results and traces are what we keep
echo JOB_DONE
