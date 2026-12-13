#!/usr/bin/env bash
# Serve one Sabha role with Ollama: the engine for GPUs vLLM has no kernels for (Kaggle's P100, compute 6.0)
# and for sessions with no GPU at all (Colab and Kaggle TPU or CPU runtimes). OpenAI-compatible at
# http://127.0.0.1:PORT/v1 with the model named after the role, exactly like a vLLM server of research/serve.sh,
# so the hub, the crew and the research agents need no change. Ollama itself listens on PORT+10000; on PORT a
# small shim (ollama_dialect.py) turns vLLM's thinking switch into Ollama's. A keep-alive loop restarts either.
#
# usage: ollama_serve.sh ROLE PORT TAG CTX GPUS     GPUS: "0", "0,1" or "cpu"
#        ollama_serve.sh stop ROLE
# env:   SABHA_DATA, SABHA_LOGS, SABHA_RUN, OLLAMA_DIR, SLOTS (parallel requests, default 2 on a GPU and 1 on the CPU)
# Paths follow the box (box_env passes SABHA_DATA / SABHA_LOGS / SABHA_RUN); by hand, the platform decides.
if [ -n "${SABHA_DATA:-}" ]; then DATA=$SABHA_DATA
elif env | grep -q '^KAGGLE_'; then DATA=/kaggle/working/sabha_data
elif env | grep -q '^COLAB_'; then DATA=/content/sabha_data
else DATA=${SABHA_BASE:-$HOME}/sabha_data; fi
LOGS=${SABHA_LOGS:-$DATA/logs}
RUN=${SABHA_RUN:-$DATA/run}
OLL=${OLLAMA_DIR:-$(dirname "$DATA")/ollama}
if [ "$1" = stop ]; then
  P=$(cat "$RUN/ollama_$2.pid" 2>/dev/null)
  [ -n "$P" ] && { kill -9 -- -"$P" 2>/dev/null; kill -9 "$P" 2>/dev/null; }
  rm -f "$RUN/ollama_$2.pid"
  exit 0
fi
mkdir -p "$LOGS" "$RUN" "$OLL"
ROLE=$1 PORT=$2 TAG=$3 CTX=${4:-16384} GPUS=${5:-0}
LOG=$LOGS/$ROLE.ollama.log
echo $$ > "$RUN/ollama_$ROLE.pid"
say() { echo "[ollama $ROLE $(date +%H:%M:%S)] $*" >> "$LOG"; }

# One install for every role (two roles can start together on a two-GPU box), into Sabha's own folder: no
# system paths, so it also works when Kaggle's root disk turns read-only. Releases ship as .tar.zst; without
# the zstd tool, Python's zstandard unpacks them.
unzst() {
  if command -v zstd > /dev/null 2>&1; then zstd -dc; return; fi
  python3 -c "import sys, zstandard; zstandard.ZstdDecompressor().copy_stream(sys.stdin.buffer, sys.stdout.buffer)"
}
install() {
  [ -x "$OLL/bin/ollama" ] && { OLLAMA_BIN=$OLL/bin/ollama; return 0; }
  command -v ollama > /dev/null 2>&1 && { OLLAMA_BIN=$(command -v ollama); return 0; }
  say "installing Ollama into $OLL (one time, about a minute)"
  if ! command -v zstd > /dev/null 2>&1 && ! python3 -c "import zstandard" 2> /dev/null; then
    apt-get install -y -qq zstd >> "$LOG" 2>&1 || python3 -m pip install -q zstandard >> "$LOG" 2>&1
  fi
  curl -fsSL https://ollama.com/download/ollama-linux-amd64.tar.zst | unzst | tar -x -C "$OLL" 2>> "$LOG"
  [ -x "$OLL/bin/ollama" ] && { OLLAMA_BIN=$OLL/bin/ollama; return 0; }
  curl -fsSL https://ollama.com/download/ollama-linux-amd64.tgz 2> /dev/null | tar -xz -C "$OLL" 2> /dev/null  # older releases
  [ -x "$OLL/bin/ollama" ] && { OLLAMA_BIN=$OLL/bin/ollama; return 0; }
  return 1
}
exec 9> "$OLL/.install.lock"
flock 9
install || { say "FAILED: could not install Ollama (see the lines above); retrying in 60 s"; sleep 60; exit 1; }
flock -u 9
say "ollama $("$OLLAMA_BIN" --version 2>/dev/null | tail -1)"

IPORT=$((PORT + 10000))
export OLLAMA_HOST=127.0.0.1:$IPORT OLLAMA_MODELS=$OLL/models OLLAMA_CONTEXT_LENGTH=$CTX OLLAMA_KEEP_ALIVE=-1
export OLLAMA_MAX_LOADED_MODELS=1 OLLAMA_NOPRUNE=1
# The first answer on a new GPU JIT-compiles some CUDA kernels (about 3 min on a T4): keep them in Sabha's
# folder (not /root, which goes read-only on Kaggle) and big enough that a restart does not compile again.
export CUDA_CACHE_PATH=$OLL/cuda-cache CUDA_CACHE_MAXSIZE=2147483647
if [ "$GPUS" = cpu ]; then
  export CUDA_VISIBLE_DEVICES=-1 OLLAMA_NUM_PARALLEL=${SLOTS:-1}
  say "serving $TAG on the CPU ($(nproc) cores), ${CTX} context, port $PORT"
else
  export CUDA_VISIBLE_DEVICES=$GPUS OLLAMA_NUM_PARALLEL=${SLOTS:-2}
  say "serving $TAG on GPU $GPUS, ${CTX} context, port $PORT"
fi
api() { curl -s -m "${2:-900}" "http://127.0.0.1:$IPORT/api/$1" "${@:3}"; }
( while true; do python3 "$(dirname "$0")/ollama_dialect.py" "$PORT" "$IPORT" >> "$LOG" 2>&1; sleep 2; done ) &

ready=0
while true; do
  # Request lines ([GIN]) are dropped: the supervisor polls every few seconds and would bury the progress.
  "$OLLAMA_BIN" serve > >(grep --line-buffered -v '\[GIN\]' >> "$LOG") 2>&1 &
  SP=$!
  for _ in $(seq 60); do api version 3 > /dev/null && break; sleep 1; done
  if [ $ready = 0 ]; then
    "$OLLAMA_BIN" rm "$ROLE" > /dev/null 2>&1  # a role name left by an earlier run would read as ready before this one loads
    say "downloading $TAG"
    "$OLLAMA_BIN" pull "$TAG" 2>&1 | tr '\r' '\n' | grep -v '^\s*$' | awk 'NR % 40 == 1 || /success|error|Error/' >> "$LOG"
    say "loading $TAG into memory (first answer warms it up)"
    api generate 900 -d "{\"model\":\"$TAG\",\"prompt\":\"Hi\",\"stream\":false,\"options\":{\"num_predict\":1}}" > /dev/null
    # The role's model last, with its context baked in (newer Ollama picks a small VRAM-based default and
    # would cut long agent prompts): the supervisor counts the role as up once this name exists.
    printf 'FROM %s\nPARAMETER num_ctx %s\n' "$TAG" "$CTX" > "$RUN/ollama_$ROLE.Modelfile"
    "$OLLAMA_BIN" create "$ROLE" -f "$RUN/ollama_$ROLE.Modelfile" 2>&1 | sed 's/\x1b\[[0-9;?]*[a-zA-Z]//g' | tail -1 >> "$LOG" \
      && api generate 600 -d "{\"model\":\"$ROLE\",\"prompt\":\"Hi\",\"stream\":false,\"options\":{\"num_predict\":1}}" > /dev/null
    if curl -s -m 5 "http://127.0.0.1:$PORT/api/tags" | grep -q "\"$ROLE:"; then  # through the shim, as the hub sees it
      ready=1; say "ready: $ROLE = $TAG"
    else
      say "not ready yet (download or load failed); retrying in 15 s"
      kill $SP 2>/dev/null; wait $SP 2>/dev/null; sleep 15; continue
    fi
  fi
  wait $SP
  say "ollama exited ($?); restarting in 5 s"
  sleep 5
done
