#!/bin/bash
# Run one Python module in this repo on a cluster GPU node, with the environment every job
# needs. Override resources on the sbatch command line, e.g.
#   sbatch --gres=gpu:2 --time=02:00:00 scripts/slurm/job.sbatch pts.bench.m0_pilot --model 1b
# Defaults: the preemptible QOS (never the charged one, which draws on the shared group allocation:
# docs/DECISIONS.md D11), H100 only, so numbers never mix GPU types.
#
# Long training runs survive preemption by SELF-RESUBMISSION (docs/DECISIONS.md D12).
# On that QOS, PreemptMode=CANCEL: a preempted job is cancelled, never requeued, so
# --requeue does not help. Instead:
#   - Preemption: Slurm sends SIGTERM and allows GraceTime (1 h on that QOS) before SIGKILL.
#   - Wall limit: Slurm sends SIGTERM only KillWait (30 s) before SIGKILL, so ask for an
#     early warning with --signal=B:USR1@<lead seconds>.
# On either signal this script (1) submits a continuation job with the same module,
# arguments and resources, held by --dependency=afterany:<this job> so the two never run
# at once, and (2) forwards the signal to the trainer, which checkpoints into
# <out>/resume/ and exits with code 75. The continuation resumes from that checkpoint.
#
# Launch a resumable training run with:
#   sbatch --time=08:00:00 --signal=B:USR1@900 [--gres=gpu:N ...] \
#       scripts/slurm/job.sbatch pts.train.grpo_async --config ... --out results/...
# --signal=B:USR1@900: "B:" sends USR1 to this batch shell only (the trainer runs in the
#   batch step, so without "B:" nobody would receive it); 900 s covers finishing a step
#   plus writing a 3B full-weight checkpoint (keep checkpoint.usr1_budget_s below it).
# --open-mode=append (set below) keeps every segment of a run in one log file.
# --requeue is optional and harmless; nothing depends on it.
#
# Resubmission is on by default for pts.train.grpo_async and pts.train.grpo_sync
# (PTS_RESUBMIT=0/1 overrides). It is skipped, and a pending continuation cancelled, when
#   - <out>/DONE exists (the run finished), or <out>/NO_RESUBMIT exists;
#   - the trainer exits 0 (finished), 3 (its restart guard refused) or any other error
#     code that is not 75 (checkpointed for resubmission) or a death by signal;
#   - PTS_RESTART (carried to each continuation) has reached PTS_MAX_RESTARTS (20).
# Each continuation is logged to <out>/resubmits.jsonl; the trainer logs each resume to
# <out>/resumes.jsonl. To stop a run for good: touch <out>/NO_RESUBMIT, then scancel
# (a plain scancel looks exactly like preemption and would be resubmitted).
# Continuations copy the resources from this job (name, partition, QOS, account, time,
# GPUs with their type, CPUs, memory, log file). Safer: the launch script exports
# PTS_SBATCH_ARGS with the exact resource flags it used, and continuations reuse them.
# PTS_SIGNAL (default B:USR1@900) is the --signal given to continuations.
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
#SBATCH --open-mode=append

set -euo pipefail
MODULE=${1:?usage: sbatch job.sbatch MODULE [args]}
shift

STORE=$HOME/ps-simpliearn-0
REPO=${REPO:-$STORE/rl-post-training-systems}
PY=${PY:-$STORE/envs/grpo/bin/python}
# pts is not pip-installed into the shared grpo env (docs/DECISIONS.md D2); extras such as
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
RESTART=${PTS_RESTART:-0}
echo "job $SLURM_JOB_ID on $(hostname) at $(date -Is) qos=${SLURM_JOB_QOS:-} gpus=${CUDA_VISIBLE_DEVICES:-} restart=$RESTART prev=${PTS_PREV_JOB:-}"
echo "git sha: $(git rev-parse HEAD) dirty: $(git status --porcelain --untracked-files=no | wc -l)"
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv

# ---- self-resubmission -------------------------------------------------------------
EXIT_REQUEUE=75
MAX_RESTARTS=${PTS_MAX_RESTARTS:-20}
case "${PTS_RESUBMIT:-auto}" in
  auto) case "$MODULE" in pts.train.grpo_async|pts.train.grpo_sync) RESUBMIT=1 ;; *) RESUBMIT=0 ;; esac ;;
  *) RESUBMIT=$PTS_RESUBMIT ;;
esac
OUT=""
prev=""
for a in "$@"; do  # the run directory, from --out DIR or --out=DIR
  [ "$prev" = "--out" ] && OUT=$a
  case "$a" in --out=*) OUT=${a#--out=} ;; esac
  prev=$a
done
[ -n "$OUT" ] || RESUBMIT=0
NEXT_JOB=""
GOT_SIGNAL=""
PID=""

continuation_args() {
  # The log file: every segment appends to the first segment's log (--open-mode=append).
  local outp
  outp=$(scontrol show job "$SLURM_JOB_ID" 2>/dev/null | grep -o 'StdOut=[^ ]*' | head -1 | cut -d= -f2- || true)
  case "${PTS_SBATCH_ARGS:-}" in *--output*) outp="" ;; esac
  if [ -n "${PTS_SBATCH_ARGS:-}" ]; then echo "$PTS_SBATCH_ARGS ${outp:+--output=$outp}"; return; fi
  # Otherwise copy this job's resources. The GPU request keeps its type (gpu:h100:2):
  # The QOS ignores --partition, so a bare gpu:2 could land on another GPU type.
  local tl gres
  tl=$(squeue -h -j "$SLURM_JOB_ID" -o %l 2>/dev/null || true)
  gres=$(squeue -h -j "$SLURM_JOB_ID" -o %b 2>/dev/null | sed -e 's#^gres[/:]##' -e 's#,gres[/:]#,#g' || true)
  case "$gres" in ""|"(null)"|N/A)
    # squeue's %b is N/A on some cluster jobs; the allocated TRES still names the type.
    gres=$(scontrol show job "$SLURM_JOB_ID" 2>/dev/null | grep -o 'gres/gpu:[a-z0-9_]*=[0-9]*' | head -1 \
           | sed -E 's#gres/gpu:([a-z0-9_]+)=([0-9]+)#gpu:\1:\2#' || true)
    [ -n "$gres" ] || gres=${SLURM_GPUS_ON_NODE:+gpu:$SLURM_GPUS_ON_NODE} ;;
  esac
  echo "--job-name=$SLURM_JOB_NAME --partition=$SLURM_JOB_PARTITION --qos=${SLURM_JOB_QOS:-embers}" \
       "--account=$SLURM_JOB_ACCOUNT --nodes=1 --ntasks=1 ${tl:+--time=$tl} ${gres:+--gres=$gres}" \
       "${SLURM_CPUS_PER_TASK:+--cpus-per-task=$SLURM_CPUS_PER_TASK}" \
       "${SLURM_MEM_PER_NODE:+--mem=${SLURM_MEM_PER_NODE}M} ${outp:+--output=$outp}"
}

to_seconds() {  # Slurm time limit ([D-]HH:MM:SS, MM:SS or MM) -> seconds; empty if unknown
  local t=$1 d=0 h=0 m=0 sec=0
  case "$t" in ""|UNLIMITED|INVALID|N/A) return ;; esac
  case "$t" in *-*) d=${t%%-*}; t=${t#*-} ;; esac
  IFS=: read -r a b c <<< "$t"
  if [ -n "$c" ]; then h=$a; m=$b; sec=$c; elif [ -n "$b" ]; then m=$a; sec=$b; else m=$a; fi
  echo $(( 10#$d * 86400 + 10#$h * 3600 + 10#$m * 60 + 10#$sec ))
}

continuation_signal() {
  # PTS_SIGNAL (default B:USR1@900), with the lead capped at a quarter of this job's time
  # limit: a 900 s lead on a 15-minute job would warn the moment it starts, and every
  # continuation would hand off after one step (found in the resume drill, 2026-12-13).
  local sig=${PTS_SIGNAL:-B:USR1@900} lead limit
  lead=${sig##*@}
  limit=$(to_seconds "$(squeue -h -j "${SLURM_JOB_ID:-0}" -o %l 2>/dev/null || true)")
  if [ -n "$limit" ] && [ "$lead" -gt $((limit / 4)) ]; then lead=$((limit / 4)); fi
  echo "${sig%@*}@$lead"
}

submit_continuation() {  # $1: why; the rest: the module's arguments
  local why=$1
  shift
  [ "$RESUBMIT" = 1 ] && [ -z "$NEXT_JOB" ] || return 0
  if [ -e "$OUT/DONE" ] || [ -e "$OUT/NO_RESUBMIT" ]; then
    echo "[job] not resubmitting: $OUT has DONE or NO_RESUBMIT"; return 0
  fi
  if [ "$RESTART" -ge "$MAX_RESTARTS" ]; then
    echo "[job] not resubmitting: restart $RESTART reached PTS_MAX_RESTARTS=$MAX_RESTARTS"; return 0
  fi
  local args next
  args=$(continuation_args)
  # A clean environment for sbatch: this job's SLURM_* variables must not leak into the
  # new job's settings. PTS_* and the paths above are carried by --export=ALL.
  # shellcheck disable=SC2046,SC2086
  next=$(env $(env | grep -o '^SLURM_[A-Za-z0-9_]*' | grep -v '^SLURM_CONF$' | sed 's/^/-u /') \
         PTS_RESTART=$((RESTART + 1)) PTS_PREV_JOB="$SLURM_JOB_ID" \
         sbatch --parsable $args --signal="$(continuation_signal)" \
         --dependency="afterany:$SLURM_JOB_ID" --export=ALL \
         "$REPO/scripts/slurm/job.sbatch" "$MODULE" "$@" 2>&1) || {
    echo "[job] resubmission FAILED: $next"; return 0; }
  NEXT_JOB=${next%%;*}
  mkdir -p "$OUT"
  printf '{"time_unix": %s, "job_id": "%s", "next_job_id": "%s", "reason": "%s", "restart": %s}\n' \
    "$(date +%s)" "$SLURM_JOB_ID" "$NEXT_JOB" "$why" "$((RESTART + 1))" >> "$OUT/resubmits.jsonl"
  echo "[job] submitted continuation $NEXT_JOB (after $SLURM_JOB_ID ends; restart $((RESTART + 1)))"
}

on_signal() {  # $1: USR1 (wall-limit warning) or TERM (preemption, wall limit, scancel)
  echo "[job] SIG$1 at $(date -Is)"
  GOT_SIGNAL=${GOT_SIGNAL:-$1}
  submit_continuation "SIG$1" ${ARGS[@]+"${ARGS[@]}"}
  [ -n "$PID" ] && kill -"$1" "$PID" 2>/dev/null || true
}

ARGS=("$@")
trap 'on_signal USR1' USR1
trap 'on_signal TERM' TERM
# In the background so the traps run while the trainer is still working (bash defers a
# trap until a foreground child exits).
# PTS_STRACE=<file>: record every signal sent inside the job (sender pid, target, signal)
# to find who stops the vLLM servers (debugging; --seccomp-bpf keeps the overhead small)
if [ -n "${PTS_STRACE:-}" ]; then
  strace -f --seccomp-bpf -qq -tt -e trace=kill,tkill,tgkill,pidfd_send_signal,rt_sigqueueinfo,rt_tgsigqueueinfo \
    -e signal=none -o "$PTS_STRACE" "$PY" -m "$MODULE" "$@" &
else
  "$PY" -m "$MODULE" "$@" &
fi
PID=$!
while true; do
  set +e
  wait "$PID"
  RC=$?
  set -e
  kill -0 "$PID" 2>/dev/null || break  # still alive: wait was interrupted by a trap
done
echo "[job] $MODULE exited with $RC at $(date -Is)"

# Preemption can break the trainer before this shell gets any signal: Slurm tears down
# the job's private /tmp first, the sandbox's working directories vanish and the trainer
# fails with an ordinary error (M6 job 17162594, during evaluation). If Slurm says the
# job is no longer simply RUNNING, or the job's /tmp is gone, treat the failure as the
# teardown's doing and resubmit. The state is not always PREEMPTED yet: job 17167750 was
# torn down (its /tmp removed, its vLLM server sent SIGTERM) with no signal to this shell
# and no PREEMPTED state 5 s later. A genuine crash leaves the job RUNNING with /tmp
# intact. The trainer's restart guard still refuses a run that keeps failing at one step.
if [ "$RC" -ne 0 ] && [ "$RC" -ne "$EXIT_REQUEUE" ] && [ "$RC" -ne 3 ] && [ -z "$GOT_SIGNAL" ] \
    && [ -n "${SLURM_JOB_ID:-}" ]; then
  sleep 5  # time for the signal to arrive, or for Slurm to record the state
  ST=$(scontrol show job "$SLURM_JOB_ID" 2>/dev/null | grep -oE "JobState=[A-Z_]+" | head -1 | cut -d= -f2)
  TMP_OK=1
  PROBE=$(mktemp -d "${PTS_TMP_PROBE:-/tmp}/pts-probe-XXXXXX" 2>/dev/null) && rmdir "$PROBE" || TMP_OK=0
  echo "[job] after exit $RC: job state ${ST:-unknown}, /tmp usable: $TMP_OK"
  if [ -n "$GOT_SIGNAL" ] || { [ -n "$ST" ] && [ "$ST" != RUNNING ]; } || [ "$TMP_OK" = 0 ]; then
    echo "[job] exit $RC while the job is being torn down (state ${ST:-?}, /tmp usable: $TMP_OK): resubmitting"
    GOT_SIGNAL=${GOT_SIGNAL:-PREEMPTED}
    RC=$EXIT_REQUEUE
  fi
fi

if [ "$RC" -eq "$EXIT_REQUEUE" ] || { [ -n "$GOT_SIGNAL" ] && [ "$RC" -gt 128 ]; }; then
  submit_continuation "exit $RC" ${ARGS[@]+"${ARGS[@]}"}  # no-op if already submitted in the trap
  if [ -n "$NEXT_JOB" ]; then
    echo "[job] handed off to job $NEXT_JOB"
    exit 0
  fi
  exit "$RC"
fi
if [ -n "$NEXT_JOB" ]; then  # finished, refused by the guard, or a real error: no continuation
  echo "[job] cancelling continuation $NEXT_JOB (exit $RC)"
  scancel "$NEXT_JOB" || true
fi
[ "$RC" -eq 0 ] && echo JOB_DONE
exit "$RC"
