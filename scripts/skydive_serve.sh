#!/usr/bin/env bash
# Supervisor for Sabha Skydive's llama.cpp server (docs/SKYDIVE.md sections 2 & 8).
# Keeps exactly ONE llama-server alive under a flock lock, verifies GET /health returns HTTP 200 with
# status "ok", and restarts with exponential backoff on death.
#
# usage:
#   skydive_serve.sh GGUF MMPROJ [PORT] [NGPUS] [CTX]
#   skydive_serve.sh stop
#
# env:
#   LCPP                   path to llama-server (default $SKYDIVE_ROOT/llama.cpp/build/bin/llama-server)
#   SKYDIVE_ROOT           scratch root (default /tmp/skydive)
#   SABHA_LOGS, SABHA_RUN  log and pid/lock directories
#   SKYDIVE_ALIAS          served alias (default holo4)
#   SKYDIVE_PORT           listen port (default 8090)
#   SKYDIVE_GPUS           number of GPUs (default 2; 1 omits split flags)
#   SKYDIVE_TENSOR_SPLIT   tensor split ratio for >=2 GPUs (default 1,1)
#   SKYDIVE_CTX            context size (default 32768)
#   SKYDIVE_SLOTS          parallel slots -np (default 1)
#   SKYDIVE_IMAGE_MIN_TOKENS  vision tokens per screenshot at least (default 1024: Qwen-VL grounding needs it)
#   SKYDIVE_HEALTH_INTERVAL seconds between health polls (default 15)
#   SKYDIVE_LOAD_TIMEOUT   seconds to wait for initial load (default 900)
#   LD_LIBRARY_PATH, CUDA_CACHE_PATH, CUDA_CACHE_MAXSIZE  set by sabha/box.py (llama_env): the release build's
#                          libraries in front of the platform path, and a kernel cache big enough to keep
set -u

SKYDIVE_ROOT=${SKYDIVE_ROOT:-/tmp/skydive}
LOGDIR=${SABHA_LOGS:-${SABHA_DATA:-/kaggle/working/sabha_data}/logs}
RUNDIR=${SABHA_RUN:-${SABHA_DATA:-/kaggle/working/sabha_data}/run}
mkdir -p "$LOGDIR" "$RUNDIR" 2>/dev/null || {
  LOGDIR="$SKYDIVE_ROOT/logs"
  RUNDIR="$SKYDIVE_ROOT/run"
  mkdir -p "$LOGDIR" "$RUNDIR"
}

SUP_PID="$RUNDIR/skydive_serve.pid"
LLAMA_PID="$RUNDIR/skydive_llama.pid"
HEALTH_FILE="$RUNDIR/skydive_llama.health"
LOCK_FILE="$RUNDIR/skydive_serve.lock"

kill_pg() {
  local pid=$1
  [ -n "$pid" ] || return 0
  kill -TERM -- -"$pid" 2>/dev/null || true
  kill -TERM "$pid" 2>/dev/null || true
  for _ in 1 2 3 4 5; do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 0.5
  done
  kill -9 -- -"$pid" 2>/dev/null || true
  kill -9 "$pid" 2>/dev/null || true
}

if [ "${1:-}" = "stop" ]; then
  SP=$(cat "$SUP_PID" 2>/dev/null || true)
  LP=$(cat "$LLAMA_PID" 2>/dev/null || true)
  [ -n "$SP" ] && kill_pg "$SP"
  [ -n "$LP" ] && kill_pg "$LP"
  rm -f "$SUP_PID" "$LLAMA_PID" "$HEALTH_FILE"
  exit 0
fi

GGUF=${1:-}
MMPROJ=${2:-}
PORT=${3:-${SKYDIVE_PORT:-8090}}
NGPUS=${4:-${SKYDIVE_GPUS:-2}}
CTX=${5:-${SKYDIVE_CTX:-32768}}
ALIAS=${SKYDIVE_ALIAS:-holo4}
SLOTS=${SKYDIVE_SLOTS:-1}
SPLIT=${SKYDIVE_TENSOR_SPLIT:-1,1}
IMAGE_MIN_TOKENS=${SKYDIVE_IMAGE_MIN_TOKENS:-1024}
LCPP=${LCPP:-$SKYDIVE_ROOT/llama.cpp/build/bin/llama-server}
HEALTH_INTERVAL=${SKYDIVE_HEALTH_INTERVAL:-15}
LOAD_TIMEOUT=${SKYDIVE_LOAD_TIMEOUT:-900}
LOG="$LOGDIR/holo4.llamacpp.log"

say() { echo "[skydive_serve $(date +%H:%M:%S)] $*" >> "$LOG"; }

if [ -z "$GGUF" ] || [ -z "$MMPROJ" ]; then
  echo "usage: $0 GGUF MMPROJ [PORT] [NGPUS] [CTX]" >&2
  exit 2
fi

# Single-instance guarantee: hold an exclusive non-blocking flock for the lifetime of this supervisor.
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  say "another skydive_serve.sh already holds $LOCK_FILE; exiting"
  exit 0
fi

echo $$ > "$SUP_PID"

CHILD_PID=""
cleanup() {
  if [ -n "$CHILD_PID" ]; then
    kill_pg "$CHILD_PID"
  fi
  LP=$(cat "$LLAMA_PID" 2>/dev/null || true)
  [ -n "$LP" ] && [ "$LP" != "$CHILD_PID" ] && kill_pg "$LP"
  rm -f "$SUP_PID" "$LLAMA_PID" "$HEALTH_FILE"
}
trap cleanup EXIT TERM INT

health_ok() {
  local out code body
  out=$(curl -s -m 8 -w '\n%{http_code}' "http://127.0.0.1:$PORT/health" 2>/dev/null) || return 1
  code=${out##*$'\n'}
  body=${out%$'\n'*}
  [ "$code" = "200" ] || return 1
  printf '%s' "$body" | grep -Eq '"status"[[:space:]]*:[[:space:]]*"ok"'
}

ARGS=(
  -m "$GGUF"
  --mmproj "$MMPROJ"
  --alias "$ALIAS"
  --host 127.0.0.1
  --port "$PORT"
  -ngl 999
)
if [ "$NGPUS" -ge 2 ] 2>/dev/null; then
  ARGS+=(--split-mode layer --tensor-split "$SPLIT")
fi
ARGS+=(
  -c "$CTX"
  -np "$SLOTS"
  -fa on
  --jinja
  --reasoning-format deepseek
  --image-min-tokens "$IMAGE_MIN_TOKENS"
  --metrics
)

BACKOFF=5
MAX_BACKOFF=60

while true; do
  OLD=$(cat "$LLAMA_PID" 2>/dev/null || true)
  if [ -n "$OLD" ]; then
    kill_pg "$OLD"
    rm -f "$LLAMA_PID"
    sleep 2
  fi

  say "launch $LCPP ${ARGS[*]}"
  echo "$(date +%s) loading" > "$HEALTH_FILE"
  setsid "$LCPP" "${ARGS[@]}" >> "$LOG" 2>&1 &
  CHILD_PID=$!
  echo "$CHILD_PID" > "$LLAMA_PID"

  up=0
  miss=0
  t0=$(date +%s)
  while kill -0 "$CHILD_PID" 2>/dev/null; do
    sleep "$HEALTH_INTERVAL"
    kill -0 "$CHILD_PID" 2>/dev/null || break
    if health_ok; then
      if [ "$up" = "0" ]; then
        say "READY after $(( $(date +%s) - t0 )) s (port $PORT, alias $ALIAS)"
        up=1
        BACKOFF=5
      fi
      miss=0
      echo "$(date +%s) ok" > "$HEALTH_FILE"
    else
      if [ "$up" = "1" ]; then
        miss=$((miss + 1))
      elif [ $(( $(date +%s) - t0 )) -gt "$LOAD_TIMEOUT" ]; then
        say "load timeout after ${LOAD_TIMEOUT}s without /health 200 ok; killing $CHILD_PID"
        miss=3
      fi
      if [ "$miss" -ge 3 ]; then
        say "unhealthy ($miss misses), killing process group $CHILD_PID"
        kill_pg "$CHILD_PID"
        break
      fi
    fi
  done

  wait "$CHILD_PID" 2>/dev/null
  rc=$?
  CHILD_PID=""
  rm -f "$LLAMA_PID"
  echo "$(date +%s) down" > "$HEALTH_FILE"
  say "llama-server exited rc=$rc; restarting in ${BACKOFF}s"
  sleep "$BACKOFF"
  BACKOFF=$((BACKOFF * 2))
  if [ "$BACKOFF" -gt "$MAX_BACKOFF" ]; then
    BACKOFF=$MAX_BACKOFF
  fi
done
