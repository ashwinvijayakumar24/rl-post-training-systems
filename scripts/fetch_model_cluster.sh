#!/bin/bash
# Download a gated HF model on the cluster login node with resumable curl, retrying until
# every file is complete. Large single downloads on the login node get killed partway
# (grpo-rollout-profiling DECISIONS), so each retry resumes with `curl -C -`.
# Files land in $STORE/models/<name>/ (a plain directory; pts.paths.model_dir checks it).
#   setsid nohup bash scripts/fetch_model_cluster.sh meta-llama/Llama-3.2-1B-Instruct > logs/fetch_1b.log 2>&1 < /dev/null &
set -uo pipefail
MODEL=${1:?model id}
STORE=$HOME/ps-simpliearn-0
DEST=$STORE/models/${MODEL#*/}
TOKEN=$(cat "$HOME/.cache/huggingface/token")
mkdir -p "$DEST"
API=https://huggingface.co/api/models/$MODEL
FILES=$(curl -sf -H "Authorization: Bearer $TOKEN" "$API" | python3 -c "
import json,sys
for s in json.load(sys.stdin)['siblings']:
    f=s['rfilename']
    if '/' not in f and (f.endswith('.json') or f.endswith('.safetensors')): print(f)")
[ -n "$FILES" ] || { echo "could not list files"; exit 1; }
for f in $FILES; do
  url=https://huggingface.co/$MODEL/resolve/main/$f
  size=$(curl -sfIL -H "Authorization: Bearer $TOKEN" "$url" | grep -i '^x-linked-size\|^content-length' | tail -1 | awk '{print $2}' | tr -d '\r')
  for attempt in $(seq 1 200); do
    have=$(stat -c %s "$DEST/$f" 2>/dev/null || echo 0)
    [ "$have" = "$size" ] && break
    curl -sfL -C - -H "Authorization: Bearer $TOKEN" -o "$DEST/$f" "$url" || sleep 2
  done
  echo "$f $(stat -c %s "$DEST/$f") / $size"
done
touch "$DEST/FETCH_OK"; echo FETCH_DONE
