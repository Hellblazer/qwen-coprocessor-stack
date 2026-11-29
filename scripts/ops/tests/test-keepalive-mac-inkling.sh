#!/bin/bash
# Offline test for the inkling-mac slot of keepalive-mac.sh (RDR-017 P2, bead gj36.3.7, and the
# reap-pattern residual of dogv S6). Functions are extracted from the script and driven with
# stubs. Nothing here starts an inkling or MLX server, signals a process, or reads the live
# manifest for a verdict that depends on it: the gate runs against a temp manifest built here
# (one fake erisinky@<commit12> entry for a stub binary, plus a copy of the real
# inkling-2-mini-gguf@23c938b0 entry) with the real provenance.py.
# The "binary" is a shell script that writes its argv to a file and exits; the GGUF is a sparse
# stand-in at the manifested size.
# Usage: bash scripts/ops/tests/test-keepalive-mac-inkling.sh   (~6 s). KEEPALIVE_MAC=<file>
# points it at a mutated copy of the script. Exits non-zero if any case is wrong.
set -u
here=$(cd "$(dirname "$0")" && pwd)
ka="${KEEPALIVE_MAC:-$here/../keepalive-mac.sh}"
REPO_ROOT=$(cd "$here/../../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
fails=0
expect() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: want [$2] got [$3]"; fails=$((fails+1)); fi; }
has()    { if grep -qF -- "$2" "$3" 2>/dev/null; then echo "ok   $1"; else echo "FAIL $1: [$2] not in $3"; fails=$((fails+1)); fi; }
hasnt()  { if grep -qF -- "$2" "$3" 2>/dev/null; then echo "FAIL $1: [$2] found in $3"; fails=$((fails+1)); else echo "ok   $1"; fi; }

# --- extract -------------------------------------------------------------------------------
: > "$tmp/fns.sh"
for f in py_bounded inkling_prov_timeout inkling_resolve_bin inkling_exe_shape_ok inkling_prov_ok inkling_other_engine inkling_refuse \
         inkling_up start_inkling inkling_tick inkling_health_code inkling_adopt inkling_shutdown; do
  sed -n "/^$f(){\$/,/^}\$/p" "$ka" >> "$tmp/fns.sh"
  grep -q "^$f(){\$" "$tmp/fns.sh" || { echo "FAIL: $f not found in $ka"; exit 1; }
done
sed -n '/^ensure_mlx() {$/,/^}$/p' "$ka" > "$tmp/ens.sh"
grep -q 'PROBE_FAILS_MAX' "$tmp/ens.sh" || { echo "FAIL: ensure_mlx block not found in $ka"; exit 1; }
grep -E '^(INKLING_[A-Z_]+|PROV_MANIFEST|PROV_PY_TIMEOUT|CODER_PAT|REASON_PAT|VISION_PAT)=' "$ka" \
  | sed 's/[[:space:]]*#.*$//' > "$tmp/cfg.sh"
grep -q '^INKLING_PAT=' "$tmp/cfg.sh" || { echo "FAIL: INKLING_PAT line not found in $ka"; exit 1; }

# --- config defaults (each in a clean environment) ---------------------------------------------------
export HOME="$tmp/home"; mkdir -p "$HOME"
HF_HOME="$tmp/hf"; LOGDIR="$tmp/logs"; mkdir -p "$LOGDIR"
cfg() { ( unset INKLING_ENABLED INKLING_EFFORT INKLING_MIN_FREE_GB INKLING_MANIFEST_ID INKLING_BIN PROV_MANIFEST QWEN_PROV_PY_TIMEOUT
          . "$tmp/cfg.sh"; eval "echo \"\$$1\"" ); }
expect "INKLING_ENABLED defaults to 0 (off)" 0 "$(cfg INKLING_ENABLED)"
expect "INKLING_MIN_FREE_GB defaults to 27"  27 "$(cfg INKLING_MIN_FREE_GB)"
expect "INKLING_EFFORT defaults to 0.9"      0.9 "$(cfg INKLING_EFFORT)"
expect "the off-file is inkling-mac.off"     "$HOME/.qwen-coprocessor-stack/inkling-mac.off" "$(cfg INKLING_OFF_FILE)"
expect "INKLING_ENABLED=1 in the environment turns it on" 1 "$( INKLING_ENABLED=1; . "$tmp/cfg.sh"; echo "$INKLING_ENABLED" )"
. "$tmp/cfg.sh"

# --- INKLING_PAT: version-agnostic, port-specific, end-anchored (dogv S6) -----------------------------
m() { printf '%s\n' "$2" | grep -Ec -- "$1"; }
inst="/Users/x/.qwen-coprocessor-stack/runtimes/erisinky-%s/inkling"
args="serve-openai -m /Volumes/x/Inkling-2-Mini-Q4_K_M.gguf -c 131072 --effort 0.9 --port 8086 --host 127.0.0.1"
for h in 0123456789ab 9f8e7d6c5b4a deadbeefcafe 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef; do
  expect "INKLING_PAT matches the install dir erisinky-$h" 1 "$(m "$INKLING_PAT" "$(printf "$inst" "$h") $args")"
done
b="$(printf "$inst" 0123456789ab) serve-openai -m /x.gguf"
expect "INKLING_PAT matches with the port last"           1 "$(m "$INKLING_PAT" "$b --port 8086")"
expect "INKLING_PAT matches with args after the port"     1 "$(m "$INKLING_PAT" "$b --port 8086 --host 127.0.0.1")"
expect "INKLING_PAT spares port 80861"                    0 "$(m "$INKLING_PAT" "$b --port 80861 --host 127.0.0.1")"
expect "INKLING_PAT spares port 80861 at line end"        0 "$(m "$INKLING_PAT" "$b --port 80861")"
expect "INKLING_PAT spares port 8085"                     0 "$(m "$INKLING_PAT" "$b --port 8085 --host 127.0.0.1")"
expect "INKLING_PAT spares a build tree"                  0 "$(m "$INKLING_PAT" "/tmp/erisinky-build/target/release/inkling serve-openai -m /x.gguf --port 8086 --host 127.0.0.1")"
expect "INKLING_PAT spares the checkout's own binary"     0 "$(m "$INKLING_PAT" "/Volumes/SanHell/git/erisinky/target/release/inkling serve-openai -m /x.gguf --port 8086")"
expect "INKLING_PAT spares a non-hex install dir"         0 "$(m "$INKLING_PAT" "/Users/x/runtimes/erisinky-build/inkling serve-openai -m /x.gguf --port 8086")"
expect "INKLING_PAT spares another subcommand"            0 "$(m "$INKLING_PAT" "$(printf "$inst" 0123456789ab) run -m /x.gguf --port 8086")"
coder="python /v/bin/mlx_lm.server --model /snap --host 0.0.0.0 --port 8085 --temp 0.7"
vision="Python /v/bin/mlx_vlm.server --model m/Qwen2.5-VL --host 0.0.0.0 --port 8083"
expect "INKLING_PAT spares coder-mac"                     0 "$(m "$INKLING_PAT" "$coder")"
expect "INKLING_PAT spares vision-mac"                    0 "$(m "$INKLING_PAT" "$vision")"
expect "CODER_PAT spares inkling-mac"                     0 "$(m "$CODER_PAT" "$b --port 8086")"
expect "VISION_PAT spares inkling-mac"                    0 "$(m "$VISION_PAT" "$b --port 8086")"

# --- fixtures: stub binary, sparse GGUF, temp manifest -------------------------------------------------
export STUB_OUT="$tmp/stub-argv"
cat > "$tmp/stub-inkling" <<'EOF'
#!/bin/sh
printf '%s\n' "$@" > "$STUB_OUT"
EOF
chmod +x "$tmp/stub-inkling"
PYTHON=$(command -v python3)
PROV="$REPO_ROOT/scripts/ops/provenance/provenance.py"
PROV_MANIFEST="$tmp/MANIFEST.json"
# The fixture script goes to a file first: a heredoc inside < <(...) is mis-parsed by /bin/bash 3.2 (launchd's shell).
cat > "$tmp/mkfix.py" <<'EOF'
import hashlib, json, sys
real, out, binary = sys.argv[1:]
sha = hashlib.sha256(open(binary, "rb").read()).hexdigest()
gguf = next(a for a in json.load(open(real))["artifacts"] if a["id"] == "inkling-2-mini-gguf@23c938b0")
fake = {"id": "erisinky@abcdef012345", "kind": "runtime", "status": "verified", "trust_tier": "self-built",
        "format": "binary", "verified_on": ["mac"], "verified_at": "2026-11-29T00:00:00Z",
        "files": [{"path": "erisinky-%s/inkling" % sha[:12], "sha256": sha, "size": len(open(binary, "rb").read())}]}
json.dump({"schema_version": 1, "artifacts": [fake, gguf]}, open(out, "w"))
print(sha[:12], gguf["files"][0]["size"])
EOF
fixout=$("$PYTHON" "$tmp/mkfix.py" "$REPO_ROOT/models/MANIFEST.json" "$PROV_MANIFEST" "$tmp/stub-inkling")
read -r BINSHA12 GGUF_SIZE <<EOF
$fixout
EOF
[ -n "${BINSHA12:-}" ] && [ "${GGUF_SIZE:-0}" -gt 0 ] || { echo "FAIL: fixture build produced nothing (vacuous run)"; exit 1; }
RT="$HOME/.qwen-coprocessor-stack/runtimes"
mkbin() { rm -rf "$RT"; mkdir -p "$RT/erisinky-$BINSHA12"; cp "$tmp/stub-inkling" "$RT/erisinky-$BINSHA12/inkling"; }
mkgguf() { rm -f "$tmp/Inkling-2-Mini-Q4_K_M.gguf"; truncate -s "$GGUF_SIZE" "$tmp/Inkling-2-Mini-Q4_K_M.gguf"; }
mkbin; mkgguf
INKLING_MANIFEST_ID="erisinky@abcdef012345"
INKLING_BIN=""                       # derive from the manifest, the production default
INKLING_GGUF="$tmp/Inkling-2-Mini-Q4_K_M.gguf"
INKLING_RUNTIMES_DIR="$RT"
MIN_FREE_GB=6; PROVENANCE_ENFORCE=1; PROV_REASON=""; INKLING_REFUSED=""; LOAD_BUDGET=900; PROV_PY_TIMEOUT=20; INKLING_EXE=""
. "$tmp/fns.sh"
LOGF="$tmp/log.txt"; : > "$LOGF"
log() { echo "$*" >> "$LOGF"; }
rlog() { : > "$LOGF"; }

# --- inkling_resolve_bin: the install path comes from the manifest entry's binary hash ---------------
inkling_resolve_bin; expect "default INKLING_BIN is runtimes/erisinky-<binsha12>/inkling" "$RT/erisinky-$BINSHA12/inkling" "$INKLING_EXE"
expect "binsha12 is not the commit12 in the id" 1 "$([ "$BINSHA12" != abcdef012345 ] && echo 1 || echo 0)"
INKLING_BIN="$tmp/override/erisinky-0000000000aa/inkling"; inkling_resolve_bin; expect "an INKLING_BIN override wins" "$INKLING_BIN" "$INKLING_EXE"; INKLING_BIN=""
INKLING_MANIFEST_ID="erisinky@unset"; inkling_resolve_bin; rc=$?
expect "an id with no manifest entry does not resolve (no crash)" 1 "$rc"
INKLING_MANIFEST_ID="erisinky@abcdef012345"

# --- inkling_prov_ok -------------------------------------------------------------------------------
inkling_prov_ok; expect "intact binary and correct-size GGUF pass" 0 $?
expect "PROV_REASON is empty on a pass" "" "$PROV_REASON"

mkbin; printf 'X' | dd of="$RT/erisinky-$BINSHA12/inkling" bs=1 seek=20 count=1 conv=notrunc 2>/dev/null
expect "the tampered binary has the manifested size" "$(wc -c < "$tmp/stub-inkling" | tr -d ' ')" "$(wc -c < "$RT/erisinky-$BINSHA12/inkling" | tr -d ' ')"
inkling_prov_ok; expect "one changed byte in the binary refuses" 1 $?
case "$PROV_REASON" in *sha256*) expect "the reason names the hash mismatch" ok ok;; *) expect "the reason names the hash mismatch" "sha256..." "$PROV_REASON";; esac
mkbin

printf x >> "$tmp/Inkling-2-Mini-Q4_K_M.gguf"
inkling_prov_ok; expect "a GGUF stand-in one byte too long refuses" 1 $?
case "$PROV_REASON" in *size*) expect "the reason names the size" ok ok;; *) expect "the reason names the size" "size..." "$PROV_REASON";; esac
mkgguf; truncate -s $((GGUF_SIZE - 1)) "$tmp/Inkling-2-Mini-Q4_K_M.gguf"
inkling_prov_ok; expect "a GGUF stand-in one byte too short refuses" 1 $?
mkgguf

rm "$RT/erisinky-$BINSHA12/inkling"
inkling_prov_ok; expect "a missing binary refuses" 1 $?
mkbin; rm "$tmp/Inkling-2-Mini-Q4_K_M.gguf"
inkling_prov_ok; expect "a missing GGUF refuses" 1 $?
case "$PROV_REASON" in *missing*) expect "the reason says missing" ok ok;; *) expect "the reason says missing" "missing..." "$PROV_REASON";; esac
mkgguf

INKLING_MANIFEST_ID="erisinky@unset"
inkling_prov_ok; expect "an unknown manifest id refuses" 1 $?
INKLING_MANIFEST_ID="erisinky@abcdef012345"

# the real manifest has no erisinky entry yet: the slot must refuse, not crash
keep=$PROV_MANIFEST; PROV_MANIFEST="$REPO_ROOT/models/MANIFEST.json"; INKLING_MANIFEST_ID="erisinky@unset"
inkling_prov_ok; expect "the live manifest (no erisinky entry) refuses" 1 $?
PROV_MANIFEST=$keep; INKLING_MANIFEST_ID="erisinky@abcdef012345"

# the binary must sit in an erisinky-<hex>/ dir, or INKLING_PAT could not see the server
INKLING_BIN="$tmp/elsewhere/inkling"; mkdir -p "$tmp/elsewhere"; cp "$tmp/stub-inkling" "$INKLING_BIN"
inkling_prov_ok; expect "a binary outside erisinky-<hex>/ refuses (the reap pattern could not see it)" 1 $?
INKLING_BIN=""

# a symlinked binary is refused by check-path: the gate must carry that through
mkbin; mv "$RT/erisinky-$BINSHA12/inkling" "$tmp/real-inkling"; ln -s "$tmp/real-inkling" "$RT/erisinky-$BINSHA12/inkling"
inkling_prov_ok; expect "a symlinked binary refuses" 1 $?
mkbin

# exactly two checks, with the right flags: the binary is hashed, the GGUF never is
cat > "$tmp/py-record" <<EOF
#!/bin/bash
echo "\$*" >> "$tmp/py-calls"
exit 0
EOF
chmod +x "$tmp/py-record"; rm -f "$tmp/py-calls"
keepPY=$PYTHON; PYTHON="$tmp/py-record"; INKLING_BIN="$RT/erisinky-$BINSHA12/inkling"
inkling_prov_ok; expect "a stub interpreter that accepts everything passes" 0 $?
expect "exactly two check-path calls" 2 "$(grep -c check-path "$tmp/py-calls")"
expect "the binary check hashes (--verify-sha256) under its erisinky id" 1 "$(grep -c -- "check-path $INKLING_BIN .*--id erisinky@abcdef012345 .*--verify-sha256" "$tmp/py-calls")"
expect "the GGUF check is --size under its id" 1 "$(grep -c -- "check-path $tmp/Inkling-2-Mini-Q4_K_M.gguf .*--id inkling-2-mini-gguf@23c938b0 .*--size $GGUF_SIZE" "$tmp/py-calls")"
expect "the GGUF is never hashed at spawn" 0 "$(grep -- "Inkling-2-Mini-Q4_K_M.gguf" "$tmp/py-calls" | grep -c -- --verify-sha256)"
expect "both checks use host mac" 2 "$(grep -c -- '--host mac' "$tmp/py-calls")"
PYTHON=$keepPY; INKLING_BIN=""

# a hung interpreter (TCC) is bounded, not waited on (bead b1y)
cat > "$tmp/py-sleep" <<'EOF'
#!/bin/bash
exec sleep 30
EOF
chmod +x "$tmp/py-sleep"
keepPY=$PYTHON; PYTHON="$tmp/py-sleep"; PROV_PY_TIMEOUT=2
t0=$(date +%s); inkling_prov_ok 2>/dev/null; rc=$?; t1=$(date +%s)
expect "a hung interpreter refuses" 1 "$rc"
expect "the hang is cut at the bound (under 10 s)" 1 "$([ $((t1 - t0)) -lt 10 ] && echo 1 || echo 0)"
case "$PROV_REASON" in *"timed out"*) expect "the reason says timed out" ok ok;; *) expect "the reason says timed out" "timed out..." "$PROV_REASON";; esac
PYTHON=$keepPY; PROV_PY_TIMEOUT=20

# --- inkling_other_engine / one engine at a time ----------------------------------------------------------
PGREP_ALL=""; PGREP_OURS=""
pgrep() {
  [ "$1" = -f ] || return 2
  if [ "$2" = "$INKLING_PAT" ]; then [ -n "$PGREP_OURS" ] && { printf '%s\n' $PGREP_OURS; return 0; }; return 1; fi
  [ -n "$PGREP_ALL" ] && { printf '%s\n' $PGREP_ALL; return 0; }; return 1
}
PGREP_ALL=""; PGREP_OURS=""
expect "no engine running: nothing reported" "" "$(inkling_other_engine)"
PGREP_ALL="501"; PGREP_OURS="501"
expect "only our own slot's server: nothing reported" "" "$(inkling_other_engine)"
PGREP_ALL="501 777"; PGREP_OURS="501"
expect "a second engine is reported (pid 777)" 777 "$(inkling_other_engine)"
PGREP_ALL="888"; PGREP_OURS=""
expect "a CLI/bench engine alone is reported" 888 "$(inkling_other_engine)"
# the real pgrep pattern: executable basename only; not the keepalive, not a path that merely contains inkling
eng='^([^ ]*/)?inkling( |$)'
for line in "/x/target/release/inkling serve-openai --port 8086" "inkling run" "/x/inkling"; do
  expect "engine regex matches [$line]" 1 "$(m "$eng" "$line")"
done
for line in "bash /Volumes/SanHell/git/qwen-coprocessor-stack/scripts/ops/keepalive-mac.sh" "vim /x/inkling" "/Volumes/SanHell/git/erisinky/target/release/cargo build" "/x/inkling-ikv serve-openai" "tail -f /x/erisinky-abc/inkling.log"; do
  expect "engine regex spares [$line]" 0 "$(m "$eng" "$line")"
done
has "inkling_other_engine uses that exact regex" "'^([^ ]*/)?inkling( |\$)'" "$ka"

# --- start_inkling ---------------------------------------------------------------------------------------------
REAPS=""; reap_pat() { REAPS="$REAPS|$1:$2"; }
reset() { rlog; REAPS=""; INKLING_PID=0; INKLING_DEADLINE=0; INKLING_REFUSED=""; INKLING_READY=0; INKLING_STARTS=0; INKLING_NEXT_START=0
          PGREP_ALL=""; PGREP_OURS=""; PROV_REASON=""; PROVENANCE_ENFORCE=1; rm -f "$STUB_OUT" "$LOGDIR/inkling-mac.log"; mkbin; mkgguf; }
reset; start_inkling; wait "$INKLING_PID" 2>/dev/null
expect "an intact slot spawns the stub binary" 1 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
expect "the launch argv is exact" "serve-openai -m $INKLING_GGUF -c 131072 --effort 0.9 --port 8086 --host 127.0.0.1" "$(tr '\n' ' ' < "$STUB_OUT" | sed 's/ $//')"
expect "the old server is reaped by INKLING_PAT before the spawn" "|$INKLING_PAT:inkling-mac" "$REAPS"
expect "a load deadline is armed" 1 "$([ "$INKLING_DEADLINE" -gt "$(date +%s)" ] && echo 1 || echo 0)"
has "spawn is logged" "inkling-mac spawned (pid" "$LOGF"
expect "a pid is recorded" 1 "$([ "$INKLING_PID" -gt 0 ] && echo 1 || echo 0)"
rm -f "$STUB_OUT"; start_inkling; wait 2>/dev/null
expect "a second start inside the backoff does not spawn" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
INKLING_EFFORT=0.5; INKLING_NEXT_START=0; start_inkling; wait 2>/dev/null
has "INKLING_EFFORT reaches --effort" "--effort
0.5" "$STUB_OUT"; INKLING_EFFORT=0.9

reset; printf 'X' | dd of="$RT/erisinky-$BINSHA12/inkling" bs=1 seek=20 count=1 conv=notrunc 2>/dev/null
start_inkling; start_inkling
has "a tampered binary logs REFUSING" "REFUSING to launch inkling-mac" "$LOGF"
expect "REFUSING is logged once per streak" 1 "$(grep -c REFUSING "$LOGF")"
expect "a tampered binary is not spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
expect "a refusal reaps nothing" "" "$REAPS"
reset; truncate -s $((GGUF_SIZE + 1)) "$INKLING_GGUF"; start_inkling
has "a wrong-size GGUF logs REFUSING" "REFUSING to launch inkling-mac" "$LOGF"
expect "a wrong-size GGUF is not spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
reset; rm "$INKLING_GGUF"; start_inkling
has "a missing GGUF logs REFUSING" "REFUSING to launch inkling-mac" "$LOGF"
reset; rm "$RT/erisinky-$BINSHA12/inkling"; start_inkling
has "a missing binary logs REFUSING" "REFUSING to launch inkling-mac" "$LOGF"
reset; INKLING_MANIFEST_ID="erisinky@unset"; start_inkling; rc=$?
has "a missing manifest entry logs REFUSING" "REFUSING to launch inkling-mac" "$LOGF"
has "and names the id" "erisinky@unset" "$LOGF"
expect "and start_inkling returns 0 (no crash, loop goes on)" 0 "$rc"
expect "and nothing spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
INKLING_MANIFEST_ID="erisinky@abcdef012345"

# bypass: QWEN_PROVENANCE_ENFORCE=0 logs and launches
reset; PROVENANCE_ENFORCE=0; printf 'X' | dd of="$RT/erisinky-$BINSHA12/inkling" bs=1 seek=20 count=1 conv=notrunc 2>/dev/null
start_inkling; wait "$INKLING_PID" 2>/dev/null
has "the bypass is logged" "PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0)" "$LOGF"
hasnt "the bypass does not log REFUSING" "REFUSING" "$LOGF"
expect "the bypass launches the tampered binary" 1 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
reset; PROVENANCE_ENFORCE=0; INKLING_MANIFEST_ID="erisinky@unset"; start_inkling
has "the bypass still refuses when there is no binary to run" "REFUSING to launch inkling-mac" "$LOGF"
expect "and spawns nothing" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
INKLING_MANIFEST_ID="erisinky@abcdef012345"

# under the bypass an INKLING_BIN outside erisinky-<hex>/ is refused: INKLING_PAT could not see or reap that server
reset; PROVENANCE_ENFORCE=0; INKLING_BIN="$tmp/elsewhere/inkling"; mkdir -p "$tmp/elsewhere"; cp "$tmp/stub-inkling" "$INKLING_BIN"; start_inkling; wait 2>/dev/null
has "the bypass refuses a binary outside erisinky-<hex>/" "REFUSING to launch inkling-mac" "$LOGF"
hasnt "and does not log a bypass" "PROVENANCE BYPASS" "$LOGF"
expect "and spawns nothing" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
INKLING_BIN=""

# one engine at a time: refuse while any other inkling engine runs, bypass or not
reset; PGREP_ALL="501 4242"; PGREP_OURS="501"; start_inkling
has "another engine logs REFUSING" "REFUSING to launch inkling-mac — another inkling engine is running (pid 4242)" "$LOGF"
expect "another engine: nothing spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
expect "another engine: our own server is not reaped on a refusal" "" "$REAPS"
reset; PROVENANCE_ENFORCE=0; PGREP_ALL="4242"; start_inkling
has "the bypass does not lift the one-engine rule" "another inkling engine is running (pid 4242)" "$LOGF"
expect "bypass + another engine: nothing spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
reset; PGREP_ALL="4242"; start_inkling; start_inkling
expect "the one-engine refusal is logged once per streak" 1 "$(grep -c 'another inkling engine' "$LOGF")"
PGREP_ALL=""; start_inkling; wait 2>/dev/null
expect "once the other engine is gone the slot spawns" 1 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"

# --- inkling_up: /health, then a one-token completion until the first success -------------------------------
UPH=0; CURL_RC=0; CURL_OUT='{"choices":[{}]}'; rm -f "$tmp/curls"
curls() { if [ -f "$tmp/curls" ]; then wc -l < "$tmp/curls" | tr -d " "; else echo 0; fi; }
uph() { [ "$1" = 8086 ] || return 2; return "$UPH"; }
curl() { echo x >> "$tmp/curls"; [ "$CURL_RC" -eq 0 ] && printf '%s' "$CURL_OUT"; return "$CURL_RC"; }
INKLING_READY=0; INKLING_STARTS=3; INKLING_NEXT_START=99
UPH=1; inkling_up; expect "/health down: not up" "1/0" "$?/$(curls)"
UPH=0; CURL_RC=7; inkling_up; expect "health up, completion fails: not ready" "1/1/0" "$?/$(curls)/$INKLING_READY"
CURL_RC=0; CURL_OUT='{"error":"loading"}'; inkling_up; expect "health up, no choices: not ready" "1/0" "$?/$INKLING_READY"
CURL_OUT='{"choices":[{}]}'; inkling_up; expect "health up, completion answers: ready" "0/1" "$?/$INKLING_READY"
expect "readiness clears the spawn backoff" "0/0" "$INKLING_STARTS/$INKLING_NEXT_START"
rm -f "$tmp/curls"; CURL_RC=7; inkling_up; expect "once ready, /health alone decides (no completion)" "0/0" "$?/$(curls)"
UPH=1; inkling_up; expect "once ready, /health down is down" 1 "$?"
unset -f uph curl

# --- inkling_tick / adopt / shutdown ---------------------------------------------------------------------------
CALLS=""
guard_single() { CALLS="$CALLS|guard:$*"; }
ensure_mlx()   { CALLS="$CALLS|ensure:$*"; }
reap_pat()     { CALLS="$CALLS|reap:$*"; }
uph()          { CALLS="$CALLS|uph:$*"; [ "${SERVING:-0}" = 1 ]; }
LISTENER=4711; HCODE=200; rm -f "$tmp/probes"
lsof()         { echo x >> "$tmp/probes"; [ -z "$LISTENER" ] || echo "$LISTENER"; }
curl()         { echo x >> "$tmp/probes"; case "$*" in *http://localhost:8086/health*) printf "%s" "$HCODE" ;; *) return 7 ;; esac; }
pgrep()        { CALLS="$CALLS|pgrep:$*"; [ "${ALIVE:-0}" = 1 ] || return 1; [ -z "${PGREP_OUT:-}" ] || echo $PGREP_OUT; return 0; }
INKLING_OFF_FILE="$tmp/inkling-mac.off"; rm -f "$INKLING_OFF_FILE"
SERVING=0; ALIVE=0

INKLING_ENABLED=0; CALLS=""; INKLING_PID=0
inkling_tick; inkling_shutdown; SERVING=1; ALIVE=1; PGREP_OUT=4711; inkling_adopt; touch "$INKLING_OFF_FILE"; inkling_tick; rm -f "$INKLING_OFF_FILE"
expect "INKLING_ENABLED=0: tick, shutdown and adopt touch nothing (no pgrep, no reap, no probe)" "" "$CALLS"
expect "INKLING_ENABLED=0: no lsof and no /health request either" 0 "$([ -f "$tmp/probes" ] && echo 1 || echo 0)"
expect "INKLING_ENABLED=0: no pid adopted" 0 "$INKLING_PID"
SERVING=0; ALIVE=0

INKLING_ENABLED=1; CALLS=""; inkling_tick
expect "enabled tick: guard_single then ensure_mlx with the 27 GB floor and inkling_up" \
  "|guard:$INKLING_PAT 8086 inkling-mac|ensure:8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling 27 inkling_up" "$CALLS"
touch "$INKLING_OFF_FILE"; ALIVE=0; CALLS=""; inkling_tick
expect "off-file, nothing running: nothing happens" "|pgrep:-f $INKLING_PAT" "$CALLS"
ALIVE=1; CALLS=""; INKLING_PID=9; INKLING_DEADLINE=5; inkling_tick
expect "off-file, running: reaps by INKLING_PAT and does not ensure" "|pgrep:-f $INKLING_PAT|reap:$INKLING_PAT inkling-mac" "$CALLS"
expect "off-file reap clears pid and deadline" "0/0" "$INKLING_PID/$INKLING_DEADLINE"
rm -f "$INKLING_OFF_FILE"; ALIVE=0

ALIVE=1; PGREP_OUT=4711; LISTENER=4711; HCODE=200; INKLING_PID=0; INKLING_DEADLINE=0; rlog; inkling_adopt
expect "enabled, a serving server (/health 200) on :8086: adopted with its pid" 4711 "$INKLING_PID"
expect "adoption arms a readiness budget" 1 "$([ "$INKLING_DEADLINE" -gt "$(date +%s)" ] && echo 1 || echo 0)"
has "adoption is logged" "inkling-mac already serving (pid 4711)" "$LOGF"
HCODE=503; INKLING_PID=0; INKLING_DEADLINE=0; rlog; inkling_adopt
expect "a server still loading (/health 503) is adopted too (a restart mid-load must not reap it)" 4711 "$INKLING_PID"
expect "and gets the load deadline, as coder gets through /v1/models" 1 "$([ "$INKLING_DEADLINE" -gt "$(( $(date +%s) + LOAD_BUDGET - 5 ))" ] && echo 1 || echo 0)"
has "the loading adoption is logged" "inkling-mac already loading (pid 4711, /health 503)" "$LOGF"
HCODE=000; INKLING_PID=0; INKLING_DEADLINE=0; rlog; inkling_adopt
expect "a recognised listener that does not answer /health is not adopted" 0 "$INKLING_PID"
HCODE=500; INKLING_PID=0; inkling_adopt
expect "a recognised listener answering /health 500 is not adopted" 0 "$INKLING_PID"
for HCODE in 200 503; do
  PGREP_OUT=999; INKLING_PID=0; INKLING_DEADLINE=0; rlog; inkling_adopt
  expect "a listener INKLING_PAT does not recognise is not adopted (/health $HCODE)" "0/0" "$INKLING_PID/$INKLING_DEADLINE"
  has "and says so (/health $HCODE)" "something other than inkling-mac holds :8086" "$LOGF"
done
HCODE=200; PGREP_OUT=""; INKLING_PID=0; inkling_adopt
expect "a listener with no inkling process at all is not adopted" 0 "$INKLING_PID"
LISTENER=""; PGREP_OUT=4711; INKLING_PID=0; rlog; inkling_adopt
expect "enabled, nothing on :8086: nothing adopted" 0 "$INKLING_PID"
hasnt "and nothing is logged" "adopt" "$LOGF"
LISTENER=4711
CALLS=""; inkling_shutdown
expect "enabled shutdown reaps by INKLING_PAT" "|reap:$INKLING_PAT inkling-mac" "$CALLS"
INKLING_ENABLED=0

# the wiring in the script itself (the functions above are only reached through these lines)
has "main loop calls inkling_tick" "inkling_tick" "$ka"
trapline=$(grep -E "^trap '" "$ka")
case "$trapline" in *inkling_shutdown*) expect "the shutdown trap calls inkling_shutdown" ok ok;; *) expect "the shutdown trap calls inkling_shutdown" ok "$trapline";; esac
case "$trapline" in *vision-mac*coder-mac*) expect "the existing trap reaps are kept" ok ok;; *) expect "the existing trap reaps are kept" ok "$trapline";; esac
expect "the startup adoption calls inkling_adopt" 1 "$(grep -c '^inkling_adopt$' "$ka")"
expect "the main loop calls inkling_tick once, inside the loop" 1 "$(grep -c '^  inkling_tick$' "$ka")"

# --- memory backstop: INKLING_MIN_FREE_GB defers a respawn and logs it -----------------------------------------------
unset -f guard_single ensure_mlx reap_pat uph lsof pgrep 2>/dev/null
. "$tmp/ens.sh"
PROBE_FAILS_MAX=3
MEMARGS=""; MEM=1; STARTED=0
mem_ok()      { MEMARGS="$MEMARGS $1"; return "$MEM"; }
lsof()        { return 1; }
uph()         { return 1; }
start_inkling() { STARTED=$((STARTED+1)); }
rlog; INKLING_PID=0; INKLING_DEADLINE=0
ensure_mlx 8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling "$INKLING_MIN_FREE_GB" inkling_up
expect "memory short: respawn deferred, start_inkling not called" 0 "$STARTED"
expect "the backstop is asked with the inkling floor (27)" " 27" "$MEMARGS"
has "the deferral is logged" "inkling-mac down; reclaimable RAM < 27G — deferring respawn (memory backstop)" "$LOGF"
MEM=0; ensure_mlx 8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling "$INKLING_MIN_FREE_GB" inkling_up
expect "memory ok: start_inkling is called" 1 "$STARTED"
has "the main loop passes INKLING_MIN_FREE_GB and inkling_up to ensure_mlx" 'ensure_mlx 8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling "$INKLING_MIN_FREE_GB" inkling_up' "$ka"

# --- logs stay on internal storage (launchd opens them before exec; TCC blocks external volumes) -----------------------
has "the server log goes under \$LOGDIR" '>> "$LOGDIR/inkling-mac.log" 2>&1' "$ka"
has "LOGDIR is under \$HOME" 'LOGDIR="$HOME/.qwen-coprocessor-stack/logs"' "$ka"
expect "no inkling log path names a volume" 0 "$(grep -i 'inkling' "$ka" | grep -c '/Volumes/[A-Za-z]*/[^ ]*\.log')"

# --- slots that were there before are untouched --------------------------------------------------------------------------
expect "coder_prov_ok is still defined once" 1 "$(grep -c '^coder_prov_ok(){$' "$ka")"
expect "coder-mac still reaps by CODER_PAT in the loop" 1 "$(grep -c 'reap_pat "\$CODER_PAT" coder-mac; CODER_PID=0' "$ka")"

[ "$fails" -eq 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
