#!/bin/bash
# Run one Python module in this repo on a PACE GPU node, with the environment every job
# needs. Override resources on the sbatch command line, e.g.
#   sbatch --gres=gpu:2 --time=02:00:00 scripts/slurm/job.sbatch pts.bench.m0_pilot --model 1b
# Defaults: embers (free; never inferno, which draws on the shared group allocation:
# DECISIONS.md D11), H100 only, so numbers never mix GPU types.
#SBATCH --job-name=pts
#SBATCH --account=paceship-simpliearn
#SBATCH --qos=embers
#SBATCH --partition=gpu-h100
#SBATCH --gres=gpu:1
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=8
#SBATCH --mem=96G
#SBATCH --time=01:00:00
#SBATCH --output=logs/%x-%j.out

set -euo pipefail
MODULE=${1:?usage: sbatch job.sbatch MODULE [args]}
shift

STORE=$HOME/ps-simpliearn-0
REPO=${REPO:-$STORE/rl-post-training-systems}
PY=${PY:-$STORE/envs/grpo/bin/python}
# pts is not pip-installed into the shared grpo env (DECISIONS.md D2); extras such as
# math-verify live in an overlay directory.
export PYTHONPATH="$REPO:$STORE/envs/pts_extra${PYTHONPATH:+:$PYTHONPATH}"
export HF_HOME=${HF_HOME:-$STORE/.hf_cache}
export HF_HUB_OFFLINE=1
export TOKENIZERS_PARALLELISM=false
export PYTHONUNBUFFERED=1
export VLLM_CACHE_ROOT=$STORE/.vllm_cache
export TRITON_CACHE_DIR=$STORE/.triton_cache
# fewer fragmentation OOMs (A1 seed 2 died with 2.6 GB reserved but unallocated)
export PYTORCH_CUDA_ALLOC_CONF=${PYTORCH_CUDA_ALLOC_CONF:-expandable_segments:True}
module load cuda/12.9.1
export PATH="$(dirname "$PY"):$PATH"

cd "$REPO"
echo "job $SLURM_JOB_ID on $(hostname) at $(date -Is) qos=${SLURM_JOB_QOS:-} gpus=${CUDA_VISIBLE_DEVICES:-}"
echo "git sha: $(git rev-parse HEAD) dirty: $(git status --porcelain --untracked-files=no | wc -l)"
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv
"$PY" -m "$MODULE" "$@"
echo JOB_DONE
