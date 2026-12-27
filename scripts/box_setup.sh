#!/usr/bin/env bash
# Box setup for Colab / Kaggle. Safe to re-run: every step checks before it installs.
#   1. Node >= 24.9      (DeepSeek Harness needs it; skipped in --worker mode)
#   2. dsh, pinned       (skipped in --worker mode)
#   3. vLLM in its own venv at /opt/vllm, linked as /usr/local/bin/vllm (skipped in --no-vllm mode)
#   4. Drive/Desk Python tools (skipped in --worker mode)
# Usage: bash scripts/box_setup.sh [--no-vllm] [--worker]
# Optional fast-boot cache: set SABHA_CACHE_DIR (or attach Kaggle dataset /kaggle/input/sabha-cache)
# containing vllm-venv.tar.zst / vllm-venv.tar.gz and/or wheels/ to slash cold-boot time.
# Last line printed is SETUP_OK or SETUP_FAIL <what>.
set -u
export PATH=/usr/local/bin:$PATH
TMPD="${TMPDIR:-/tmp}"
mkdir -p "$TMPD" 2>/dev/null || TMPD="/kaggle/working/tmp"
mkdir -p "$TMPD" 2>/dev/null || true
DSH_VERSION="${DSH_VERSION:-0.2.1-rc.5}"
VLLM_SPEC="${VLLM_SPEC:-vllm==0.33.0}"  # 0.34.0 (2026-11) fails on T4: its FlashInfer JIT norm kernel does not link (sm75)
WANT_VLLM=1
WORKER=0
for arg in "$@"; do
  [ "$arg" = "--no-vllm" ] && WANT_VLLM=0
  [ "$arg" = "--worker" ] && WORKER=1
done

CACHE="${SABHA_CACHE_DIR:-}"
if [ -z "$CACHE" ] && [ -d /kaggle/input/sabha-cache ]; then
  CACHE=/kaggle/input/sabha-cache
fi

say() { echo "[setup $(date +%H:%M:%S)] $*"; }
fail() { echo "SETUP_FAIL $*"; exit 1; }
node_ok() {
  command -v node >/dev/null 2>&1 && node -e \
    "const [a,b]=process.versions.node.split('.').map(Number);process.exit(a>24||(a===24&&b>=9)?0:1)"
}

if [ "$WORKER" = 1 ]; then
  say "worker mode: skipping Node 24, dsh and Drive/Desk packages (GPU model server only)"
else
  if node_ok; then
    say "node $(node -v) is new enough"
  else
    say "installing Node 24 (found: $(node -v 2>/dev/null || echo none))"
    command -v npm >/dev/null 2>&1 || apt-get -qq install -y nodejs npm >/dev/null 2>&1
    npm i -g n >/dev/null 2>&1 || fail "npm i -g n"
    n 24 >/dev/null 2>&1 || fail "n 24"
    hash -r
    node_ok || fail "node is still $(node -v 2>/dev/null) after install"
    say "node $(node -v)"
  fi

  if command -v dsh >/dev/null 2>&1; then
    say "dsh already installed: $(command -v dsh)"
  else
    say "installing dsh $DSH_VERSION"
    npm i -g "@deepseek-ai/dsh@$DSH_VERSION" >"$TMPD/dsh_install.log" 2>&1 || { tail -20 "$TMPD/dsh_install.log"; fail "dsh install"; }
    command -v dsh >/dev/null 2>&1 || fail "dsh not on PATH after install"
    say "dsh: $(command -v dsh)"
  fi
fi

if [ "$WORKER" != 1 ]; then
  # Install PDF rendering + extraction immediately (~3s) so as-is PDF paper reading works before vLLM finishes
  python3 -c "import pymupdf" 2>/dev/null || python3 -c "import fitz" 2>/dev/null || pip install -q --only-binary=:all: pymupdf >/dev/null 2>&1 || say "pymupdf install skipped (pypdf fallback)"
  python3 -c "import pypdf" 2>/dev/null || pip install -q pypdf >/dev/null 2>&1 || true
fi

if [ "$WANT_VLLM" = 1 ]; then
  VLLM_DIR="${SABHA_VLLM_DIR:-/opt/vllm}"
  if [ ! -x "$VLLM_DIR/bin/vllm" ] && [ ! -w /opt ]; then
    VLLM_DIR="${SABHA_DATA:-/kaggle/working/sabha_data}/vllm"
  fi
  if [ -x "$VLLM_DIR/bin/vllm" ]; then
    say "vLLM already installed at $VLLM_DIR"
  else
    if [ -n "$CACHE" ] && [ -f "$CACHE/vllm-venv.tar.zst" ] && command -v zstd >/dev/null 2>&1; then
      say "restoring cached vLLM venv from $CACHE/vllm-venv.tar.zst"
      mkdir -p "$VLLM_DIR" && tar --use-compress-program=zstd -xf "$CACHE/vllm-venv.tar.zst" -C "$VLLM_DIR" 2>/dev/null || true
    elif [ -n "$CACHE" ] && [ -f "$CACHE/vllm-venv.tar.gz" ]; then
      say "restoring cached vLLM venv from $CACHE/vllm-venv.tar.gz"
      mkdir -p "$VLLM_DIR" && tar -xzf "$CACHE/vllm-venv.tar.gz" -C "$VLLM_DIR" 2>/dev/null || true
    fi
    if [ ! -x "$VLLM_DIR/bin/vllm" ]; then
      say "installing $VLLM_SPEC into $VLLM_DIR (a few minutes)"
      command -v uv >/dev/null 2>&1 || pip install -q uv >/dev/null 2>&1 || fail "pip install uv"
      uv venv "$VLLM_DIR" --python 3.12 >/dev/null 2>&1 || fail "uv venv"
      FIND_LINKS=()
      [ -n "$CACHE" ] && [ -d "$CACHE/wheels" ] && FIND_LINKS=(--find-links "$CACHE/wheels")
      uv pip install --python "$VLLM_DIR/bin/python" "${FIND_LINKS[@]}" "$VLLM_SPEC" ninja >"$TMPD/vllm_install.log" 2>&1 \
        || { tail -20 "$TMPD/vllm_install.log"; fail "vllm install"; }
    fi
  fi
  ln -sf "$VLLM_DIR/bin/vllm" /usr/local/bin/vllm 2>/dev/null || true
  say "vllm $($VLLM_DIR/bin/python -c 'import vllm;print(vllm.__version__)' 2>/dev/null)"
fi

if [ "$WORKER" != 1 ]; then
  # the drive and desk tools (sabha/drive.py, sabha/desktools.py) run in the hub's own Python: fastexcel reads a
  # million-row sheet in seconds (Arrow); duckdb, polars, pypdf, huggingface_hub ship with the Kaggle and Colab images
  python3 -c "import fastexcel" 2>/dev/null || pip install -q fastexcel xlsxwriter >/dev/null 2>&1 || say "fastexcel install failed (openpyxl fallback)"
  python3 -c "import duckdb, polars, pypdf, huggingface_hub" 2>/dev/null || pip install -q duckdb polars pypdf huggingface_hub >/dev/null 2>&1
  python3 -c "import ddgs" 2>/dev/null || pip install -q "ddgs>=9.0" >/dev/null 2>&1 || say "ddgs install skipped (urllib fallback)"
  python3 -c "import pymupdf" 2>/dev/null || python3 -c "import fitz" 2>/dev/null || pip install -q --only-binary=:all: pymupdf >/dev/null 2>&1 || say "pymupdf install skipped (pypdf fallback)"
  python3 -c "import edge_tts" 2>/dev/null || pip install -q edge-tts >/dev/null 2>&1 || say "edge-tts install skipped (browser voice fallback)"
fi
echo SETUP_OK
