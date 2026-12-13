#!/usr/bin/env bash
# Serve one Sabha role with Ollama: the engine for GPUs vLLM has no kernels for (Kaggle's P100, compute 6.0)
# and for sessions with no GPU at all (Colab and Kaggle TPU or CPU runtimes). OpenAI-compatible at
# http://127.0.0.1:PORT/v1 with the model named after the role, exactly like a vLLM server of research/serve.sh,
# so the hub, the crew and the research agents need no change. A keep-alive loop: if Ollama dies, it restarts.
#
# usage: ollama_serve.sh ROLE PORT TAG CTX GPUS     GPUS: "0", "0,1" or "cpu"
#        ollama_serve.sh stop ROLE
# env:   SABHA_BASE, SABHA_LOGS, SABHA_RUN, SLOTS (parallel requests, default 2 on a GPU and 1 on the CPU)
BASE=${SABHA_BASE:-$(for d in /kaggle/working /content "$HOME"; do [ -d "$d" ] && { echo "$d"; break; }; done)}
LOGS=${SABHA_LOGS:-$BASE/sabha_data/logs}
RUN=${SABHA_RUN:-$BASE/sabha_data/run}
OLL=$BASE/ollama
mkdir -p "$LOGS" "$RUN" "$OLL"
if [ "$1" = stop ]; then
  P=$(cat "$RUN/ollama_$2.pid" 2>/dev/null)
  [ -n "$P" ] && { kill -9 -- -"$P" 2>/dev/null; kill -9 "$P" 2>/dev/null; }
  rm -f "$RUN/ollama_$2.pid"
  exit 0
fi
ROLE=$1 PORT=$2 TAG=$3 CTX=${4:-16384} GPUS=${5:-0}
LOG=$LOGS/$ROLE.ollama.log
echo $$ > "$RUN/ollama_$ROLE.pid"
say() { echo "[ollama $ROLE $(date +%H:%M:%S)] $*" >> "$LOG"; }

# One install for every role (two roles can start together on a two-GPU box).
install() {
  command -v ollama >/dev/null 2>&1 && { OLLAMA_BIN=$(command -v ollama); return 0; }
  [ -x "$OLL/bin/ollama" ] && { OLLAMA_BIN=$OLL/bin/ollama; return 0; }
  say "installing Ollama (one time, about a minute)"
  if curl -fsSL https://ollama.com/install.sh | sh >> "$LOG" 2>&1 && command -v ollama >/dev/null 2>&1; then
    OLLAMA_BIN=$(command -v ollama)
    return 0
  fi
  say "the install script failed; unpacking the release archive into $OLL"
  for f in ollama-linux-amd64.tar.zst ollama-linux-amd64.tgz; do
    case $f in
      *.zst) command -v zstd >/dev/null 2>&1 || continue
             curl -fsSL "https://ollama.com/download/$f" | zstd -dc | tar -x -C "$OLL" 2>> "$LOG" ;;
      *) curl -fsSL "https://ollama.com/download/$f" | tar -xz -C "$OLL" 2>> "$LOG" ;;
    esac
    [ -x "$OLL/bin/ollama" ] && { OLLAMA_BIN=$OLL/bin/ollama; return 0; }
  done
  return 1
}
exec 9> "$OLL/.install.lock"
flock 9
install || { say "FAILED: could not install Ollama"; exit 1; }
flock -u 9
say "ollama $("$OLLAMA_BIN" --version 2>/dev/null | tail -1)"

export OLLAMA_HOST=127.0.0.1:$PORT OLLAMA_MODELS=$OLL/models OLLAMA_CONTEXT_LENGTH=$CTX OLLAMA_KEEP_ALIVE=-1
export OLLAMA_MAX_LOADED_MODELS=1 OLLAMA_NOPRUNE=1
if [ "$GPUS" = cpu ]; then
  export CUDA_VISIBLE_DEVICES=-1 OLLAMA_NUM_PARALLEL=${SLOTS:-1}
  say "serving $TAG on the CPU ($(nproc) cores), ${CTX} context, port $PORT"
else
  export CUDA_VISIBLE_DEVICES=$GPUS OLLAMA_NUM_PARALLEL=${SLOTS:-2}
  say "serving $TAG on GPU $GPUS, ${CTX} context, port $PORT"
fi
api() { curl -s -m "${2:-900}" "http://127.0.0.1:$PORT/api/$1" "${@:3}"; }

ready=0
while true; do
  "$OLLAMA_BIN" serve >> "$LOG" 2>&1 &
  SP=$!
  for _ in $(seq 60); do api version 3 > /dev/null && break; sleep 1; done
  if [ $ready = 0 ]; then
    say "downloading $TAG"
    "$OLLAMA_BIN" pull "$TAG" 2>&1 | tr '\r' '\n' | grep -v '^\s*$' | awk 'NR % 40 == 1 || /success|error|Error/' >> "$LOG"
    say "loading $TAG into memory (first answer warms it up)"
    api generate 900 -d "{\"model\":\"$TAG\",\"prompt\":\"Hi\",\"stream\":false,\"options\":{\"num_predict\":1}}" > /dev/null
    # The role's name last: the supervisor counts the role as up once this name exists.
    "$OLLAMA_BIN" cp "$TAG" "$ROLE" >> "$LOG" 2>&1 && api generate 300 -d "{\"model\":\"$ROLE\",\"prompt\":\"Hi\",\"stream\":false,\"options\":{\"num_predict\":1}}" > /dev/null
    if api tags 5 | grep -q "\"$ROLE:"; then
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
