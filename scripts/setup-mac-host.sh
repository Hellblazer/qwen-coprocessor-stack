#!/usr/bin/env bash
# Build llama.cpp with Metal and check for the Qwen model on the M4 Max.
# Models come only through scripts/ops/provenance/provenance.py (RDR-016); this script downloads none.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MODELS_DIR="$ROOT/models"

# Override HF_FILE to use a different model file that is already in MODELS_DIR.
HF_FILE="${HF_FILE:-Qwen3.6-27B-UD-Q6_K_XL.gguf}"
MODEL_PATH="$MODELS_DIR/$HF_FILE"

if [[ "$(uname -s)" != "Darwin" || "$(uname -m)" != "arm64" ]]; then
  echo "[!] This script targets Apple Silicon. For the Linux/Vulkan box use setup-strix-halo.sh"
  exit 1
fi

echo "[*] Checking Homebrew dependencies..."
command -v brew >/dev/null || { echo "[!] Homebrew required: https://brew.sh"; exit 1; }
brew list cmake >/dev/null 2>&1 || brew install cmake

LLAMA_DIR="${LLAMA_DIR:-$HOME/src/llama.cpp}"
if [ ! -d "$LLAMA_DIR" ]; then
  echo "[*] Cloning llama.cpp -> $LLAMA_DIR"
  mkdir -p "$(dirname "$LLAMA_DIR")"
  git clone https://github.com/ggerganov/llama.cpp "$LLAMA_DIR"
fi
( cd "$LLAMA_DIR" && git pull --ff-only origin master 2>/dev/null || true )

echo "[*] Building llama.cpp with Metal..."
cmake -S "$LLAMA_DIR" -B "$LLAMA_DIR/build" \
  -DGGML_METAL=ON \
  -DLLAMA_BUILD_TESTS=OFF \
  -DCMAKE_BUILD_TYPE=Release
cmake --build "$LLAMA_DIR/build" -j"$(sysctl -n hw.ncpu)" --target llama-server

echo "[*] Resolving model..."
mkdir -p "$MODELS_DIR"
if [ -f "$MODEL_PATH" ]; then
  echo "[+] Already present: $MODEL_PATH ($(du -h "$MODEL_PATH" | cut -f1))"
else
  echo "[!] Model not present: $MODEL_PATH"
  echo "    This script does not download models. Get the file through the provenance tool"
  echo "    (scripts/ops/provenance/provenance.py, see docs/MODEL_PROVENANCE.md), then run this again."
  exit 1
fi

cat <<EOF

[+] Mac host ready.
    llama-server : $LLAMA_DIR/build/bin/llama-server
    model        : $MODEL_PATH

Next: ./scripts/start-stack.sh
EOF
