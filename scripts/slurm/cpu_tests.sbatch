#!/bin/bash
# Run CPU-only tests on a Linux compute node (the sandbox's Linux paths: user
# namespaces for network isolation, RLIMIT_AS, thread-counted RLIMIT_NPROC).
#   sbatch scripts/slurm/cpu_tests.sbatch tests/test_sandbox.py ...
#SBATCH --job-name=cputests
#SBATCH --account=paceship-simpliearn
#SBATCH --qos=embers
#SBATCH --partition=cpu-small
#SBATCH --nodes=1
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=8
#SBATCH --mem=16G
#SBATCH --time=00:20:00
#SBATCH --output=logs/%x-%j.out

set -uo pipefail
STORE=$HOME/ps-simpliearn-0
REPO=${REPO:-$STORE/rl-post-training-systems}
PY=${PY:-$STORE/envs/grpo/bin/python}
export PYTHONPATH="$REPO:$STORE/envs/pts_extra${PYTHONPATH:+:$PYTHONPATH}"
cd "$REPO"
echo "job $SLURM_JOB_ID on $(hostname) at $(date -Is); git sha $(git rev-parse HEAD)"
uname -r
unshare --user --net true && echo "unprivileged user+net namespaces: available"
"$PY" -c "from pts.sandbox.local import LocalSandbox; print('capabilities:', sorted(LocalSandbox().capabilities))"
"$PY" -m pytest -q -rs -p no:cacheprovider "$@"
