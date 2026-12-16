#!/bin/bash
# Shared by scripts/run_m2.sh, run_m3.sh and run_m4.sh (Extension 1, docs/DESIGN.md 4.4).
# Sourced, not run. Sets up resources for one GPU type and defines `submit`.
#
#   GPU      h100 | h200 | l40s. Every arm of one comparison uses this one type (D8).
#   MODE     full (H100/H200: full-weight 3B needs an 80 GB trainer GPU, fp32 weights +
#            grads + Adam = 51 GB) or lora (the only option on a 48 GB L40S: LoRA r16,
#            adapter sync, LR 1e-5, ~10x the full-weight LR as "LoRA Without Regret"
#            recommends). Results of the two modes go to different directories.
#   DRY_RUN=1  print every sbatch command instead of submitting (no manifest written).
#
# Every job: QOS embers only (D11), an explicit --gres=gpu:<type>:<n> (embers ignores
# --partition otherwise and once gave us a V100), 8 h wall (the embers limit), and
# time_limit_s=21600 so training stops cleanly after 6 h and the remaining 2 h cover
# server start-up, checkpoint saves and the post-training MATH-500 evaluations.
set -euo pipefail

GPU=${GPU:?set GPU}
MILESTONE=${MILESTONE:?set MILESTONE}
case $GPU in
  h100|h200) MODE=${MODE:-full}; CPG=8; MPG=80 ;;
  l40s) MODE=${MODE:-lora}; CPG=4; MPG=64 ;;  # L40S nodes allow at most 4 CPUs per GPU
  *) echo "GPU must be h100, h200 or l40s" >&2; exit 1 ;;
esac
if [[ $GPU == l40s && $MODE == full ]]; then
  echo "full-weight 3B does not fit a 48 GB L40S trainer; use MODE=lora" >&2; exit 1
fi

# One directory per GPU type (and mode), so no analysis ever mixes GPU types.
TAG=$GPU; [[ $MODE == lora ]] && TAG=${GPU}_lora
RES=results/$MILESTONE/$TAG
MANIFEST=results/$MILESTONE/jobs.txt

CONFIG=configs/math_async.yaml
EVAL_STEPS="[10,20,30,40,50,60,70,80,90,100]"  # time-to-target resolution: 10 steps
TIME_LIMIT_S=${TIME_LIMIT_S:-21600}
COMMON=(--set model=3b --set grpo.max_steps=100 --set "eval.at_steps=$EVAL_STEPS" --set time_limit_s=$TIME_LIMIT_S)
if [[ $MODE == lora ]]; then
  COMMON+=(--set policy=lora --set sync.method=adapter --set grpo.learning_rate=1e-5)
fi

# Nodes whose GPUs were seen thermally throttling (pts/obs/gpu_telemetry.py): on
# 2026-12-14 both H200s of atl1-1-02-014-9-0 ran at 345-645 MHz (max 1980) at 86-89 C,
# reason "SW thermal slowdown", which tripled step time. Override with EXCLUDE_NODES=.
EXCLUDE_NODES=${EXCLUDE_NODES-atl1-1-02-014-9-0}

slurm_resources() {  # $1 = number of GPUs
  local n=$1
  echo "--qos=embers --partition=gpu-$GPU --gres=gpu:$GPU:$n --cpus-per-task=$((CPG * n)) --mem=$((MPG * n))G --time=${JOB_TIME:-08:00:00}${EXCLUDE_NODES:+ --exclude=$EXCLUDE_NODES}"
}

# Preemption. Checkpoint/resume support in the trainers and job script is being added
# concurrently by another change (docs/DECISIONS.md D12, scripts/slurm/job.sbatch): on SIGTERM
# (preemption) or SIGUSR1 (wall limit near), job.sbatch submits a continuation job and
# the trainer checkpoints into <out>/resume/ and exits 75; the continuation resumes there.
# --requeue: requested for this; D12 found embers uses PreemptMode=CANCEL, so it never
#   actually requeues, but it is harmless.
# --signal=B:USR1@<lead>: USR1 to the batch shell <lead> s before the 8 h wall limit. The
#   brief asked for 600 s; D12 sets 900 s (finish a step + write a 3B full-weight
#   checkpoint) and job.sbatch gives continuations 900 s, so 900 is the default here.
#   Override with SIGNAL_LEAD=600.
# PTS_SBATCH_ARGS: the exact resource flags, so continuations request the same GPU type
#   and count (job.sbatch reuses them instead of reconstructing them from squeue).
SIGNAL_LEAD=${SIGNAL_LEAD:-900}
PREEMPT=(--requeue --signal=B:USR1@$SIGNAL_LEAD)

# submit NAME NGPU OUT_DIR MODULE [module args...]
submit() {
  local name=$1 ngpu=$2 out=$3; shift 3
  local res="$(slurm_resources "$ngpu") --job-name=$name"
  local cmd=(sbatch --parsable $res "${PREEMPT[@]}" scripts/slurm/job.sbatch "$@")
  if [[ ${DRY_RUN:-0} == 1 ]]; then
    printf '%q ' "${cmd[@]}"; echo
    return
  fi
  mkdir -p logs "$(dirname "$MANIFEST")"
  [[ -s $MANIFEST ]] || printf '# job_id\tjob_name\tout_dir\tgpu\tgpus\tsubmitted\n' > "$MANIFEST"
  local jid
  jid=$(PTS_SBATCH_ARGS="$res" PTS_SIGNAL="B:USR1@$SIGNAL_LEAD" "${cmd[@]}")
  printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$jid" "$name" "$out" "$GPU" "$ngpu" "$(date -Is)" >> "$MANIFEST"
  echo "$name: job $jid -> $out"
}

# train NAME NGPU OUT_DIR [--set ...]: one grpo_async run on MATH with the common settings.
train() {
  local name=$1 ngpu=$2 out=$3; shift 3
  submit "$name" "$ngpu" "$out" pts.train.grpo_async --config $CONFIG --out "$out" "${COMMON[@]}" "$@"
}
