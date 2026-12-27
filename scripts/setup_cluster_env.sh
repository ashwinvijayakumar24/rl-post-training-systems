#!/bin/bash
# Build the `grpo` Python environment on a cluster login node (compute nodes have limited
# internet). Everything on the cluster was wiped on 2026-12-16, so this rebuilds it from the
# versions pinned in docs/DECISIONS.md and pyproject.toml.
#
#   mkdir -p logs && (setsid nohup bash scripts/setup_cluster_env.sh > logs/setup_env.log 2>&1 < /dev/null &)
#
# Uses mamba: on 2026-12-25 `conda create` sat on "Collecting package metadata" for over
# 25 minutes while mamba finished in a few. Ends with SETUP_DONE on success.
set -euo pipefail

STORE=$HOME/ps-simpliearn-0
ENV_PREFIX=${ENV_PREFIX:-$STORE/envs/grpo}
export PIP_CACHE_DIR=$HOME/scratch/pip_cache
VLLM_WHEEL=https://github.com/vllm-project/vllm/releases/download/v0.30.0/vllm-0.30.0+cu129-cp38-abi3-manylinux_2_28_x86_64.whl

cd "$(dirname "$0")/.."
if [[ ! -x "$ENV_PREFIX/bin/python" ]]; then
    module load mamba/1.4.9
    mamba create -y -q -p "$ENV_PREFIX" python=3.12
fi
PY="$ENV_PREFIX/bin/python"
PIP=("$PY" -m pip install --no-input -q)

"${PIP[@]}" --upgrade pip
# torch first, from the cu129 index, so vLLM does not pull a cu130 build from PyPI.
"${PIP[@]}" torch==2.13.0 --index-url https://download.pytorch.org/whl/cu129
"${PIP[@]}" "$VLLM_WHEEL" --extra-index-url https://download.pytorch.org/whl/cu129
"${PIP[@]}" trl==1.14.2 transformers==5.17.0 accelerate==1.15.0 peft==0.21.2 datasets==5.0.1 \
    safetensors nvidia-ml-py pyyaml aiohttp math-verify==0.9.0 matplotlib pytest pytest-asyncio
"${PIP[@]}" -e . --no-deps

"$PY" -m pip check || echo "WARNING: pip check reported conflicts (see above)"
"$PY" - <<'PYEOF'
import importlib.metadata as md
import torch
print("torch", torch.__version__, "built for CUDA", torch.version.cuda)
assert torch.version.cuda.startswith("12.9"), "torch is not the cu129 build"
for lib in ("vllm", "trl", "transformers", "accelerate", "peft", "datasets"):
    print(lib, md.version(lib))
PYEOF
"$PY" -m compileall -q "$ENV_PREFIX/lib" > /dev/null || true
echo SETUP_DONE
