#!/bin/bash
# git pull on the cluster when committed results collide with the untracked originals that jobs
# wrote there. Each colliding file is backed up, then the pull goes ahead; afterwards the
# script reports any backed-up file whose content differs from the committed version.
set -euo pipefail
cd "${REPO:-$HOME/ps-simpliearn-0/rl-post-training-systems}"
git fetch -q
bak=$HOME/ps-simpliearn-0/pull_backups/$(date +%Y%m%d-%H%M%S)
files=$(git diff --name-only HEAD..@{u} | while read -r f; do
  [ -e "$f" ] && ! git ls-files --error-unmatch "$f" >/dev/null 2>&1 && echo "$f"; done || true)
for f in $files; do mkdir -p "$bak/$(dirname "$f")"; mv "$f" "$bak/$f"; done
git pull -q --ff-only
n=0; for f in $files; do cmp -s "$f" "$bak/$f" || { echo "DIFFERS: $f (backup in $bak)"; n=$((n+1)); }; done
echo "pulled $(git rev-parse --short HEAD); moved $(echo $files | wc -w) untracked files, $n differ"
