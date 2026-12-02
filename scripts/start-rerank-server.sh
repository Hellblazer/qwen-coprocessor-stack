#!/usr/bin/env bash
# Start a local reranker-only llama-server (default port 8082).
#
# Loads a cross-encoder reranker (default: bge-reranker-v2-m3) and
# exposes /v1/rerank. Coexists with the main chat llama-server on :8080
# and the embed server on :8081.
#
# Wire to the supervisor by adding a backend entry with
# `"modality": "rerank"` to ~/.qwen-coprocessor-stack/config.json
# pointing at http://localhost:8082/v1.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOGS="$ROOT/logs"
mkdir -p "$LOGS/gpu"

# The Mac keepalive hands over the GGUF path its RDR-016 gate checked. Read before .env is sourced, so .env cannot set it.
GATED_GGUF="${QWEN_GATED_GGUF:-}"
GATED_LLAMA_BIN="${QWEN_GATED_LLAMA_BIN:-}"
# The address to bind (bead wwqt). The keepalive hands over its MAC_BIND_HOST; read before .env is sourced, so it wins over .env.
ENV_BIND_HOST="${MAC_BIND_HOST:-}"

if [ -f "$ROOT/.env" ]; then
  # shellcheck disable=SC1091
  set -a; . "$ROOT/.env"; set +a
fi

# Bind address (bead wwqt): 127.0.0.1 unless MAC_BIND_HOST says otherwise. The server takes any request with no authentication, and
# every client is on this machine (config.json backends use http://localhost:<port>), so it listens on loopback by default.
# MAC_BIND_HOST=0.0.0.0 opens it to the LAN. Only these three values stand, the same set as keepalive-mac.sh's mac_bind_check:
# the health probes below use localhost, so a server bound to another address would read as dead. Anything else is refused.
# `localhost` binds the IPv6 loopback (::1) only on this Mac (llama-server b12649), so 127.0.0.1 clients are refused: use 127.0.0.1.
# The environment's value wins over .env; an empty one counts as unset, so .env (then the default) decides.
BIND_HOST="${ENV_BIND_HOST:-${MAC_BIND_HOST:-127.0.0.1}}"
case "$BIND_HOST" in
  127.0.0.1|localhost|0.0.0.0) ;;
  *) echo "[!] MAC_BIND_HOST=$BIND_HOST is not 127.0.0.1, localhost or 0.0.0.0; refusing to start."
     echo "    The health checks use localhost, so a server bound to any other address would look dead."
     exit 1 ;;
esac

# llama-server: LLAMA_BIN if set; else LLAMA_DIR/build/bin/llama-server (a source build) if LLAMA_DIR is set; else the path the
# keepalive gated (QWEN_GATED_LLAMA_BIN, which it asked provenance.py for, bounded); else, for a manual run, the manifested release
# archive that `scripts/ops/provenance/provenance.py install-runtime --id $LLAMA_RUNTIME_ID` installed under
# ~/.qwen-coprocessor-stack/runtimes (RDR-016, bead 7mks). Only that one passes the keepalive's gate. The keepalive runs this script
# synchronously, so the interpreter is never run here on its path, and in a manual run it is bounded: a python blocked by macOS TCC
# would otherwise hang the loop (bead b1y).
LLAMA_RUNTIME_ID="${LLAMA_RUNTIME_ID:-llama.cpp@b12649-macos-arm64}"
if [ -z "${LLAMA_BIN:-}" ]; then
  if [ -n "${LLAMA_DIR:-}" ]; then
    LLAMA_BIN="$LLAMA_DIR/build/bin/llama-server"
  elif [ -n "$GATED_LLAMA_BIN" ]; then
    LLAMA_BIN="$GATED_LLAMA_BIN"
  else
    PY_TIMEOUT="${QWEN_PROV_PY_TIMEOUT:-20}"
    case "$PY_TIMEOUT" in ''|*[!0-9]*|0) PY_TIMEOUT=20 ;; esac
    PYTHON="${PYTHON:-$(command -v /opt/homebrew/bin/python3 2>/dev/null || command -v python3 2>/dev/null || echo python3)}"
    py_rc=0
    LLAMA_BIN="$(/usr/bin/perl -e 'alarm shift; exec @ARGV' "$PY_TIMEOUT" "$PYTHON" "$ROOT/scripts/ops/provenance/provenance.py" runtime-path \
      --manifest "${PROV_MANIFEST:-$ROOT/models/MANIFEST.json}" --id "$LLAMA_RUNTIME_ID" \
      --runtimes-dir "$HOME/.qwen-coprocessor-stack/runtimes")" || py_rc=$?
    if [ "$py_rc" -ne 0 ] || [ -z "$LLAMA_BIN" ]; then
      if [ "$py_rc" -eq 142 ]; then
        echo "[!] looking up the llama-server path for $LLAMA_RUNTIME_ID timed out after ${PY_TIMEOUT}s: $PYTHON is probably blocked by macOS TCC (grant Full Disk Access to Homebrew's Python.app)."
      else
        echo "[!] no llama-server path for $LLAMA_RUNTIME_ID (see the provenance tool's message above)."
      fi
      exit 1
    fi
  fi
fi
# Models live outside the repo (keeps the plugin source tree small enough for
# a directory-source marketplace install). Override MODELS_DIR to relocate;
# the legacy in-repo $ROOT/models is used as a fallback if a file exists there.
MODELS_DIR="${MODELS_DIR:-$HOME/.qwen-coprocessor-stack/models}"
RERANK_FILE="${RERANK_FILE:-bge-reranker-v2-m3-Q8_0.gguf}"
RERANK_PATH="$MODELS_DIR/$RERANK_FILE"
[ -f "$RERANK_PATH" ] || { [ -f "$ROOT/models/$RERANK_FILE" ] && RERANK_PATH="$ROOT/models/$RERANK_FILE"; }
RERANK_ALIAS="${RERANK_ALIAS:-bge-reranker-v2-m3}"
RERANK_PORT="${RERANK_PORT:-8082}"

# Refuse to run any llama-server other than the one that was gated (an .env that set LLAMA_BIN or LLAMA_DIR).
if [ -n "$GATED_LLAMA_BIN" ] && [ "$LLAMA_BIN" != "$GATED_LLAMA_BIN" ]; then
  echo "[!] the keepalive gated $GATED_LLAMA_BIN but this script would run $LLAMA_BIN; refusing to start."
  exit 1
fi

# Refuse to load any file other than the one that was gated (an .env that moved MODELS_DIR or the file name).
if [ -n "$GATED_GGUF" ] && [ "$RERANK_PATH" != "$GATED_GGUF" ]; then
  echo "[!] the keepalive gated $GATED_GGUF but this script would load $RERANK_PATH; refusing to start."
  exit 1
fi

[ -x "$LLAMA_BIN" ] || {
  echo "[!] llama-server not found at $LLAMA_BIN."
  echo "    Install the manifested runtime: scripts/ops/provenance/provenance.py install-runtime --id $LLAMA_RUNTIME_ID"
  echo "    (docs/MODEL_PROVENANCE.md). A source build needs LLAMA_DIR set and is not manifested."
  exit 1
}
[ -f "$RERANK_PATH" ] || {
  echo "[!] Reranker model not present at $RERANK_PATH."
  echo "    Get it through the provenance tool (manifest entry bge-reranker-v2-m3-gguf-q8_0@3093af03):"
  echo "    scripts/ops/provenance/provenance.py, see docs/MODEL_PROVENANCE.md."
  exit 1
}

PIDFILE="$LOGS/llama-rerank.pid"
# The pid in the pidfile being alive is NOT evidence this service is up. A pid written
# days ago gets recycled by the OS, and `kill -0` then succeeds against a stranger. That
# happened (qwen-coprocessor-stack-jh3): the rerank pidfile held 1464, by then a WebKit
# networking process, so this guard reported "already running" and exited 0 without
# starting anything for 24540 consecutive keepalive cycles while :8082 stayed down.
# The port is the only authoritative answer to "is it serving", so ask the port.
if curl -sf --max-time 5 "http://localhost:$RERANK_PORT/health" >/dev/null 2>&1; then
  echo "[+] llama-server (rerank) already serving :$RERANK_PORT"
else
  echo "[*] Starting llama-server (rerank) on $BIND_HOST:$RERANK_PORT ..."
  # --reranking implies --embedding + --pooling rank (llama.cpp flag
  # surface). Most cross-encoder GGUFs need this to expose /v1/rerank.
  "$LLAMA_BIN" \
    -m "$RERANK_PATH" \
    --alias "$RERANK_ALIAS" \
    --reranking \
    -ngl 99 \
    -c 8192 \
    --port "$RERANK_PORT" --host "$BIND_HOST" \
    > "$LOGS/gpu/llama-rerank.log" 2>&1 &
  echo $! > "$PIDFILE"

  WAIT_SECS="${RERANK_HEALTH_WAIT_SECS:-120}"
  echo "[*] Waiting up to ${WAIT_SECS}s for rerank server health..."
  deadline=$(( $(date +%s) + WAIT_SECS ))
  while true; do
    if curl -sf "http://localhost:$RERANK_PORT/health" >/dev/null; then
      echo "[+] rerank server healthy"
      break
    fi
    if ! kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
      echo "[!] rerank server died during startup"
      tail -n 30 "$LOGS/gpu/llama-rerank.log"
      exit 1
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
      echo "[!] timeout after ${WAIT_SECS}s"
      tail -n 30 "$LOGS/gpu/llama-rerank.log"
      exit 1
    fi
    sleep 2
  done
fi

cat <<EOF

[+] rerank server up at http://localhost:$RERANK_PORT.

Smoke-test the endpoint directly:

    curl -s http://localhost:$RERANK_PORT/v1/rerank \\
      -H 'Content-Type: application/json' \\
      -d '{
        "model":"$RERANK_ALIAS",
        "query":"what is a panda?",
        "documents":["the giant panda is a bear","pancakes are fluffy"]
      }' | jq

Wire it to the supervisor by adding to ~/.qwen-coprocessor-stack/config.json:

    {
      "id": "rerank-local",
      "url": "http://localhost:$RERANK_PORT/v1",
      "model": "$RERANK_ALIAS",
      "tier": "local",
      "capacity": "fast",
      "modality": "rerank"
    }
EOF
