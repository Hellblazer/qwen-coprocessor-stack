#!/bin/bash
# Offline test for the address start-embed-server.sh and start-rerank-server.sh bind (bead wwqt): 127.0.0.1 unless MAC_BIND_HOST
# says otherwise, MAC_BIND_HOST=0.0.0.0 and localhost accepted, any other value refused (non-zero exit, a message, no server
# started), and the environment's value wins over .env. Each script is copied into a scratch tree and run against a stub
# llama-server that records its argv and answers /health on the port it was given; no real server, model or keepalive is involved.
# Usage: bash scripts/ops/tests/test-start-bind.sh   (~30 s, needs python3 and curl). Exits non-zero if any case fails.
set -u
here=$(cd "$(dirname "$0")" && pwd)
repo="${REPO_ROOT:-$(cd "$here/../../.." && pwd)}"
tmp=$(mktemp -d)
finished=0
pids=""
cleanup() {
  for p in $pids $(cat "$tmp"/root*/logs/llama-*.pid 2>/dev/null); do kill "$p" 2>/dev/null; done   # only pids the stubs recorded
  rm -rf "$tmp"
}
trap 'rc=$?; cleanup; if [ "$finished" != 1 ]; then [ "$rc" -ne 0 ] || rc=1; echo "FAIL: the test ended before its last line (status $rc)"; fi; exit $rc' EXIT
fails=0
expect() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: want [$2] got [$3]"; fails=$((fails+1)); fi; }
has()    { if grep -qF -- "$2" "$3" 2>/dev/null; then echo "ok   $1"; else echo "FAIL $1: [$2] not in $3"; fails=$((fails+1)); fi; }

command -v python3 >/dev/null || { echo "FAIL: python3 not found"; exit 1; }
unset MAC_BIND_HOST QWEN_GATED_GGUF QWEN_GATED_LLAMA_BIN LLAMA_DIR LLAMA_BIN
export HOME="$tmp/home"; mkdir -p "$HOME" "$tmp/models"
export NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1

# stub llama-server: records argv, then answers every GET with {"status":"ok"} on --port until killed
cat > "$tmp/llama-server" <<'STUB'
#!/bin/bash
printf '%s\n' "$@" > "$STUB_ARGV"
port=0; prev=""
for a in "$@"; do [ "$prev" = "--port" ] && port=$a; prev=$a; done
exec python3 -c '
import http.server, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        b = b"{\"status\":\"ok\"}"
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
' "$port"
STUB
chmod +x "$tmp/llama-server"
: > "$tmp/models/bge-m3-Q8_0.gguf"; : > "$tmp/models/bge-reranker-v2-m3-Q8_0.gguf"

free_port() { python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])'; }
upper() { echo "$1" | tr 'a-z' 'A-Z'; }
argv_after() { grep -A1 -x -e "$1" "$ARGV" 2>/dev/null | tail -n 1; }

# new_root <kind>: a scratch tree holding a copy of the script, in $root; fresh stub argv path in $ARGV
n=0
new_root() {
  n=$((n+1)); root="$tmp/root$n"; mkdir -p "$root/scripts" "$root/logs"
  cp "$repo/scripts/start-$1-server.sh" "$root/scripts/"
  ARGV="$root/argv"; OUT="$root/out"
}
# run_script <kind> [env assignments...]: runs the copy; status in $RC, and the pid it recorded is queued for cleanup
run_script() {
  local kind=$1; shift; local up; up=$(upper "$kind")
  env "$@" STUB_ARGV="$ARGV" LLAMA_BIN="$tmp/llama-server" MODELS_DIR="$tmp/models" "${up}_PORT=$(free_port)" "${up}_HEALTH_WAIT_SECS=20" \
    bash "$root/scripts/start-$kind-server.sh" > "$OUT" 2>&1
  RC=$?
  [ -f "$root/logs/llama-$kind.pid" ] && pids="$pids $(cat "$root/logs/llama-$kind.pid")"
  return 0
}
run_case() {   # run_case <kind> <label> <expected-exit> [env assignments...]
  local kind=$1 label=$2 want=$3; shift 3
  new_root "$kind"; run_script "$kind" "$@"
  expect "$kind: $label: exit status" "$want" "$RC"
}

for kind in embed rerank; do
  [ "$(grep -c -e '--host 0\.0\.0\.0' "$repo/scripts/start-$kind-server.sh")" = 0 ] || { echo "FAIL $kind: the script still binds a literal 0.0.0.0"; fails=$((fails+1)); }
  bash -n "$repo/scripts/start-$kind-server.sh" || { echo "FAIL $kind: bash -n"; fails=$((fails+1)); }

  run_case $kind "default binds loopback" 0
  expect "$kind: default: --host 127.0.0.1" 127.0.0.1 "$(argv_after --host)"
  has "$kind: default: the start line names the bind" "on 127.0.0.1:" "$OUT"

  run_case $kind "MAC_BIND_HOST=0.0.0.0" 0 MAC_BIND_HOST=0.0.0.0
  expect "$kind: MAC_BIND_HOST=0.0.0.0: --host 0.0.0.0" 0.0.0.0 "$(argv_after --host)"

  run_case $kind "MAC_BIND_HOST=localhost" 0 MAC_BIND_HOST=localhost
  expect "$kind: MAC_BIND_HOST=localhost: --host localhost" localhost "$(argv_after --host)"

  run_case $kind "MAC_BIND_HOST=127.0.0.1" 0 MAC_BIND_HOST=127.0.0.1
  expect "$kind: MAC_BIND_HOST=127.0.0.1: --host 127.0.0.1" 127.0.0.1 "$(argv_after --host)"

  run_case $kind "empty MAC_BIND_HOST is the default" 0 MAC_BIND_HOST=
  expect "$kind: empty MAC_BIND_HOST: --host 127.0.0.1" 127.0.0.1 "$(argv_after --host)"

  for bad in 192.168.1.20 ::1 hellmini.local 0.0.0.0/0 "127.0.0.1 --foo"; do
    run_case $kind "MAC_BIND_HOST='$bad' is refused" 1 "MAC_BIND_HOST=$bad"
    has "$kind: '$bad': says why" "is not 127.0.0.1, localhost or 0.0.0.0; refusing to start" "$OUT"
    expect "$kind: '$bad': no server started" 0 "$([ -f "$ARGV" ] && echo 1 || echo 0)"
  done

  # a bad value in .env with nothing in the environment is refused too (the check is on the value in force, not the env's)
  new_root $kind; echo 'MAC_BIND_HOST=192.168.1.20' > "$root/.env"
  run_script $kind
  expect "$kind: bad value in .env, none in the environment: exit status" 1 "$RC"
  has "$kind: bad value in .env: says why" "MAC_BIND_HOST=192.168.1.20 is not 127.0.0.1, localhost or 0.0.0.0; refusing to start" "$OUT"
  expect "$kind: bad value in .env: no server started" 0 "$([ -f "$ARGV" ] && echo 1 || echo 0)"

  # .env: a value there is used when the environment sets none, and the environment's value wins over it
  new_root $kind; echo 'MAC_BIND_HOST=0.0.0.0' > "$root/.env"
  run_script $kind
  expect "$kind: .env alone: --host 0.0.0.0" 0.0.0.0 "$(argv_after --host)"
  [ -f "$root/logs/llama-$kind.pid" ] && kill "$(cat "$root/logs/llama-$kind.pid")" 2>/dev/null
  rm -f "$ARGV"
  run_script $kind MAC_BIND_HOST=127.0.0.1
  expect "$kind: the environment wins over .env: --host 127.0.0.1" 127.0.0.1 "$(argv_after --host)"
done

# the keepalive hands the start scripts the variable, explicitly (the pass-through itself is asserted in test-keepalive-mac-gates.sh)
grep -qF 'MAC_BIND_HOST="$MAC_BIND_HOST" QWEN_GATED_GGUF=' "$repo/scripts/ops/keepalive-mac.sh" || { echo "FAIL: ensure_http does not pass MAC_BIND_HOST to the start script"; fails=$((fails+1)); }

finished=1
if [ "$fails" -ne 0 ]; then echo "$fails case(s) FAILED"; exit 1; fi
echo "all cases passed"
