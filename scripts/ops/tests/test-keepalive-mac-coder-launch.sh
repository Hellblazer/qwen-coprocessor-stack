#!/bin/bash
# Offline test for how start_coder in keepalive-mac.sh uses the provenance gate result, and for the address the three MLX servers
# bind (beads 3emk items 2 and 6, 8f2i): a pass launches, a refusal spawns and reaps nothing and logs REFUSING once per streak (and
# is remembered, so the gate is not asked again within GATE_REFUSAL_CACHE_S), QWEN_PROVENANCE_ENFORCE=0 launches anyway and logs the
# bypass, and the launch line binds MAC_BIND_HOST (127.0.0.1 unless the environment says otherwise), never a literal 0.0.0.0.
# start_coder and launch_gate are extracted from the script and run against a stub mlx_lm.server and a stubbed gate; the keepalive
# itself is never run. KEEPALIVE_MAC=<file> points it at a mutated copy of the script.
# Usage: bash scripts/ops/tests/test-keepalive-mac-coder-launch.sh   (~2 s). Exits non-zero if any case fails.
set -u
here=$(cd "$(dirname "$0")" && pwd)
ka="${KEEPALIVE_MAC:-$here/../keepalive-mac.sh}"
tmp=$(mktemp -d)
finished=0
trap 'rc=$?; rm -rf "$tmp"; if [ "$finished" != 1 ]; then [ "$rc" -ne 0 ] || rc=1; echo "FAIL: the test ended before its last line (status $rc)"; fi; exit $rc' EXIT
fails=0
expect() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: want [$2] got [$3]"; fails=$((fails+1)); fi; }
has()    { if grep -qF -- "$2" "$3" 2>/dev/null; then echo "ok   $1"; else echo "FAIL $1: [$2] not in $3"; fails=$((fails+1)); fi; }
hasnt()  { if grep -qF -- "$2" "$3" 2>/dev/null; then echo "FAIL $1: [$2] found in $3"; fails=$((fails+1)); else echo "ok   $1"; fi; }

# --- extract -------------------------------------------------------------------------------------
: > "$tmp/fns.sh"
for f in launch_gate mac_bind_check; do
  sed -n "/^$f(){\$/,/^}\$/p" "$ka" >> "$tmp/fns.sh"
  grep -q "^$f(){\$" "$tmp/fns.sh" || { echo "FAIL: $f not found in $ka"; exit 1; }
done
sed -n '/^start_coder() {$/,/^}$/p' "$ka" >> "$tmp/fns.sh"
grep -q '^start_coder() {$' "$tmp/fns.sh" || { echo "FAIL: start_coder not found in $ka"; exit 1; }
grep -q 'launch_gate coder-mac coder_prov_ok CODER_REFUSED' "$tmp/fns.sh" || { echo "FAIL: start_coder does not go through launch_gate"; exit 1; }
grep '^log()' "$ka" >> "$tmp/fns.sh"
grep -E '^(MAC_BIND_HOST|GATE_REFUSAL_CACHE_S|CODER_MANIFEST_ID|CODER_MAX_TOKENS|LOAD_BUDGET)=' "$ka" | sed 's/[[:space:]]*#.*$//' > "$tmp/cfg.sh"
for v in MAC_BIND_HOST GATE_REFUSAL_CACHE_S CODER_MANIFEST_ID CODER_MAX_TOKENS; do
  grep -q "^$v=" "$tmp/cfg.sh" || { echo "FAIL: $v not found in $ka"; exit 1; }
done
echo 'LOAD_BUDGET=900' >> "$tmp/cfg.sh"

# --- the bind address -----------------------------------------------------------------------------
cfg() { ( unset MAC_BIND_HOST; . "$tmp/cfg.sh"; eval "echo \"\$$1\"" ); }
expect "MAC_BIND_HOST defaults to loopback" 127.0.0.1 "$(cfg MAC_BIND_HOST)"
expect "MAC_BIND_HOST=0.0.0.0 in the environment restores the wide bind" 0.0.0.0 "$( MAC_BIND_HOST=0.0.0.0; . "$tmp/cfg.sh"; echo "$MAC_BIND_HOST" )"
# every launch line of the three MLX servers binds the variable; no line binds a literal address
launch_lines=$(grep -E '"\$VENV/bin/mlx_(lm|vlm)\.server"' "$ka")
expect "three MLX server launch lines (vision-mac, reason-mac, coder-mac)" 3 "$(printf '%s\n' "$launch_lines" | grep -c .)"
expect "each launch line binds \"\$MAC_BIND_HOST\"" 3 "$(printf '%s\n' "$launch_lines" | grep -c -e '--host "\$MAC_BIND_HOST" --port')"
expect "no MLX launch line binds a literal 0.0.0.0" 0 "$(printf '%s\n' "$launch_lines" | grep -c -e '--host 0\.0\.0\.0')"

# --- start_coder -----------------------------------------------------------------------------------
. "$tmp/cfg.sh"
. "$tmp/fns.sh"
# mac_bind_check (run once at start): only 127.0.0.1, localhost and 0.0.0.0 stand; anything else is one warning and 127.0.0.1
BL="$tmp/bind.log"
bind_case() { : > "$BL"; ( log() { echo "$*" >> "$BL"; }; MAC_BIND_HOST=$1; mac_bind_check; echo "$MAC_BIND_HOST" ); }
for ok in 127.0.0.1 localhost 0.0.0.0; do
  expect "mac_bind_check: $ok is kept" "$ok" "$(bind_case "$ok")"
  expect "mac_bind_check: $ok logs nothing" 0 "$(wc -c < "$BL" | tr -d ' ')"
done
for bad in 192.168.1.20 ::1 hellmini.local 0.0.0.0/0 "127.0.0.1 --foo"; do
  expect "mac_bind_check: '$bad' becomes 127.0.0.1" 127.0.0.1 "$(bind_case "$bad")"
  expect "mac_bind_check: '$bad' logs one warning" 1 "$(grep -c '^WARN MAC_BIND_HOST=' "$BL")"
done
grep -q '^mac_bind_check$' "$ka" || { echo "FAIL: the keepalive does not call mac_bind_check at start"; fails=$((fails+1)); }
expect "the start sequence checks the bind before any server starts" 1 "$(awk '/^mac_bind_check$/{c=NR} /^while true; do/{w=NR} END{print (c>0 && c<w) ? 1 : 0}' "$ka")"

mkdir -p "$tmp/venv/bin" "$tmp/logs"
cat > "$tmp/venv/bin/mlx_lm.server" <<'EOF'
#!/bin/sh
printf '%s\n' "HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-unset}" "$@" > "$COUT"
EOF
chmod +x "$tmp/venv/bin/mlx_lm.server"
VENV="$tmp/venv"; LOGDIR="$tmp/logs"; export COUT="$tmp/coder-argv"
CODER_SNAPSHOT="$tmp/snap"; CODER_PAT='mlx_lm\.server.*--port 8085( |$)'
INKLING_OFF_FILE="$tmp/inkling-mac.off"
LOGF="$tmp/log.txt"; log() { echo "$*" >> "$LOGF"; }
GATE_CALLS=0; GATE_RESULT=0; REAPS=0
inkling_server_up() { return 1; }
coder_prov_ok() { GATE_CALLS=$((GATE_CALLS+1)); if [ "$GATE_RESULT" -eq 0 ]; then PROV_REASON=""; return 0; fi; PROV_REASON="stub: not manifested"; return 1; }
reap_pat() { REAPS=$((REAPS+1)); }
reset() {
  rm -f "$COUT" "$LOGF"; : > "$LOGF"
  GATE_CALLS=0; REAPS=0; PROV_REASON=""; PROVENANCE_ENFORCE=1; GATE_REFUSAL_CACHE_S=60
  CODER_REFUSED=0; CODER_REFUSED_RETRY_AT=0; CODER_EXCL_REFUSED=0; CODER_NEXT_START=0; CODER_STARTS=0; CODER_PID=0; CODER_DEADLINE=0; CODER_READY=1
}
spawned() { [ -f "$COUT" ] && echo 1 || echo 0; }
argv_after() { grep -A1 -x -e "$1" "$COUT" | tail -n 1; }

# a pass launches
reset; GATE_RESULT=0; start_coder; wait
expect "pass: the server is spawned" 1 "$(spawned)"
expect "pass: the old server is reaped first" 1 "$REAPS"
expect "pass: serving the pinned snapshot" "$CODER_SNAPSHOT" "$(argv_after --model)"
expect "pass: on port 8085" 8085 "$(argv_after --port)"
expect "pass: bound to MAC_BIND_HOST, loopback by default" 127.0.0.1 "$(argv_after --host)"
expect "pass: offline" "HF_HUB_OFFLINE=1" "$(head -n 1 "$COUT")"
expect "pass: with the configured generation cap" "$CODER_MAX_TOKENS" "$(argv_after --max-tokens)"
has "pass: logs the start" "starting coder-mac" "$LOGF"
hasnt "pass: no refusal logged" "REFUSING" "$LOGF"
expect "pass: the load deadline is armed" 1 "$([ "$CODER_DEADLINE" -gt "$(date +%s)" ] && echo 1 || echo 0)"
expect "pass: readiness is reset for the new server" 0 "$CODER_READY"
expect "pass: the refusal flag is clear" 0 "$CODER_REFUSED"
# the spawn backoff still holds: a second call at once does not spawn again
rm -f "$COUT"; REAPS=0; start_coder; wait
expect "pass: a second call within the spawn backoff spawns nothing" "0|0" "$(spawned)|$REAPS"

# the bind address follows the variable
reset; GATE_RESULT=0; MAC_BIND_HOST=0.0.0.0 start_coder; wait
expect "MAC_BIND_HOST=0.0.0.0 reaches the launch line" 0.0.0.0 "$(argv_after --host)"
MAC_BIND_HOST=127.0.0.1

# a refusal spawns nothing, reaps nothing, logs once, and is remembered
reset; GATE_RESULT=1; start_coder; start_coder; wait
expect "refusal: nothing is spawned" 0 "$(spawned)"
expect "refusal: nothing is reaped (the running server is left alone)" 0 "$REAPS"
expect "refusal: one REFUSING line for two ticks" 1 "$(grep -c '^REFUSING to launch coder-mac' "$LOGF")"
has "refusal: the line carries the reason" "REFUSING to launch coder-mac — stub: not manifested" "$LOGF"
expect "refusal: the second tick is answered from the cache, the gate ran once" 1 "$GATE_CALLS"
expect "refusal: the flag is set" 1 "$CODER_REFUSED"
expect "refusal: no spawn is counted and no load deadline armed" "0/0" "$CODER_STARTS/$CODER_DEADLINE"
# once the cache has run out the gate is asked again, and a fixed manifest launches
CODER_REFUSED_RETRY_AT=0; GATE_RESULT=0; start_coder; wait
expect "retry after the cache: the gate is asked again" 2 "$GATE_CALLS"
expect "retry after the cache: and the fixed manifest launches" 1 "$(spawned)"
expect "retry after the cache: the refusal flag clears" 0 "$CODER_REFUSED"
# a refusal that persists past the cache is not logged twice
reset; GATE_RESULT=1; start_coder; CODER_REFUSED_RETRY_AT=0; start_coder; wait
expect "a persisting refusal: the gate is asked twice" 2 "$GATE_CALLS"
expect "a persisting refusal: and still logged once" 1 "$(grep -c '^REFUSING to launch coder-mac' "$LOGF")"

# the bypass launches anyway and says so
reset; GATE_RESULT=1; PROVENANCE_ENFORCE=0; start_coder; wait
expect "bypass: the server is spawned" 1 "$(spawned)"
has "bypass: logged with the reason" "PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): stub: not manifested — launching coder-mac anyway" "$LOGF"
hasnt "bypass: no refusal logged" "REFUSING" "$LOGF"
expect "bypass: the refusal flag is clear" 0 "$CODER_REFUSED"
# the bypass is not cached: after a refusal under enforcement, switching it off launches at once
reset; GATE_RESULT=1; start_coder; PROVENANCE_ENFORCE=0; start_coder; wait
expect "bypass after a cached refusal: launches without waiting for the cache" 1 "$(spawned)"

# the inkling exclusion comes before the gate: a refusal for memory never asks the interpreter
reset; GATE_RESULT=0; inkling_server_up() { return 0; }; start_coder; wait
expect "inkling serving: coder-mac is not spawned" 0 "$(spawned)"
expect "inkling serving: and the gate is not asked" 0 "$GATE_CALLS"
inkling_server_up() { return 1; }

finished=1
[ "$fails" -eq 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
