#!/bin/bash
# Run one Python module in this repo on a cluster CPU node (sandbox benchmarks, data jobs).
#   sbatch --cpus-per-task=32 scripts/slurm/cpu_job.sbatch pts.bench.m5_sandbox --out ...
#SBATCH --job-name=ptscpu
#SBATCH --account=paceship-simpliearn
#SBATCH --qos=embers
#SBATCH --partition=cpu-small
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=16
#SBATCH --mem=32G
#SBATCH --time=01:00:00
#SBATCH --output=logs/%x-%j.out

set -euo pipefail
MODULE=${1:?usage: sbatch cpu_job.sbatch MODULE [args]}
shift
STORE=$HOME/ps-simpliearn-0
REPO=${REPO:-$STORE/rl-post-training-systems}
PY=${PY:-$STORE/envs/grpo/bin/python}
export PYTHONPATH="$REPO:$STORE/envs/pts_extra${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUNBUFFERED=1
cd "$REPO"
echo "job $SLURM_JOB_ID on $(hostname) at $(date -Is); cpus=$SLURM_CPUS_PER_TASK; git sha $(git rev-parse HEAD)"
lscpu | grep -E "Model name|^CPU\(s\)"
"$PY" -m "$MODULE" "$@"
