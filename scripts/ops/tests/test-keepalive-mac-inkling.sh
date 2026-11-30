#!/bin/bash
# Offline test for the inkling-mac slot of keepalive-mac.sh (RDR-017 P2, bead gj36.3.7, and the
# reap-pattern residual of dogv S6). Functions are extracted from the script and driven with
# stubs. Nothing here starts an inkling or MLX server, signals a process, or reads the live
# manifest for a verdict that depends on it: the gate runs against a temp manifest built here
# (one fake phlegethon@<commit12> entry for a stub binary, plus a copy of the real
# inkling-2-mini-gguf@23c938b0 entry) with the real provenance.py.
# The "binary" is a shell script that writes its argv to a file and exits; the GGUF is a sparse
# stand-in at the manifested size.
# Usage: bash scripts/ops/tests/test-keepalive-mac-inkling.sh   (~6 s). KEEPALIVE_MAC=<file>
# points it at a mutated copy of the script. Exits non-zero if any case is wrong.
# Also covers the coder-mac / inkling-mac mutual exclusion (bead mnz4, RDR-017 G2f), both directions.
set -u
here=$(cd "$(dirname "$0")" && pwd)
ka="${KEEPALIVE_MAC:-$here/../keepalive-mac.sh}"
REPO_ROOT=$(cd "$here/../../.." && pwd)
tmp=$(mktemp -d)
# A fatal error under set -u inside a `||` list can end this shell with status 0 and no summary line (seen with a
# mutated keepalive), so the exit trap fails any run that did not reach the last line.
finished=0
trap 'rc=$?; rm -rf "$tmp"; if [ "$finished" != 1 ]; then [ "$rc" -ne 0 ] || rc=1; echo "FAIL: the test ended before its last line (status $rc)"; fi; exit $rc' EXIT
fails=0
expect() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: want [$2] got [$3]"; fails=$((fails+1)); fi; }
has()    { if grep -qF -- "$2" "$3" 2>/dev/null; then echo "ok   $1"; else echo "FAIL $1: [$2] not in $3"; fails=$((fails+1)); fi; }
hasnt()  { if grep -qF -- "$2" "$3" 2>/dev/null; then echo "FAIL $1: [$2] found in $3"; fails=$((fails+1)); else echo "ok   $1"; fi; }

# --- extract -------------------------------------------------------------------------------
: > "$tmp/fns.sh"
for f in py_bounded inkling_prov_timeout inkling_resolve_bin inkling_exe_shape_ok inkling_prov_ok inkling_other_engine inkling_refuse \
         inkling_up start_inkling inkling_tick inkling_health_code inkling_py_timeout inkling_log_overrides inkling_realpath \
         inkling_argv_ok inkling_stale_ok inkling_alert_foreign inkling_adopt_gate inkling_gate_listener inkling_adopt inkling_shutdown \
         coder_server_up inkling_server_up coder_blocks_inkling inkling_refuse_coder \
         notify_sam inkling_is_engine inkling_has_gguf_open inkling_kill_engine inkling_tcc_watch; do
  sed -n "/^$f(){\$/,/^}\$/p" "$ka" >> "$tmp/fns.sh"
  grep -q "^$f(){\$" "$tmp/fns.sh" || { echo "FAIL: $f not found in $ka"; exit 1; }
done
grep '^kpid(){' "$ka" >> "$tmp/fns.sh"   # a one-line function
grep -q '^kpid(){' "$tmp/fns.sh" || { echo "FAIL: kpid not found in $ka"; exit 1; }
sed -n '/^start_coder() {$/,/^}$/p' "$ka" >> "$tmp/fns.sh"
grep -q '^start_coder() {$' "$tmp/fns.sh" || { echo "FAIL: start_coder not found in $ka"; exit 1; }
# the real server-up probes, kept apart: the main shell replaces them with switches after sourcing fns.sh
for f in coder_server_up inkling_server_up; do sed -n "/^$f(){\$/,/^}\$/p" "$ka"; done > "$tmp/mx.sh"
[ "$(grep -c '(){$' "$tmp/mx.sh")" -eq 2 ] || { echo "FAIL: the server-up probes not found in $ka"; exit 1; }
sed -n '/^ensure_mlx() {$/,/^}$/p' "$ka" > "$tmp/ens.sh"
grep -q 'PROBE_FAILS_MAX' "$tmp/ens.sh" || { echo "FAIL: ensure_mlx block not found in $ka"; exit 1; }
grep -E '^(INKLING_[A-Z_]+|CODER_ENABLED|CODER_OFF_FILE|PROV_MANIFEST|PROV_PY_TIMEOUT|PROV_PY_TIMEOUT_DEFAULT|CODER_PAT|REASON_PAT|VISION_PAT)=' "$ka" \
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
inst="$INKLING_RUNTIMES_DIR/phlegethon-%s/phlegethon"
args="serve-openai -m /Volumes/x/Inkling-2-Mini-Q4_K_M.gguf -c 131072 --effort 0.9 --port 8086 --host 127.0.0.1"
for h in 0123456789ab 9f8e7d6c5b4a deadbeefcafe 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef; do
  expect "INKLING_PAT matches the install dir phlegethon-$h" 1 "$(m "$INKLING_PAT" "$(printf "$inst" "$h") $args")"
done
b="$(printf "$inst" 0123456789ab) serve-openai -m /x.gguf"
expect "INKLING_PAT matches with the port last"           1 "$(m "$INKLING_PAT" "$b --port 8086")"
expect "INKLING_PAT matches with args after the port"     1 "$(m "$INKLING_PAT" "$b --port 8086 --host 127.0.0.1")"
expect "INKLING_PAT spares port 80861"                    0 "$(m "$INKLING_PAT" "$b --port 80861 --host 127.0.0.1")"
expect "INKLING_PAT spares port 80861 at line end"        0 "$(m "$INKLING_PAT" "$b --port 80861")"
expect "INKLING_PAT spares port 8085"                     0 "$(m "$INKLING_PAT" "$b --port 8085 --host 127.0.0.1")"
expect "INKLING_PAT spares a build tree"                  0 "$(m "$INKLING_PAT" "/tmp/phlegethon-build/target/release/phlegethon serve-openai -m /x.gguf --port 8086 --host 127.0.0.1")"
expect "INKLING_PAT spares the checkout's own binary"     0 "$(m "$INKLING_PAT" "/Volumes/SanHell/git/phlegethon/target/release/phlegethon serve-openai -m /x.gguf --port 8086")"
# anchored under the runtimes directory (bead 41t3 item 3): a phlegethon-<hex> directory anywhere else holding the
# engine, as a checkout or a hand-copied build might, is not this slot's server and must not be reaped
expect "INKLING_PAT spares phlegethon-<hex>/phlegethon outside the runtimes dir"  0 "$(m "$INKLING_PAT" "/Users/x/phlegethon-0123456789ab/phlegethon serve-openai -m /x.gguf --port 8086")"
expect "INKLING_PAT spares a hex dir in another runtimes dir"            0 "$(m "$INKLING_PAT" "/Users/x/other/runtimes/phlegethon-0123456789ab/phlegethon serve-openai -m /x.gguf --port 8086")"
expect "INKLING_PAT spares the runtimes dir as the tail of a longer path" 0 "$(m "$INKLING_PAT" "/mnt$INKLING_RUNTIMES_DIR/phlegethon-0123456789ab/phlegethon serve-openai -m /x.gguf --port 8086")"
expect "INKLING_PAT spares the runtimes dir with one dot-position changed" 0 "$(m "$INKLING_PAT" "$(printf '%s' "$INKLING_RUNTIMES_DIR" | sed 's/\.qwen/Xqwen/')/phlegethon-0123456789ab/phlegethon serve-openai -m /x.gguf --port 8086")"
expect "INKLING_PAT spares a nested hex dir below the install dir"        0 "$(m "$INKLING_PAT" "$INKLING_RUNTIMES_DIR/phlegethon-0123456789ab/x/phlegethon serve-openai -m /x.gguf --port 8086")"
expect "LEGACY-ERISINKY: INKLING_PAT does not match the pre-rename install (erisinky-<hex>/inkling): nothing old is recognised"  0 "$(m "$INKLING_PAT" "$INKLING_RUNTIMES_DIR/erisinky-0123456789ab/inkling serve-openai -m /x.gguf --port 8086")"
expect "INKLING_PAT spares a non-hex install dir"         0 "$(m "$INKLING_PAT" "/Users/x/runtimes/phlegethon-build/phlegethon serve-openai -m /x.gguf --port 8086")"
expect "INKLING_PAT spares another subcommand"            0 "$(m "$INKLING_PAT" "$(printf "$inst" 0123456789ab) run -m /x.gguf --port 8086")"
coder="python /v/bin/mlx_lm.server --model /snap --host 0.0.0.0 --port 8085 --temp 0.7"
vision="Python /v/bin/mlx_vlm.server --model m/Qwen2.5-VL --host 0.0.0.0 --port 8083"
expect "INKLING_PAT spares coder-mac"                     0 "$(m "$INKLING_PAT" "$coder")"
expect "INKLING_PAT spares vision-mac"                    0 "$(m "$INKLING_PAT" "$vision")"
expect "CODER_PAT spares inkling-mac"                     0 "$(m "$CODER_PAT" "$b --port 8086")"
expect "VISION_PAT spares inkling-mac"                    0 "$(m "$VISION_PAT" "$b --port 8086")"

# --- fixtures: stub binary, sparse GGUF, temp manifest -------------------------------------------------
export STUB_OUT="$tmp/stub-argv"
cat > "$tmp/stub-phlegethon" <<'EOF'
#!/bin/sh
printf '%s\n' "$@" > "$STUB_OUT"
EOF
chmod +x "$tmp/stub-phlegethon"
PYTHON=$(command -v python3)
PROV="$REPO_ROOT/scripts/ops/provenance/provenance.py"
PROV_MANIFEST="$tmp/MANIFEST.json"
# The fixture script goes to a file first: a heredoc inside < <(...) is mis-parsed by /bin/bash 3.2 (launchd's shell).
cat > "$tmp/mkfix.py" <<'EOF'
import hashlib, json, sys
real, out, binary = sys.argv[1:]
sha = hashlib.sha256(open(binary, "rb").read()).hexdigest()
gguf = next(a for a in json.load(open(real))["artifacts"] if a["id"] == "inkling-2-mini-gguf@23c938b0")
size = len(open(binary, "rb").read())
commit = "abcdef012345" + "0" * 28   # commit12 is abcdef012345; the install dir is named by the binary's hash, not by it
# A complete self-built entry: the serve path (check-path --verify-sha256) runs the schema and check_self_built_entry on it.
fake = {"id": "phlegethon@abcdef012345", "kind": "runtime", "status": "verified", "trust_tier": "self-built",
        "format": "binary", "verified_on": ["mac"], "verified_at": "2026-11-29T00:00:00Z",
        "source": {"host": "local", "repo": "Hellblazer/phlegethon", "revision": commit},
        "build": {"repo": "Hellblazer/phlegethon", "commit": commit, "commit12": commit[:12],
                  "rustc_vV": "rustc 1.95.0 (59807616e 2026-04-14)\nbinary: rustc\nhost: aarch64-apple-darwin\nrelease: 1.95.0",
                  "cargo_V": "cargo 1.95.0 (f2d3ce0bd 2026-03-21)", "cargo_lock_sha256": "c" * 64,
                  "remap_targets": ["/build/phlegethon", "/cargo"], "link_args": ["-Wl,-S"],
                  "target_dir": "/tmp/phlegethon-build/target",
                  "build_command": "cargo build --release --locked --offline --target-dir /tmp/phlegethon-build/target",
                  "build_env": {"PHLEGETHON_COMMIT": commit}, "macos_sdk": "26.2",
                  "ld_v": "@(#)PROGRAM:ld PROJECT:ld-1230.1", "clt_pkg_version": "26.2.0.0.1.1764812424",
                  "reproduced_on": ["laptop"]},
        "files": [{"path": "phlegethon-%s/phlegethon" % sha[:12], "sha256": sha, "size": size}]}
json.dump({"schema_version": 1, "artifacts": [fake, gguf]}, open(out, "w"))
print(sha[:12], gguf["files"][0]["size"])
EOF
fixout=$("$PYTHON" "$tmp/mkfix.py" "$REPO_ROOT/models/MANIFEST.json" "$PROV_MANIFEST" "$tmp/stub-phlegethon")
read -r BINSHA12 GGUF_SIZE <<EOF
$fixout
EOF
[ -n "${BINSHA12:-}" ] && [ "${GGUF_SIZE:-0}" -gt 0 ] || { echo "FAIL: fixture build produced nothing (vacuous run)"; exit 1; }
RT="$HOME/.qwen-coprocessor-stack/runtimes"
BIN_EPOCH=1700000000; BIN_TOUCH=$(date -j -f %s "$BIN_EPOCH" +%Y%m%d%H%M.%S)   # the binary's mtime, fixed, for the stale-image cases
mkbin() { rm -rf "$RT"; mkdir -p "$RT/phlegethon-$BINSHA12"; cp "$tmp/stub-phlegethon" "$RT/phlegethon-$BINSHA12/phlegethon"; touch -t "$BIN_TOUCH" "$RT/phlegethon-$BINSHA12/phlegethon"; }
mkgguf() { rm -f "$tmp/Inkling-2-Mini-Q4_K_M.gguf"; truncate -s "$GGUF_SIZE" "$tmp/Inkling-2-Mini-Q4_K_M.gguf"; }
mkbin; mkgguf
INKLING_MANIFEST_ID="phlegethon@abcdef012345"
INKLING_BIN=""                       # derive from the manifest, the production default
INKLING_GGUF="$tmp/Inkling-2-Mini-Q4_K_M.gguf"
INKLING_RUNTIMES_DIR="$RT"
MIN_FREE_GB=6; PROVENANCE_ENFORCE=1; PROV_REASON=""; INKLING_REFUSED=""; LOAD_BUDGET=900; PROV_PY_TIMEOUT=20; PROV_PY_TIMEOUT_DEFAULT=20; INKLING_EXE=""
INKLING_GATE_PID=0; INKLING_GATE_STATE=""; INKLING_GATE_T=0; INKLING_GATE_RETRY_AT=0; INKLING_GATE_STREAK=0; INKLING_GATE_ALERT=""; INKLING_GATE_ALERT_T=0
. "$tmp/fns.sh"
# From here the server-up probes are switches (CODER_UP, INK_UP) and the coder slot is off, so the cases below run as
# they did before the exclusion existed; the exclusion block sets them. The real probes are tested through mx.sh.
CODER_UP=0; INK_UP=0; CODER_ENABLED=0; CODER_EXCL_REFUSED=0; CODER_BLOCK_WHY=""; CODER_PID=0
coder_server_up()  { [ "$CODER_UP" = 1 ]; }
inkling_server_up() { [ "$INK_UP" = 1 ]; }
LOGF="$tmp/log.txt"; : > "$LOGF"
log() { echo "$*" >> "$LOGF"; }
rlog() { : > "$LOGF"; }

# --- inkling_resolve_bin: the install path comes from the manifest entry's binary hash ---------------
inkling_resolve_bin; expect "default INKLING_BIN is runtimes/phlegethon-<binsha12>/phlegethon" "$RT/phlegethon-$BINSHA12/phlegethon" "$INKLING_EXE"
expect "binsha12 is not the commit12 in the id" 1 "$([ "$BINSHA12" != abcdef012345 ] && echo 1 || echo 0)"
INKLING_BIN="$tmp/override/phlegethon-0000000000aa/phlegethon"; inkling_resolve_bin; expect "an INKLING_BIN override wins" "$INKLING_BIN" "$INKLING_EXE"; INKLING_BIN=""
INKLING_MANIFEST_ID="phlegethon@unset"; inkling_resolve_bin; rc=$?
expect "an id with no manifest entry does not resolve (no crash)" 1 "$rc"
INKLING_MANIFEST_ID="phlegethon@abcdef012345"

# --- inkling_resolve_bin takes the install path from provenance.py install-path (bead zteb) -----------------------
# The formula lives in provenance.py only. A stub interpreter answers with a path the formula could not give, so a
# script that still computed it itself would return the real one; the stub also records its arguments.
cat > "$tmp/py-ip" <<'EOF'
#!/bin/bash
echo "$*" >> "$IP_CALLS"
case "$IP_MODE" in
  ok)    echo "/stub/runtimes/phlegethon-aaaaaaaaaaaa/phlegethon" ;;
  fail)  echo "refusing: stub install-path failure" >&2; exit 3 ;;
  empty) ;;
esac
EOF
chmod +x "$tmp/py-ip"
export IP_CALLS="$tmp/ip-calls"; rm -f "$IP_CALLS"
keepPY=$PYTHON; PYTHON="$tmp/py-ip"; export IP_MODE=ok
inkling_resolve_bin; rc=$?
expect "the resolved path is what install-path printed" "0|/stub/runtimes/phlegethon-aaaaaaaaaaaa/phlegethon" "$rc|$INKLING_EXE"
expect "one call, install-path with the manifest, the id and the runtimes dir" \
  "$PROV install-path --manifest $PROV_MANIFEST --id phlegethon@abcdef012345 --runtimes-dir $INKLING_RUNTIMES_DIR" "$(cat "$IP_CALLS")"
rm -f "$IP_CALLS"; INKLING_BIN="$tmp/override/phlegethon-0000000000aa/phlegethon"; inkling_resolve_bin
expect "an INKLING_BIN override calls nothing" 0 "$([ -f "$IP_CALLS" ] && echo 1 || echo 0)"; INKLING_BIN=""
IP_MODE=fail; PROV_REASON=""; inkling_resolve_bin; rc=$?
expect "install-path failing: no resolution, no fallback path" "1|" "$rc|$INKLING_EXE"
case "$PROV_REASON" in *"no install path for phlegethon@abcdef012345"*"stub install-path failure"*) expect "the reason names the id and carries the tool's message" ok ok;; *) expect "the reason names the id and carries the tool's message" "no install path...stub..." "$PROV_REASON";; esac
IP_MODE=empty; PROV_REASON=""; INKLING_EXE=""; inkling_resolve_bin; rc=$?
expect "install-path printing nothing (exit 0): no resolution" "1|" "$rc|$INKLING_EXE"
PYTHON=$keepPY
# LEGACY-ERISINKY: the real tool on a copy of the real manifest, for the published erisinky@ self-built entry. The keepalive no
# longer serves that name, but provenance.py still reads the entry (install-path is its one formula). Delete this block with the entry.
cp "$REPO_ROOT/models/MANIFEST.json" "$tmp/real-manifest.json"
keepM=$PROV_MANIFEST; keepR=$INKLING_RUNTIMES_DIR
PROV_MANIFEST="$tmp/real-manifest.json"; INKLING_RUNTIMES_DIR=runtimes; INKLING_MANIFEST_ID="erisinky@234938483af0"
inkling_resolve_bin; rc=$?
expect "the real entry erisinky@234938483af0 resolves to runtimes/erisinky-3bb579f77731/inkling" "0|runtimes/erisinky-3bb579f77731/inkling" "$rc|$INKLING_EXE"
PROV_MANIFEST=$keepM; INKLING_RUNTIMES_DIR=$keepR; INKLING_MANIFEST_ID="phlegethon@abcdef012345"; INKLING_EXE=""
# end LEGACY-ERISINKY

# --- inkling_prov_ok -------------------------------------------------------------------------------
inkling_prov_ok; expect "intact binary and correct-size GGUF pass" 0 $?
expect "PROV_REASON is empty on a pass" "" "$PROV_REASON"

mkbin; printf 'X' | dd of="$RT/phlegethon-$BINSHA12/phlegethon" bs=1 seek=20 count=1 conv=notrunc 2>/dev/null
expect "the tampered binary has the manifested size" "$(wc -c < "$tmp/stub-phlegethon" | tr -d ' ')" "$(wc -c < "$RT/phlegethon-$BINSHA12/phlegethon" | tr -d ' ')"
inkling_prov_ok; expect "one changed byte in the binary refuses" 1 $?
case "$PROV_REASON" in *sha256*) expect "the reason names the hash mismatch" ok ok;; *) expect "the reason names the hash mismatch" "sha256..." "$PROV_REASON";; esac
mkbin

printf x >> "$tmp/Inkling-2-Mini-Q4_K_M.gguf"
inkling_prov_ok; expect "a GGUF stand-in one byte too long refuses" 1 $?
case "$PROV_REASON" in *size*) expect "the reason names the size" ok ok;; *) expect "the reason names the size" "size..." "$PROV_REASON";; esac
mkgguf; truncate -s $((GGUF_SIZE - 1)) "$tmp/Inkling-2-Mini-Q4_K_M.gguf"
inkling_prov_ok; expect "a GGUF stand-in one byte too short refuses" 1 $?
mkgguf

rm "$RT/phlegethon-$BINSHA12/phlegethon"
inkling_prov_ok; expect "a missing binary refuses" 1 $?
mkbin; rm "$tmp/Inkling-2-Mini-Q4_K_M.gguf"
inkling_prov_ok; expect "a missing GGUF refuses" 1 $?
case "$PROV_REASON" in *missing*) expect "the reason says missing" ok ok;; *) expect "the reason says missing" "missing..." "$PROV_REASON";; esac
mkgguf

INKLING_MANIFEST_ID="phlegethon@unset"
inkling_prov_ok; expect "an unknown manifest id refuses" 1 $?
INKLING_MANIFEST_ID="phlegethon@abcdef012345"

# the real manifest has no phlegethon entry yet: the slot must refuse, not crash
keep=$PROV_MANIFEST; PROV_MANIFEST="$REPO_ROOT/models/MANIFEST.json"; INKLING_MANIFEST_ID="phlegethon@unset"
inkling_prov_ok; expect "the live manifest (no phlegethon entry) refuses" 1 $?
PROV_MANIFEST=$keep; INKLING_MANIFEST_ID="phlegethon@abcdef012345"

# the binary must sit in a phlegethon-<hex>/ dir, or INKLING_PAT could not see the server
INKLING_BIN="$tmp/elsewhere/phlegethon"; mkdir -p "$tmp/elsewhere"; cp "$tmp/stub-phlegethon" "$INKLING_BIN"
inkling_prov_ok; expect "a binary outside phlegethon-<hex>/ refuses (the reap pattern could not see it)" 1 $?
INKLING_BIN=""
# a phlegethon-<hex>/ directory is not enough: it must be under the runtimes dir (bead 41t3 item 3), or the reap
# pattern, which is anchored there, could not see the server
INKLING_BIN="$tmp/elsewhere/phlegethon-0123456789ab/phlegethon"; mkdir -p "$tmp/elsewhere/phlegethon-0123456789ab"; cp "$tmp/stub-phlegethon" "$INKLING_BIN"
inkling_prov_ok; expect "a binary in a hex dir outside the runtimes dir refuses" 1 $?
case "$PROV_REASON" in *"not under a phlegethon-<hex>/ install directory in $INKLING_RUNTIMES_DIR"*) expect "and the reason names the runtimes dir" ok ok;; *) expect "and the reason names the runtimes dir" "...in $INKLING_RUNTIMES_DIR" "$PROV_REASON";; esac
INKLING_BIN=""

# a symlinked binary is refused by check-path: the gate must carry that through
mkbin; mv "$RT/phlegethon-$BINSHA12/phlegethon" "$tmp/real-phlegethon"; ln -s "$tmp/real-phlegethon" "$RT/phlegethon-$BINSHA12/phlegethon"
inkling_prov_ok; expect "a symlinked binary refuses" 1 $?
mkbin

# exactly two checks, with the right flags: the binary is hashed, the GGUF never is
cat > "$tmp/py-record" <<EOF
#!/bin/bash
echo "\$*" >> "$tmp/py-calls"
exit 0
EOF
chmod +x "$tmp/py-record"; rm -f "$tmp/py-calls"
keepPY=$PYTHON; PYTHON="$tmp/py-record"; INKLING_BIN="$RT/phlegethon-$BINSHA12/phlegethon"
inkling_prov_ok; expect "a stub interpreter that accepts everything passes" 0 $?
expect "exactly two check-path calls" 2 "$(grep -c check-path "$tmp/py-calls")"
expect "the binary check hashes (--verify-sha256) under its phlegethon id" 1 "$(grep -c -- "check-path $INKLING_BIN .*--id phlegethon@abcdef012345 .*--verify-sha256" "$tmp/py-calls")"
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
case "$PROV_REASON" in "install-path lookup timed out"*) expect "and it is the install-path lookup that was cut" ok ok;; *) expect "and it is the install-path lookup that was cut" "install-path lookup timed out..." "$PROV_REASON";; esac
PYTHON=$keepPY; PROV_PY_TIMEOUT=20

# --- inkling_other_engine / one engine at a time ----------------------------------------------------------
PGREP_ALL=""; PGREP_OURS=""
pgrep() {
  [ "$1" = -f ] || return 2
  if [ "$2" = "$INKLING_PAT" ]; then [ -n "$PGREP_OURS" ] && { printf '%s\n' $PGREP_OURS; return 0; }; return 1; fi
  # the engine pattern is the script's own (bead 41t3 item 1): any other pattern finds nothing, so a function that
  # stopped using INKLING_ENGINE_PAT would report no engine and fail the cases below
  if [ "$2" = "$INKLING_ENGINE_PAT" ]; then [ -n "$PGREP_ALL" ] && { printf '%s\n' $PGREP_ALL; return 0; }; return 1; fi
  return 1
}
PGREP_ALL=""; PGREP_OURS=""
expect "no engine running: nothing reported" "" "$(inkling_other_engine)"
PGREP_ALL="501"; PGREP_OURS="501"
expect "only our own slot's server: nothing reported" "" "$(inkling_other_engine)"
PGREP_ALL="501 777"; PGREP_OURS="501"
expect "a second engine is reported (pid 777)" 777 "$(inkling_other_engine)"
PGREP_ALL="888"; PGREP_OURS=""
expect "a CLI/bench engine alone is reported" 888 "$(inkling_other_engine)"
# the real pgrep pattern, taken from the script (not copied): executable basename only; not the keepalive, not a
# path that merely contains phlegethon. Loosening it in the script to a bare `phlegethon` fails the spare cases below.
eng="$INKLING_ENGINE_PAT"
expect "the engine pattern is read from the script (not empty)" 1 "$([ -n "$eng" ] && echo 1 || echo 0)"
for line in "/x/target/release/phlegethon serve-openai --port 8086" "phlegethon run" "/x/phlegethon"; do
  expect "engine regex matches [$line]" 1 "$(m "$eng" "$line")"
done
expect "LEGACY-ERISINKY: engine regex does not match the pre-rename binary [/x/inkling serve-openai]" 0 "$(m "$eng" "/x/inkling serve-openai --port 8086")"
for line in "bash /Volumes/SanHell/git/qwen-coprocessor-stack/scripts/ops/keepalive-mac.sh" "vim /x/phlegethon" "/Volumes/SanHell/git/phlegethon/target/release/cargo build" "/x/inkling-ikv serve-openai" "tail -f /x/phlegethon-abc/phlegethon.log"; do
  expect "engine regex spares [$line]" 0 "$(m "$eng" "$line")"
done
expect "inkling_other_engine passes INKLING_ENGINE_PAT to pgrep, not a pattern of its own" 0 "$(sed -n '/^inkling_other_engine(){$/,/^}$/p' "$ka" | grep -c "pgrep -f '")"

# --- start_inkling ---------------------------------------------------------------------------------------------
REAPS=""; reap_pat() { REAPS="$REAPS|$1:$2"; }
reset() { rlog; REAPS=""; INKLING_PID=0; INKLING_DEADLINE=0; INKLING_REFUSED=""; INKLING_READY=0; INKLING_STARTS=0; INKLING_NEXT_START=0
          PGREP_ALL=""; PGREP_OURS=""; PROV_REASON=""; PROVENANCE_ENFORCE=1; rm -f "$STUB_OUT" "$LOGDIR/inkling-mac.log"; mkbin; mkgguf; }
reset; start_inkling; wait "$INKLING_PID" 2>/dev/null
expect "an intact slot spawns the stub binary" 1 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
LAUNCHED="$RT/phlegethon-$BINSHA12/phlegethon $(tr '\n' ' ' < "$STUB_OUT" | sed 's/ $//')"   # the argv start_inkling recorded, as ps shows it
has "the launch passes -m with the manifested GGUF" "-m
$INKLING_GGUF" "$STUB_OUT"
has "the launch passes --port 8086" "--port
8086" "$STUB_OUT"
has "the launch passes --host 127.0.0.1" "--host
127.0.0.1" "$STUB_OUT"
has "the launch passes -c from INKLING_CTX" "-c
$INKLING_CTX" "$STUB_OUT"
inkling_argv_ok "$LAUNCHED"; expect "the gate accepts the launch line start_inkling actually ran (coupling, gj36.3.9 S3)" 0 $?
expect "the old server is reaped by INKLING_PAT before the spawn" "|$INKLING_PAT:inkling-mac" "$REAPS"
expect "a load deadline is armed" 1 "$([ "$INKLING_DEADLINE" -gt "$(date +%s)" ] && echo 1 || echo 0)"
has "spawn is logged" "inkling-mac spawned (pid" "$LOGF"
expect "a pid is recorded" 1 "$([ "$INKLING_PID" -gt 0 ] && echo 1 || echo 0)"
rm -f "$STUB_OUT"; start_inkling; wait 2>/dev/null
expect "a second start inside the backoff does not spawn" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
INKLING_EFFORT=0.5; INKLING_NEXT_START=0; start_inkling; wait 2>/dev/null
has "INKLING_EFFORT reaches --effort" "--effort
0.5" "$STUB_OUT"; INKLING_EFFORT=0.9

reset; printf 'X' | dd of="$RT/phlegethon-$BINSHA12/phlegethon" bs=1 seek=20 count=1 conv=notrunc 2>/dev/null
start_inkling; start_inkling
has "a tampered binary logs REFUSING" "REFUSING to launch inkling-mac" "$LOGF"
expect "REFUSING is logged once per streak" 1 "$(grep -c REFUSING "$LOGF")"
reset; truncate -s $((GGUF_SIZE + 1)) "$INKLING_GGUF"; start_inkling; start_inkling
expect "the same cause (a wrong-size GGUF) twice: one REFUSING line, though the tool's timestamp differs" 1 "$(grep -c REFUSING "$LOGF")"
rm "$INKLING_GGUF"; start_inkling; start_inkling
expect "a different cause with no good state in between: a new REFUSING line" 2 "$(grep -c REFUSING "$LOGF")"
has "and it names the new cause" "missing $INKLING_GGUF" "$LOGF"
reset; printf 'X' | dd of="$RT/phlegethon-$BINSHA12/phlegethon" bs=1 seek=20 count=1 conv=notrunc 2>/dev/null
start_inkling
expect "a tampered binary is not spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
expect "a refusal reaps nothing" "" "$REAPS"
reset; truncate -s $((GGUF_SIZE + 1)) "$INKLING_GGUF"; start_inkling
has "a wrong-size GGUF logs REFUSING" "REFUSING to launch inkling-mac" "$LOGF"
expect "a wrong-size GGUF is not spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
reset; rm "$INKLING_GGUF"; start_inkling
has "a missing GGUF logs REFUSING" "REFUSING to launch inkling-mac" "$LOGF"
reset; rm "$RT/phlegethon-$BINSHA12/phlegethon"; start_inkling
has "a missing binary logs REFUSING" "REFUSING to launch inkling-mac" "$LOGF"
reset; INKLING_MANIFEST_ID="phlegethon@unset"; start_inkling; rc=$?
has "a missing manifest entry logs REFUSING" "REFUSING to launch inkling-mac" "$LOGF"
has "and names the id" "phlegethon@unset" "$LOGF"
expect "and start_inkling returns 0 (no crash, loop goes on)" 0 "$rc"
expect "and nothing spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
INKLING_MANIFEST_ID="phlegethon@abcdef012345"

# bypass: QWEN_PROVENANCE_ENFORCE=0 logs and launches
reset; PROVENANCE_ENFORCE=0; printf 'X' | dd of="$RT/phlegethon-$BINSHA12/phlegethon" bs=1 seek=20 count=1 conv=notrunc 2>/dev/null
start_inkling; wait "$INKLING_PID" 2>/dev/null
has "the bypass is logged" "PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0)" "$LOGF"
hasnt "the bypass does not log REFUSING" "REFUSING" "$LOGF"
expect "the bypass launches the tampered binary" 1 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
reset; PROVENANCE_ENFORCE=0; INKLING_MANIFEST_ID="phlegethon@unset"; start_inkling
has "the bypass still refuses when there is no binary to run" "REFUSING to launch inkling-mac" "$LOGF"
expect "and spawns nothing" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
has "and the refusal says an unreadable manifest also needs INKLING_BIN set" "with an unreadable manifest it also needs INKLING_BIN set" "$LOGF"
INKLING_MANIFEST_ID="phlegethon@abcdef012345"

# under the bypass an INKLING_BIN outside phlegethon-<hex>/ is refused: INKLING_PAT could not see or reap that server
reset; PROVENANCE_ENFORCE=0; INKLING_BIN="$tmp/elsewhere/phlegethon"; mkdir -p "$tmp/elsewhere"; cp "$tmp/stub-phlegethon" "$INKLING_BIN"; start_inkling; wait 2>/dev/null
has "the bypass refuses a binary outside phlegethon-<hex>/" "REFUSING to launch inkling-mac" "$LOGF"
hasnt "and does not log a bypass" "PROVENANCE BYPASS" "$LOGF"
expect "and spawns nothing" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
INKLING_BIN=""

# install-path failing refuses the slot by name, enforced or bypassed: nothing falls back to a computed path
# (bead zteb). The bypass cannot launch what has no resolved path.
keepPY=$PYTHON; PYTHON="$tmp/py-ip"; IP_MODE=fail
for enf in 1 0; do
  reset; PROVENANCE_ENFORCE=$enf; start_inkling; wait 2>/dev/null
  has "install-path failing (enforce=$enf) logs REFUSING" "REFUSING to launch inkling-mac — no install path for phlegethon@abcdef012345" "$LOGF"
  expect "install-path failing (enforce=$enf): nothing spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
  hasnt "install-path failing (enforce=$enf): no bypass is logged" "PROVENANCE BYPASS" "$LOGF"
done
IP_MODE=empty; reset; start_inkling; wait 2>/dev/null
has "install-path printing nothing logs REFUSING" "REFUSING to launch inkling-mac — no install path for phlegethon@abcdef012345" "$LOGF"
expect "install-path printing nothing: nothing spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
PYTHON=$keepPY

# one engine at a time: refuse while any other inkling engine runs, bypass or not
reset; PGREP_ALL="501 4242"; PGREP_OURS="501"; start_inkling
has "another engine logs REFUSING" "REFUSING to launch inkling-mac — another phlegethon engine is running (pid 4242)" "$LOGF"
expect "another engine: nothing spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
expect "another engine: our own server is not reaped on a refusal" "" "$REAPS"
reset; PROVENANCE_ENFORCE=0; PGREP_ALL="4242"; start_inkling
has "the bypass does not lift the one-engine rule" "another phlegethon engine is running (pid 4242)" "$LOGF"
expect "bypass + another engine: nothing spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
reset; PGREP_ALL="4242"; start_inkling; start_inkling
expect "the one-engine refusal is logged once per streak" 1 "$(grep -c 'another phlegethon engine' "$LOGF")"
PGREP_ALL=""; start_inkling; wait 2>/dev/null
expect "once the other engine is gone the slot spawns" 1 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"

# --- coder-mac / inkling-mac mutual exclusion (bead mnz4, RDR-017 G2f), both directions ----------------------------
# The real server-up probes, in a subshell with recording stubs: what counts as "up", and that a disabled inkling slot
# makes no call at all. (The main shell's coder_server_up and inkling_server_up are test switches, CODER_UP and INK_UP.)
mxprobe() {  # $1 = function, rest = env; stubs: pgrep succeeds for $PG_PAT, lsof for a listener on $LS_PORT
  ( . "$tmp/mx.sh"; PROBES=""
    pgrep() { PROBES="$PROBES|pgrep:$2"; [ "$2" = "${PG_PAT:-none}" ]; }
    lsof()  { PROBES="$PROBES|lsof:$*"; case "$*" in *"TCP:${LS_PORT:-0} "*) return 0 ;; *) return 1 ;; esac; }
    "$1"; echo "$?$PROBES" )
}
m_none=$(PG_PAT="" LS_PORT=0 INKLING_ENABLED=1 mxprobe coder_server_up)
expect "coder_server_up: no process, no listener: not up" "1|pgrep:$CODER_PAT|lsof:-tiTCP:8085 -sTCP:LISTEN" "$m_none"
expect "coder_server_up: a process matching CODER_PAT is up (no lsof needed)" "0|pgrep:$CODER_PAT" "$(PG_PAT="$CODER_PAT" mxprobe coder_server_up)"
expect "coder_server_up: a listener on :8085 alone is up" "0|pgrep:$CODER_PAT|lsof:-tiTCP:8085 -sTCP:LISTEN" "$(LS_PORT=8085 mxprobe coder_server_up)"
expect "coder_server_up: a listener on :8086 is not coder-mac" 1 "$(LS_PORT=8086 mxprobe coder_server_up | cut -c1)"
expect "inkling_server_up: slot disabled: not up, and no pgrep or lsof call" "1" "$(INKLING_ENABLED=0 PG_PAT="$INKLING_PAT" LS_PORT=8086 mxprobe inkling_server_up)"
expect "inkling_server_up: enabled, nothing running: not up" "1|pgrep:$INKLING_PAT|lsof:-tiTCP:8086 -sTCP:LISTEN" "$(INKLING_ENABLED=1 PG_PAT="" LS_PORT=0 mxprobe inkling_server_up)"
expect "inkling_server_up: a process matching INKLING_PAT is up" "0|pgrep:$INKLING_PAT" "$(INKLING_ENABLED=1 PG_PAT="$INKLING_PAT" mxprobe inkling_server_up)"
expect "inkling_server_up: a listener on :8086 alone is up" "0|pgrep:$INKLING_PAT|lsof:-tiTCP:8086 -sTCP:LISTEN" "$(INKLING_ENABLED=1 LS_PORT=8086 mxprobe inkling_server_up)"
expect "inkling_server_up: a listener on :8085 is not inkling-mac" 1 "$(INKLING_ENABLED=1 LS_PORT=8085 mxprobe inkling_server_up | cut -c1)"

# coder_blocks_inkling: the server, or an enabled slot with no off file
CODER_UP=0; CODER_ENABLED=1; rm -f "$CODER_OFF_FILE"; CODER_BLOCK_WHY=""
coder_blocks_inkling; expect "coder slot enabled, no off file, no server: blocks" 0 $?
case "$CODER_BLOCK_WHY" in *"slot is enabled"*"$CODER_OFF_FILE is absent"*) expect "and says how to hand the memory over" ok ok;; *) expect "and says how to hand the memory over" "slot is enabled...off file absent" "$CODER_BLOCK_WHY";; esac
mkdir -p "$(dirname "$CODER_OFF_FILE")"; touch "$CODER_OFF_FILE"
coder_blocks_inkling; expect "coder slot enabled but held off, no server: does not block" 1 $?
CODER_UP=1; CODER_BLOCK_WHY=""; coder_blocks_inkling; expect "coder server up (even with the off file present): blocks" 0 $?
expect "and says its server is running" "its server is running on :8085" "$CODER_BLOCK_WHY"
CODER_UP=0; rm -f "$CODER_OFF_FILE"; CODER_ENABLED=0
coder_blocks_inkling; expect "coder slot disabled, no server: does not block" 1 $?

# start_inkling is refused while coder-mac is up or enabled, once per state change, and nothing is signalled
rm -f "$tmp/py-calls"; keepPY=$PYTHON; PYTHON="$tmp/py-record"
reset; CODER_UP=1; start_inkling; start_inkling
expect "coder server up: inkling-mac is not spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
has "coder server up: REFUSING to launch inkling-mac, naming coder-mac" "REFUSING to launch inkling-mac — coder-mac is up (its server is running on :8085)" "$LOGF"
expect "the refusal is logged once for two ticks" 1 "$(grep -c REFUSING "$LOGF")"
expect "nothing is reaped (neither server is stopped)" "" "$REAPS"
expect "the gate is not even consulted (no python call needed to refuse)" 0 "$([ -f "$tmp/py-calls" ] && echo 1 || echo 0)"
PYTHON=$keepPY
CODER_UP=0; start_inkling; wait 2>/dev/null
expect "coder-mac gone and its slot disabled: the slot spawns" 1 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
expect "and the exclusion refusal is cleared" "" "$INKLING_REFUSED"
rm -f "$STUB_OUT"; INKLING_NEXT_START=0; CODER_UP=1; start_inkling
expect "coder-mac back up: refused again, and logged again (a new state change)" 2 "$(grep -c "REFUSING to launch inkling-mac — coder-mac is up" "$LOGF")"
reset; CODER_UP=0; CODER_ENABLED=1; rm -f "$CODER_OFF_FILE"; start_inkling
expect "coder slot enabled and not held off, server not yet up: inkling-mac is not spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
has "and the refusal names the off file" "$CODER_OFF_FILE is absent" "$LOGF"
touch "$CODER_OFF_FILE"; INKLING_NEXT_START=0; start_inkling; wait 2>/dev/null
expect "touch the coder off file: inkling-mac spawns" 1 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
rm -f "$CODER_OFF_FILE"; CODER_ENABLED=0
# the bypass lifts the provenance gate and nothing else: it does not lift the exclusion
reset; PROVENANCE_ENFORCE=0; CODER_UP=1; start_inkling
expect "QWEN_PROVENANCE_ENFORCE=0 does not lift the exclusion" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
CODER_UP=0

# start_coder is refused while inkling-mac serves; never stops it; once per state change
coder_prov_ok() { PROV_REASON="stub: not manifested"; return 1; }
INK_UP=1; INKLING_ENABLED=1; CODER_EXCL_REFUSED=0; CODER_REFUSED=0; PROVENANCE_ENFORCE=1; CODER_PID=0; rlog; REAPS=""
start_coder; start_coder
has "inkling serving: REFUSING to launch coder-mac" "REFUSING to launch coder-mac — inkling-mac is serving" "$LOGF"
expect "logged once for two ticks" 1 "$(grep -c "REFUSING to launch coder-mac — inkling-mac" "$LOGF")"
hasnt "the provenance gate is not reached while inkling serves" "stub: not manifested" "$LOGF"
expect "coder-mac is not spawned and inkling-mac is not reaped" "0|" "$CODER_PID|$REAPS"
INK_UP=0; start_coder
has "inkling gone: start_coder goes on to its own gate" "REFUSING to launch coder-mac — stub: not manifested" "$LOGF"
expect "and the exclusion refusal is cleared" 0 "$CODER_EXCL_REFUSED"
INK_UP=1; start_coder
expect "inkling back: refused again, and logged again" 2 "$(grep -c "REFUSING to launch coder-mac — inkling-mac" "$LOGF")"
INK_UP=0; INKLING_ENABLED=0; unset -f coder_prov_ok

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
PSCALLS="$tmp/pscalls"; rm -f "$PSCALLS"
ps()           { case "$*" in *lstart=*) printf '%s\n' "$PS_LSTART" ;; *) echo x >> "$PSCALLS"; printf '%s\n' "$PS_OUT" ;; esac; }
lstart()       { date -j -f %s "$1" "+%a %b %e %H:%M:%S %Y"; }   # ps -o lstart= format for an epoch
pscount()      { if [ -f "$PSCALLS" ]; then wc -l < "$PSCALLS" | tr -d ' '; else echo 0; fi; }
good()         { PS_OUT="$RT/phlegethon-$BINSHA12/phlegethon serve-openai -m $INKLING_GGUF -c 131072 --effort 0.9 --port 8086 --host 127.0.0.1"; PS_LSTART=$(lstart $((BIN_EPOCH + 500))); }
greset()       { INKLING_GATE_PID=0; INKLING_GATE_STATE=""; INKLING_GATE_T=0; INKLING_GATE_RETRY_AT=0; INKLING_GATE_STREAK=0
                 INKLING_GATE_ALERT=""; INKLING_GATE_ALERT_T=0; INKLING_FOREIGN_PID=0; INKLING_FOREIGN_T=0; INKLING_PID=0; INKLING_DEADLINE=0; PROVENANCE_ENFORCE=1
                 CALLS=""; rm -f "$PSCALLS"; rlog; mkbin; mkgguf; good; LISTENER=4711; ALIVE=1; PGREP_OUT=4711; HCODE=200; SECONDS=1000; FAKE_CTIME=$BIN_EPOCH; }
FAKE_CTIME=$BIN_EPOCH
stat()         { case "$*" in *"-f %c"*) printf '%s\n' "$FAKE_CTIME" ;; *) command stat "$@" ;; esac; }   # ctime cannot be set, so the test supplies it
tamper()       { printf 'X' | dd of="$RT/phlegethon-$BINSHA12/phlegethon" bs=1 seek=20 count=1 conv=notrunc 2>/dev/null; touch -t "$BIN_TOUCH" "$RT/phlegethon-$BINSHA12/phlegethon"; }
INKLING_OFF_FILE="$tmp/inkling-mac.off"; rm -f "$INKLING_OFF_FILE"
SERVING=0; ALIVE=0
mkbin; mkgguf
unset SECONDS   # a plain variable from here on, so the retry and hourly cases can set the clock and the gate run time cannot move it

# INKLING_ENABLED=0: no ps, lsof, pgrep, curl or python call from any entry point
INKLING_ENABLED=0; CALLS=""; INKLING_PID=0; keepPY=$PYTHON; PYTHON="$tmp/py-record"; rm -f "$tmp/py-calls"
INKLING_GATE_STATE=""; INKLING_GATE_PID=0; PS_OUT="x"
inkling_tick; inkling_shutdown; SERVING=1; ALIVE=1; PGREP_OUT=4711; inkling_adopt; touch "$INKLING_OFF_FILE"; inkling_tick; rm -f "$INKLING_OFF_FILE"
expect "INKLING_ENABLED=0: tick, shutdown and adopt touch nothing (no pgrep, no reap, no probe)" "" "$CALLS"
expect "INKLING_ENABLED=0: no lsof and no /health request either" 0 "$([ -f "$tmp/probes" ] && echo 1 || echo 0)"
expect "INKLING_ENABLED=0: no ps call" 0 "$(pscount)"
expect "INKLING_ENABLED=0: no python call" 0 "$([ -f "$tmp/py-calls" ] && echo 1 || echo 0)"
expect "INKLING_ENABLED=0: no pid adopted" 0 "$INKLING_PID"
PYTHON=$keepPY; SERVING=0; ALIVE=0

# the script's own start-up statements (from the shutdown trap to the loop), run with the slot off: no inkling probe
# (bead 41t3 item 2). The script is a loop and cannot be sourced; the block is cut out and run in a subshell with the
# same recording stubs. A run with the slot on is the positive control: the stubs do see a probe when there is one.
startblk=$(sed -n '/^trap /,/^while true; do$/p' "$ka" | sed '$d')
expect "the start-up block is found (it ends with inkling_adopt)" 1 "$(printf '%s\n' "$startblk" | tail -n 1 | grep -c '^inkling_adopt$')"
expect "no top-level statement that mentions inkling or probes its port or processes precedes the start-up block" 0 \
  "$(awk '/^trap /{exit} /^[a-zA-Z_][a-zA-Z0-9_]*\(\)[ ]*\{/{f=1} f&&/^}/{f=0; next} !f&&!/^#/&&!/^[A-Z_]+=/&&!/^[[:space:]]/&&NF' "$ka" | grep -Eci 'inkling|8086|lsof|pgrep|pkill|curl')"
expect "no top-level assignment before it runs a command on inkling's port or processes" 0 \
  "$(grep -E '^[A-Za-z_]+=.*\$\(' "$ka" | grep -Ec '8086|lsof|pgrep|pkill')"
for en in 0 1; do
  rm -f "$tmp/probes" "$PSCALLS" "$tmp/py-calls"; CALLS=""; rlog; LISTENER=""; PS_OUT="x"; INKLING_ENABLED=$en
  keepPY=$PYTHON; PYTHON="$tmp/py-record"
  ( CODER_ENABLED=0; REASON_ENABLED=0; up() { CALLS="$CALLS|up:$*"; return 1; }; eval "$startblk"; printf '%s' "$CALLS" > "$tmp/startcalls" )
  PYTHON=$keepPY
  if [ "$en" = 0 ]; then
    expect "slot off: the start-up statements call no pgrep, reap, up or uph" "" "$(cat "$tmp/startcalls")"
    expect "slot off: no lsof and no curl at start" 0 "$([ -f "$tmp/probes" ] && echo 1 || echo 0)"
    expect "slot off: no ps and no python at start" "0/0" "$(pscount)/$([ -f "$tmp/py-calls" ] && echo 1 || echo 0)"
  else
    expect "slot on (positive control): the start-up statements do probe :8086" 1 "$([ -f "$tmp/probes" ] && echo 1 || echo 0)"
  fi
  has "the start-up line reports inkling-mac enabled=$en" "inkling-mac enabled=$en)" "$LOGF"
done
INKLING_ENABLED=0

INKLING_ENABLED=1; greset; LISTENER=""; ALIVE=0; CALLS=""; inkling_tick
expect "enabled tick, nothing on :8086: guard_single then ensure_mlx with the 27 GB floor and inkling_up" \
  "|guard:$INKLING_PAT 8086 inkling-mac|ensure:8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling 27 inkling_up" "$CALLS"
expect "nothing on :8086: no ps call" 0 "$(pscount)"
touch "$INKLING_OFF_FILE"; ALIVE=0; CALLS=""; inkling_tick
expect "off-file, nothing running: nothing happens" "|pgrep:-f $INKLING_PAT" "$CALLS"
ALIVE=1; CALLS=""; INKLING_PID=9; INKLING_DEADLINE=5; inkling_tick
expect "off-file, running: reaps by INKLING_PAT and does not ensure" "|pgrep:-f $INKLING_PAT|reap:$INKLING_PAT inkling-mac" "$CALLS"
expect "off-file reap clears pid and deadline" "0/0" "$INKLING_PID/$INKLING_DEADLINE"
rm -f "$INKLING_OFF_FILE"; ALIVE=0

# startup adoption (the gate is exercised in depth below)
greset; inkling_adopt
expect "enabled, a serving server (/health 200) on :8086: adopted with its pid" 4711 "$INKLING_PID"
expect "adoption arms a readiness budget" 1 "$([ "$INKLING_DEADLINE" -gt "$(date +%s)" ] && echo 1 || echo 0)"
has "adoption is logged" "inkling-mac already serving (pid 4711)" "$LOGF"
greset; HCODE=503; inkling_adopt
expect "a server still loading (/health 503) is adopted too (a restart mid-load must not reap it)" 4711 "$INKLING_PID"
expect "and gets the load deadline, as coder gets through /v1/models" 1 "$([ "$INKLING_DEADLINE" -gt "$(( $(date +%s) + LOAD_BUDGET - 5 ))" ] && echo 1 || echo 0)"
has "the loading adoption is logged" "inkling-mac already loading (pid 4711, /health 503)" "$LOGF"
greset; HCODE=000; inkling_adopt
expect "a recognised listener that does not answer /health is not adopted" 0 "$INKLING_PID"
greset; HCODE=500; inkling_adopt
expect "a recognised listener answering /health 500 is not adopted" 0 "$INKLING_PID"
for code in 200 503; do
  greset; PGREP_OUT=999; HCODE=$code; PS_OUT="/elsewhere/phlegethon serve-openai --port 8086"; inkling_adopt
  expect "a listener INKLING_PAT does not recognise is not adopted (/health $code)" "0/0" "$INKLING_PID/$INKLING_DEADLINE"
  has "and alerts, naming the pid and argv0 (/health $code)" "ALERT inkling-mac: foreign listener on :8086 (pid 4711, /elsewhere/phlegethon) is not gated" "$LOGF"
  expect "and no gate state is recorded (/health $code)" "/0" "$INKLING_GATE_STATE/$INKLING_GATE_PID"
done
greset; PGREP_OUT=""; inkling_adopt
expect "a listener with no inkling process at all is not adopted" 0 "$INKLING_PID"
greset; LISTENER=""; inkling_adopt
expect "enabled, nothing on :8086: nothing adopted" 0 "$INKLING_PID"
hasnt "and nothing is logged" "adopt" "$LOGF"

# --- the adopt gate (bead mfe3): argv0 == INKLING_EXE, -m == the manifested GGUF, then inkling_prov_ok ---------
chk_refuse() {  # $1 = case name, $2 = text the ALERT must carry; the tick must touch nothing
  CALLS=""; rlog; inkling_tick
  expect "$1: the tick runs no guard_single, ensure_mlx or reap" "" "$CALLS"
  has "$1: ALERT is logged" "ALERT inkling-mac adopt gate: " "$LOGF"
  has "$1: and names the cause" "$2" "$LOGF"
  has "$1: and says the server is left running" "left running" "$LOGF"
  expect "$1: the refusal is recorded for the pid" "refused/4711" "$INKLING_GATE_STATE/$INKLING_GATE_PID"
  expect "$1: never adopted" "0/0" "$INKLING_PID/$INKLING_DEADLINE"
}
greset; inkling_tick
expect "a manifested listener passes: guard_single and ensure_mlx run" \
  "|guard:$INKLING_PAT 8086 inkling-mac|ensure:8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling 27 inkling_up" "$CALLS"
expect "the pass is recorded for the pid" "pass/4711" "$INKLING_GATE_STATE/$INKLING_GATE_PID"
hasnt "a pass logs no ALERT" "ALERT" "$LOGF"
SECONDS=$((SECONDS + 10)); inkling_tick
expect "a passed pid is not re-gated within the hour (one ps call so far)" 1 "$(pscount)"
SECONDS=$((SECONDS + 3600)); inkling_tick
expect "it is re-gated after the hour (hourly re-gate)" 2 "$(pscount)"
greset; inkling_tick; LISTENER=4712; PGREP_OUT=4712; SECONDS=$((SECONDS + 5)); inkling_tick
expect "a new pid is re-gated at once" 2 "$(pscount)"
expect "and the pass is recorded for the new pid" "pass/4712" "$INKLING_GATE_STATE/$INKLING_GATE_PID"

greset; PS_OUT="/Users/x/.qwen-coprocessor-stack/runtimes/phlegethon-aaaaaaaaaaaa/phlegethon serve-openai -m $INKLING_GGUF -c 131072 --port 8086"
chk_refuse "argv0 in another install dir" "not $RT/phlegethon-$BINSHA12/phlegethon"
greset; PS_OUT="$RT/phlegethon-$BINSHA12/phlegethon serve-openai -m /Volumes/x/Other-Model.gguf -c 131072 --port 8086"
chk_refuse "a different -m GGUF" "not $INKLING_GGUF"
greset; PS_OUT="$RT/phlegethon-$BINSHA12/phlegethon serve-openai -c 131072 --port 8086"
chk_refuse "no -m at all" "found 0"
greset; PS_OUT=""
chk_refuse "an unreadable command line" "cannot read the command line"
greset; tamper
chk_refuse "a tampered binary on disk" "sha256"
greset; truncate -s $((GGUF_SIZE + 1)) "$INKLING_GGUF"
chk_refuse "a wrong-size GGUF" "size"
greset; INKLING_MANIFEST_ID="phlegethon@unset"
chk_refuse "an unknown manifest id" "phlegethon@unset"
INKLING_MANIFEST_ID="phlegethon@abcdef012345"
greset; PS_OUT="/elsewhere/phlegethon serve-openai -m $INKLING_GGUF"
inkling_adopt
expect "startup adoption refuses a listener that fails the gate: no pid" 0 "$INKLING_PID"
has "and alerts" "ALERT inkling-mac adopt gate: " "$LOGF"
expect "and never signals it (no reap, no guard)" "" "$CALLS"

# --- argv: the engine's parser takes -m and --model as aliases and the last one wins (phlegethon src/main.rs:128) ---
G="$INKLING_GGUF"; E="$RT/phlegethon-$BINSHA12/phlegethon"; T="--port 8086 --host 127.0.0.1"
argv_refused() {  # $1 = case name, $2 = argv after the executable, $3 = text the ALERT must carry
  greset; PS_OUT="$E $2"
  chk_refuse "$1" "$3"
}
argv_passes() {   # $1 = case name, $2 = argv after the executable
  greset; PS_OUT="$E $2"; CALLS=""; inkling_tick
  expect "$1: accepted" "pass/4711" "$INKLING_GATE_STATE/$INKLING_GATE_PID"
}
argv_refused "-m GOOD -m EVIL"            "serve-openai -m $G -m /Volumes/x/Evil.gguf -c 131072 $T" "found 2"
argv_refused "-m EVIL -m GOOD"            "serve-openai -m /Volumes/x/Evil.gguf -m $G -c 131072 $T" "found 2"
argv_refused "-m GOOD --model EVIL"       "serve-openai -m $G --model /Volumes/x/Evil.gguf -c 131072 $T" "found 2"
argv_refused "--model GOOD -m EVIL"       "serve-openai --model $G -m /Volumes/x/Evil.gguf -c 131072 $T" "found 2"
argv_refused "-m GOOD -m GOOD (twice)"    "serve-openai -m $G -m $G -c 131072 $T" "found 2"
argv_refused "--model EVIL alone"         "serve-openai --model /Volumes/x/Evil.gguf -c 131072 $T" "not $G"
argv_refused "-m with no value (last)"    "serve-openai -c 131072 $T -m" "missing a value"
argv_refused "--model with no value"      "serve-openai -m $G -c 131072 $T --model" "missing a value"
argv_refused "-m GOOD then a bare -m"     "serve-openai -m $G -m" "missing a value"
argv_refused "-m=GOOD"                    "serve-openai -m=$G -c 131072 $T" "unexpected argument"
argv_refused "--model=GOOD"               "serve-openai --model=$G -c 131072 $T" "unexpected argument"
argv_refused "a positional argument"      "serve-openai -m $G -c 131072 $T $G" "unexpected argument"
argv_refused "an unlisted flag (--kv8)"   "serve-openai -m $G -c 131072 $T --kv8" "unexpected argument"
argv_refused "an unlisted value flag"     "serve-openai -m $G -c 131072 $T --adapter /x/evil.ilora" "unexpected argument"
argv_refused "another subcommand"         "run -m $G -c 131072 $T" "subcommand"
argv_refused "--host 0.0.0.0"             "serve-openai -m $G -c 131072 --port 8086 --host 0.0.0.0" "host"
argv_refused "--host given twice"         "serve-openai -m $G -c 131072 --port 8086 --host 127.0.0.1 --host 0.0.0.0" "host"
argv_refused "--host 127.0.0.1 given twice"  "serve-openai -m $G -c 131072 --port 8086 --host 127.0.0.1 --host 127.0.0.1" "host"
argv_refused "--port 8086 given twice"       "serve-openai -m $G -c 131072 --port 8086 --port 8086 --host 127.0.0.1" "port"
argv_refused "--host with no value"       "serve-openai -m $G -c 131072 --port 8086 --host" "missing a value"
argv_refused "--host=0.0.0.0"             "serve-openai -m $G -c 131072 --port 8086 --host=0.0.0.0" "unexpected argument"
argv_refused "--port given twice"         "serve-openai -m $G -c 131072 --port 8086 --port 9999 --host 127.0.0.1" "port"
argv_refused "a different --port"         "serve-openai -m $G -c 131072 --port 9999 --host 127.0.0.1" "port"
argv_refused "no --port (the default is 8765)" "serve-openai -m $G -c 131072 --host 127.0.0.1" "port"
argv_refused "--port=8086"                "serve-openai -m $G -c 131072 --port=8086 --host 127.0.0.1" "unexpected argument"
expect "the launch line is the one recorded from start_inkling, not a literal here" 1 "$(printf '%s' "$LAUNCHED" | grep -c 'serve-openai')"
argv_passes  "the launch line start_inkling recorded" "${LAUNCHED#"$E "}"
argv_passes  "--model as the only model flag"    "serve-openai --model $G -c 131072 --effort 0.9 --port 8086 --host 127.0.0.1"
argv_passes  "--host absent (the engine's default is 127.0.0.1)" "serve-openai -m $G -c 131072 --effort 0.9 --port 8086"
argv_passes  "flags in another order"            "serve-openai --host 127.0.0.1 --port 8086 --ctx 131072 --model $G"

# --- stale image: a binary newer than the process that runs it ---------------------------------------------------
greset; PS_LSTART=$(lstart $((BIN_EPOCH - 1000)))
chk_refuse "binary newer than the process start" "newer than"
greset; PS_LSTART=$(lstart $((BIN_EPOCH - 1)))
chk_refuse "binary one second newer than the process start" "newer than"
greset; PS_LSTART=$(lstart "$BIN_EPOCH"); inkling_tick
expect "binary mtime equal to the process start second: accepted" "pass/4711" "$INKLING_GATE_STATE/$INKLING_GATE_PID"
greset; PS_LSTART=$(lstart $((BIN_EPOCH + 1))); inkling_tick
expect "binary older than the process start: accepted" "pass/4711" "$INKLING_GATE_STATE/$INKLING_GATE_PID"
greset; PS_LSTART="   $(lstart $((BIN_EPOCH + 500)))    "; inkling_tick
expect "a start time padded with blanks, as ps prints it, is accepted" "pass/4711" "$INKLING_GATE_STATE/$INKLING_GATE_PID"
greset; PS_LSTART="$(lstart $((BIN_EPOCH + 500)))   
   "; inkling_tick
expect "a start time followed by a blank line is accepted" "pass/4711" "$INKLING_GATE_STATE/$INKLING_GATE_PID"
greset; PS_LSTART=$(lstart 1701777600); inkling_tick
expect "a start time with a one-digit day (two blanks after the month) is accepted" "pass/4711" "$INKLING_GATE_STATE/$INKLING_GATE_PID"
greset; FAKE_CTIME=""
chk_refuse "an unreadable binary change time (fails closed)" "cannot read the change time"
greset; FAKE_CTIME="soon"
chk_refuse "a non-numeric binary change time (fails closed)" "cannot read the change time"
# cp -p and rsync -t keep the mtime of the build; the ctime is when this copy was made and cannot be set
greset; PS_LSTART=$(lstart $((BIN_EPOCH + 500))); FAKE_CTIME=$((BIN_EPOCH + 5000))
expect "the binary's mtime is older than the process start (the cp -p case)" 1 "$([ "$(command stat -f %m "$RT/phlegethon-$BINSHA12/phlegethon")" -lt "$(date -j -f %s $((BIN_EPOCH + 500)) +%s)" ] && echo 1 || echo 0)"
chk_refuse "a ctime later than the process start, with an old mtime (cp -p, rsync -t)" "newer than"
greset; PS_LSTART=$(lstart $((BIN_EPOCH + 500))); FAKE_CTIME=$((BIN_EPOCH + 500)); inkling_tick
expect "a ctime equal to the process start second is accepted" "pass/4711" "$INKLING_GATE_STATE/$INKLING_GATE_PID"
greset; PS_LSTART="not a date"
chk_refuse "an unparseable process start time (fails closed)" "cannot parse the start time"
greset; PS_LSTART=""
chk_refuse "an empty process start time (fails closed)" "cannot parse the start time"
greset; PS_LSTART="$(lstart $((BIN_EPOCH + 500))) trailing"
chk_refuse "a start time with trailing text (fails closed)" "cannot parse the start time"

# retry cadence: 60 s, then 300 s, one alert per cause and then hourly, silent in between
greset; PS_OUT="/elsewhere/phlegethon serve-openai -m $INKLING_GGUF"; inkling_tick
expect "first failure: retry in 60 s" 1060 "$INKLING_GATE_RETRY_AT"
SECONDS=1010; rlog; inkling_tick
expect "inside the retry window: no new gate run (one ps call)" 1 "$(pscount)"
expect "and no log line" 0 "$(wc -l < "$LOGF" | tr -d ' ')"
SECONDS=1061; rlog; inkling_tick
expect "after 60 s: the gate runs again (two ps calls)" 2 "$(pscount)"
expect "second failure: retry in 300 s" 1361 "$INKLING_GATE_RETRY_AT"
hasnt "the same cause is not alerted again" "ALERT" "$LOGF"
SECONDS=1362; inkling_tick
expect "after 300 s: the gate runs again (three ps calls)" 3 "$(pscount)"
expect "retry stays at 300 s" 1662 "$INKLING_GATE_RETRY_AT"
SECONDS=4700; rlog; inkling_tick
has "an hour after the first alert: ALERT again" "ALERT inkling-mac adopt gate: " "$LOGF"
SECONDS=5100; rlog; inkling_tick
hasnt "and not on the next gate run" "ALERT" "$LOGF"
# a provenance failure carries the tool's timestamp in its reason: the same cause still alerts once
greset; tamper; inkling_tick; SECONDS=1061; inkling_tick
expect "a tampered binary alerts once across two gate runs (the timestamp is not part of the cause)" 1 "$(grep -c 'ALERT inkling-mac adopt gate' "$LOGF")"
expect "and the gate did run twice" 2 "$(pscount)"
# recovery
greset; PS_OUT="/elsewhere/phlegethon serve-openai -m $INKLING_GGUF"; inkling_tick
good; SECONDS=9000; rlog; inkling_tick
expect "a fixed listener passes at the next gate run" "pass/4711" "$INKLING_GATE_STATE/$INKLING_GATE_PID"
has "and the recovery is logged" "inkling-mac adopt gate now passes (pid 4711)" "$LOGF"
# listener gone: state cleared, the tick manages :8086 again
greset; PS_OUT="/elsewhere/phlegethon serve-openai -m $INKLING_GGUF"; inkling_tick; LISTENER=""; CALLS=""; SECONDS=1010; inkling_tick
expect "the listener exits: refusal state cleared" "/0" "$INKLING_GATE_STATE/$INKLING_GATE_PID"
expect "and the tick runs guard_single and ensure_mlx again" "|guard:$INKLING_PAT 8086 inkling-mac|ensure:8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling 27 inkling_up" "$CALLS"
# a listener INKLING_PAT does not recognise (gj36.3.9 S1): alerted at start and then hourly, never gated, never
# reported UP, never signalled, and nothing is started beside it
greset; PGREP_OUT=999; PS_OUT="/elsewhere/phlegethon serve-openai --port 8086"; CALLS=""; inkling_tick
expect "a foreign listener: the tick runs no guard_single, ensure_mlx or reap (not UP, not killed, no spawn)" "" "$CALLS"
has "a foreign listener: ALERT with pid and argv0" "ALERT inkling-mac: foreign listener on :8086 (pid 4711, /elsewhere/phlegethon) is not gated" "$LOGF"
expect "a foreign listener: the gate did not run (no gate state)" "/0" "$INKLING_GATE_STATE/$INKLING_GATE_PID"
SECONDS=1010; rlog; inkling_tick
expect "the same foreign listener is not alerted again within the hour" 0 "$(wc -l < "$LOGF" | tr -d ' ')"
SECONDS=4601; rlog; inkling_tick
has "and is alerted again after the hour" "ALERT inkling-mac: foreign listener on :8086" "$LOGF"
LISTENER=4712; PGREP_OUT=999; SECONDS=4610; rlog; inkling_tick
has "a different foreign pid is alerted at once" "(pid 4712," "$LOGF"
LISTENER=""; CALLS=""; SECONDS=4620; inkling_tick
expect "the foreign listener exits: the tick manages :8086 again" "|guard:$INKLING_PAT 8086 inkling-mac|ensure:8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling 27 inkling_up" "$CALLS"
LISTENER=4712; PGREP_OUT=999; rlog; inkling_tick   # the same pid, back within the hour
has "a foreign listener that goes away and comes back (same pid, inside the hour) is alerted again" "(pid 4712," "$LOGF"
greset; PGREP_OUT=999; PS_OUT="/elsewhere/phlegethon serve-openai --port 8086"; inkling_adopt; SECONDS=1005; rlog; inkling_tick
expect "the start-up alert is not repeated by the first tick" 0 "$(wc -l < "$LOGF" | tr -d ' ')"
# a refused server is not reaped by the shutdown trap; a gated one is
greset; PS_OUT="/elsewhere/phlegethon serve-openai -m $INKLING_GGUF"; inkling_tick; CALLS=""; inkling_shutdown
expect "shutdown does not reap a server the gate refused" "" "$CALLS"
greset; inkling_tick; CALLS=""; inkling_shutdown
expect "shutdown reaps a gated server by INKLING_PAT" "|reap:$INKLING_PAT inkling-mac" "$CALLS"
# QWEN_PROVENANCE_ENFORCE=0: a failed gate logs the bypass and the server is managed as before
greset; PROVENANCE_ENFORCE=0; tamper; inkling_tick
has "the bypass is logged for an adopted server" "PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): adopted server not verified" "$LOGF"
hasnt "and no ALERT" "ALERT" "$LOGF"
expect "and the tick goes on to ensure_mlx" 1 "$(printf '%s' "$CALLS" | grep -c '|ensure:')"
PROVENANCE_ENFORCE=1
greset; CALLS=""; inkling_shutdown
expect "enabled shutdown reaps by INKLING_PAT" "|reap:$INKLING_PAT inkling-mac" "$CALLS"
INKLING_ENABLED=0; PROVENANCE_ENFORCE=1; mkbin; mkgguf; LISTENER=4711

# --- mutual exclusion in the tick and in adoption (bead mnz4) --------------------------------------------------------------
INKLING_ENABLED=1
greset; CODER_UP=1; inkling_adopt
expect "adopt: inkling serving while coder-mac's server is up: not adopted" "0/0" "$INKLING_PID/$INKLING_DEADLINE"
has "and REFUSING to adopt is logged" "REFUSING to adopt inkling-mac — coder-mac is up (its server is running on :8085)" "$LOGF"
expect "and the adopt gate did not run (no ps call, no gate state)" "0|" "$(pscount)|$INKLING_GATE_STATE"
greset; CODER_UP=0; CODER_ENABLED=1; rm -f "$CODER_OFF_FILE"; inkling_adopt
expect "adopt: coder slot merely enabled, its server down: the running inkling server is still adopted" 4711 "$INKLING_PID"
CODER_ENABLED=0
greset; CODER_UP=1; CALLS=""; inkling_tick; inkling_tick
expect "tick: both servers up: no gate, guard_single, ensure_mlx or reap (nothing is stopped)" "" "$CALLS"
expect "tick: both up: one REFUSING line for two ticks" 1 "$(grep -c "REFUSING to run inkling-mac — coder-mac is up" "$LOGF")"
expect "tick: both up: the adopt gate did not run (no ps call)" 0 "$(pscount)"
CODER_UP=0; CALLS=""; inkling_tick
expect "tick: coder-mac gone: the tick manages inkling-mac again" "|guard:$INKLING_PAT 8086 inkling-mac|ensure:8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling 27 inkling_up" "$CALLS"
expect "tick: and the exclusion refusal is cleared" "" "$INKLING_REFUSED"
CODER_UP=1; CALLS=""; inkling_tick
expect "tick: both up again: logged again" 2 "$(grep -c "REFUSING to run inkling-mac — coder-mac is up" "$LOGF")"
# the coder slot is merely enabled, nothing listens on :8086: a tick between two start attempts must not re-arm the log line
greset; LISTENER=""; ALIVE=0; CODER_UP=0; CODER_ENABLED=1; rm -f "$CODER_OFF_FILE"; INKLING_REFUSED=""
start_inkling; inkling_tick; start_inkling
expect "slot-only block: one REFUSING line across start, tick, start (the tick does not clear it)" 1 "$(grep -c "REFUSING to launch inkling-mac" "$LOGF")"
CODER_ENABLED=0
# a foreign listener is still the foreign-listener case, not the exclusion one
greset; CODER_UP=1; PGREP_OUT=999; PS_OUT="/elsewhere/phlegethon serve-openai --port 8086"; CALLS=""; inkling_tick
has "a foreign listener beside coder-mac is alerted as foreign" "ALERT inkling-mac: foreign listener on :8086" "$LOGF"
hasnt "and not as the exclusion" "REFUSING" "$LOGF"
CODER_UP=0; INKLING_ENABLED=0

# --- overrides are logged (I1) ------------------------------------------------------------------------------------
(PROV_MANIFEST="$REPO_ROOT/models/MANIFEST.json"; INKLING_MANIFEST_ID="phlegethon@unset"; INKLING_BIN=""; rlog; inkling_log_overrides)
hasnt "no override line when nothing is overridden" "override:" "$LOGF"
(INKLING_MANIFEST_ID="phlegethon@unset"; INKLING_BIN=""; PROV_MANIFEST="/x/forged.json"; rlog; inkling_log_overrides)
has "PROV_MANIFEST from the environment is logged" "override: PROV_MANIFEST=/x/forged.json" "$LOGF"
(PROV_MANIFEST="$REPO_ROOT/models/MANIFEST.json"; INKLING_BIN=""; INKLING_MANIFEST_ID="phlegethon@abcdef012345"; rlog; inkling_log_overrides)
has "INKLING_MANIFEST_ID from the environment is logged" "override: INKLING_MANIFEST_ID=phlegethon@abcdef012345" "$LOGF"
(PROV_MANIFEST="$REPO_ROOT/models/MANIFEST.json"; INKLING_MANIFEST_ID="phlegethon@unset"; INKLING_BIN="/x/phlegethon-abc/phlegethon"; rlog; inkling_log_overrides)
has "INKLING_BIN from the environment is logged" "override: INKLING_BIN=/x/phlegethon-abc/phlegethon" "$LOGF"
expect "each override gets its own line" 3 "$( (PROV_MANIFEST=/m.json; INKLING_MANIFEST_ID=phlegethon@a; INKLING_BIN=/b; rlog; inkling_log_overrides; grep -c 'override:' "$LOGF") )"
expect "inkling_log_overrides is called once, at start" 1 "$(grep -c '^inkling_log_overrides$' "$ka")"

# --- QWEN_PROV_PY_TIMEOUT of 0 or a non-number falls back to the default bound (S3) ---------------------------------------
PROV_PY_TIMEOUT_DEFAULT=20
for v in 0 00 abc "" -5 1.5 "3 4"; do
  expect "a timeout of [$v] falls back to the default" 20 "$(PROV_PY_TIMEOUT="$v"; inkling_py_timeout)"
done
expect "a good timeout is kept" 7 "$(PROV_PY_TIMEOUT=7; inkling_py_timeout)"
expect "the shipped default is 20" 20 "$(. "$tmp/cfg.sh"; echo "$PROV_PY_TIMEOUT_DEFAULT")"
keepPY=$PYTHON; PYTHON="$tmp/py-sleep"; PROV_PY_TIMEOUT_DEFAULT=2
for v in 0 abc; do
  PROV_PY_TIMEOUT=$v; t0=$(date +%s); inkling_prov_ok 2>/dev/null; rc=$?; t1=$(date +%s)
  expect "timeout [$v]: a hung interpreter is still bounded (cut at the default, 2 s here)" "1/1" "$rc/$([ $((t1 - t0)) -lt 10 ] && echo 1 || echo 0)"
done
PYTHON=$keepPY; PROV_PY_TIMEOUT=20; PROV_PY_TIMEOUT_DEFAULT=20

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
# the deferral line is logged once per streak, not every tick (bead mnz4 item 3)
STARTED=0; MEM=1; rlog; INKLING_PID=0; INKLING_DEADLINE=0
ensure_mlx 8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling "$INKLING_MIN_FREE_GB" inkling_up
ensure_mlx 8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling "$INKLING_MIN_FREE_GB" inkling_up
ensure_mlx 8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling "$INKLING_MIN_FREE_GB" inkling_up
expect "memory short for three ticks: one deferral line" 1 "$(grep -c 'deferring respawn' "$LOGF")"
MEM=0; ensure_mlx 8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling "$INKLING_MIN_FREE_GB" inkling_up
MEM=1; ensure_mlx 8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling "$INKLING_MIN_FREE_GB" inkling_up
expect "a respawn re-arms the deferral line" 2 "$(grep -c 'deferring respawn' "$LOGF")"
expect "the deferral dedupe is per label" 1 "$(rlog; ensure_mlx 8085 coder-mac CODER_PID CODER_DEADLINE start_inkling 50 inkling_up; ensure_mlx 8085 coder-mac CODER_PID CODER_DEADLINE start_inkling 50 inkling_up; grep -c 'coder-mac down' "$LOGF")"

# --- a running inkling is restarted in place; a crashed one hands the memory to coder-mac (bead mnz4, review) --------------------
# Real start_inkling and start_coder again (the memory section replaced start_inkling with a stub): the sequence is inkling
# adopted while coder-mac.off was present, the coder slot re-enabled with no coder server, then inkling wedges.
. "$tmp/fns.sh"
coder_server_up()  { [ "$CODER_UP" = 1 ]; }
inkling_server_up() { [ "$INK_UP" = 1 ]; }
reap_pat() { REAPS="$REAPS|$1:$2"; }
pgrep() { return 1; }
MEM=0; PROBE_FAILS_MAX=3
reset; INKLING_ENABLED=1; CODER_ENABLED=1; CODER_UP=0; INK_UP=1; rm -f "$CODER_OFF_FILE"
INKLING_PROBE_FAILS=0; DEFER_LOGGED_inkling_mac=0
lsof() { echo 4711; }
wedged() { return 1; }
for i in 1 2; do ensure_mlx 8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling "$INKLING_MIN_FREE_GB" wedged; done
expect "wedged inkling, coder slot enabled but its server down: no restart before the third failed probe" "" "$REAPS"
ensure_mlx 8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling "$INKLING_MIN_FREE_GB" wedged; wait "$INKLING_PID" 2>/dev/null
expect "the third failed probe reaps the wedged server by INKLING_PAT" "|$INKLING_PAT:inkling-mac" "$REAPS"
expect "and restarts it in place (the stub binary ran)" 1 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
hasnt "and logs no exclusion refusal" "REFUSING" "$LOGF"
# the same slot state with a coder server up still refuses, wedged or not
reset; CODER_UP=1; INK_UP=1; start_inkling
expect "coder server up: a running inkling is not restarted (the server clause is unconditional)" "0|" "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)|$REAPS"
CODER_UP=0
# inkling crashed (no server): the slot clause refuses a fresh one, and coder-mac's start goes past the exclusion
reset; INK_UP=0; CODER_ENABLED=1; rm -f "$CODER_OFF_FILE"; start_inkling
expect "inkling crashed, coder slot enabled: a new inkling is refused" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
has "and the refusal names the coder slot" "its slot is enabled and $CODER_OFF_FILE is absent" "$LOGF"
coder_prov_ok() { PROV_REASON="stub: not manifested"; return 1; }
CODER_EXCL_REFUSED=0; CODER_REFUSED=0; PROVENANCE_ENFORCE=1; start_coder
has "and coder-mac's start is not refused by the exclusion (it reaches its own gate)" "REFUSING to launch coder-mac — stub: not manifested" "$LOGF"
unset -f coder_prov_ok wedged lsof pgrep
CODER_ENABLED=0; INKLING_ENABLED=0

# --- TCC fail-fast (RDR-017 close-critique S6) ---------------------------------------------------------------------------
# A new binary path without Full Disk Access hangs before it opens the GGUF. The watch kills that pid, alerts, notifies and
# backs the path off. The engines here are real processes (a stub that never opens the GGUF, one that holds it open, one
# that maps it and closes the fd, as phlegethon's gguf.rs does); lsof is the real one. Only the listener probe, the
# notification and the reap are stubs. Nothing signals a pid this section did not start.
unset -f ps stat lsof pgrep uph curl wedged 2>/dev/null
LISTENER=""; lsof() { [ -z "${LISTENER:-}" ] || echo "$LISTENER"; }   # the :8086 listener probe only; the watch's per-pid lsof is the real binary
NOTES=""; notify_sam() { NOTES="$NOTES|$1"; }
SECONDS=5000; INKLING_ENABLED=1; PROVENANCE_ENFORCE=1; INKLING_FIRST_OPEN_S=90; INKLING_TCC_BACKOFF_S=3600
cat > "$tmp/stub-hang" <<'EOF'
#!/bin/bash
exec -a "$0" sleep 300
EOF
cat > "$tmp/stub-fd" <<'EOF'
#!/bin/bash
exec 3<"$3"
exec -a "$0" sleep 300
EOF
cat > "$tmp/stub-map" <<'EOF'
#!/bin/bash
exec python3 -c 'import mmap,sys,time
f=open(sys.argv[1],"rb"); m=mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ); f.close(); time.sleep(300)' "$3"
EOF
XB="$RT/phlegethon-0123456789ab/phlegethon"
TCC_PIDS=""
# tcc_spawn <stub> <seconds until the first-open deadline>: a real engine process, armed as start_inkling arms it
tcc_spawn() {
  mkdir -p "$RT/phlegethon-0123456789ab"; cp "$tmp/$1" "$XB"; chmod +x "$XB"
  "$XB" serve-openai -m "$INKLING_GGUF" -c 131072 --effort 0.9 --port 8086 --host 127.0.0.1 >/dev/null 2>&1 & INKLING_PID=$!
  TCC_PIDS="$TCC_PIDS $INKLING_PID"
  INKLING_SPAWN_EXE="$XB"; INKLING_FIRST_OPEN_BY=$(( $(date +%s) + $2 )); INKLING_DEADLINE=$(( $(date +%s) + 900 ))
  INKLING_TCC_EXE=""; INKLING_TCC_T=0; NOTES=""; rlog; LISTENER=""
  sleep 1
  # python re-executes as Python.app, so ps no longer shows the stub path: the identity check is covered by its own case
  [ "$1" != stub-map ] || INKLING_SPAWN_EXE=$(ps -o command= -p "$INKLING_PID" | awk '{print $1}')
}
alive() { kill -0 "$1" 2>/dev/null && echo 1 || echo 0; }
settle() { local i; for i in $(seq 1 25); do kill -0 "$1" 2>/dev/null || return 0; sleep 0.2; done; }   # bounded, so a mutant that does not kill fails here instead of waiting out the stub (sleep 300)
tcc_cleanup() { for p in $TCC_PIDS; do kill "$p" 2>/dev/null; done; wait 2>/dev/null; TCC_PIDS=""; }

tcc_spawn stub-hang -1; p=$INKLING_PID
expect "setup: the stub engine is alive and holds no GGUF" 1 "$(alive $p)"
inkling_tcc_watch; settle "$p"
expect "never opened the GGUF, window over: that pid is killed" 0 "$(alive $p)"
has "ALERT names the binary" "ALERT inkling-mac: pid $p ($XB)" "$LOGF"
has "ALERT says to grant Full Disk Access" "Grant Full Disk Access to $XB" "$LOGF"
has "ALERT names the GGUF it never opened" "has not opened $INKLING_GGUF 90s after the spawn" "$LOGF"
expect "the notification is posted once" "|inkling_tcc" "$NOTES"
expect "pid, deadline and the watch are cleared" "0/0/0" "$INKLING_PID/$INKLING_DEADLINE/$INKLING_FIRST_OPEN_BY"
expect "the blocked path and its time are recorded" "$XB/5000" "$INKLING_TCC_EXE/$INKLING_TCC_T"
tcc_cleanup

tcc_spawn stub-hang 60; p=$INKLING_PID
inkling_tcc_watch
expect "inside the window the engine is left alone" 1 "$(alive $p)"
expect "inside the window: no alert, no notification, still armed" "|0" "$NOTES|$(grep -c ALERT "$LOGF")"
expect "inside the window the watch stays armed" 1 "$([ "$INKLING_FIRST_OPEN_BY" -gt 0 ] && echo 1 || echo 0)"
tcc_cleanup

tcc_spawn stub-fd -1; p=$INKLING_PID
inkling_has_gguf_open "$p"; expect "inkling_has_gguf_open sees the GGUF held on an fd" 0 $?
inkling_tcc_watch
expect "an engine holding the GGUF open is not killed, window over" 1 "$(alive $p)"
expect "an engine holding the GGUF open: no alert, no notification, watch disarmed" "|0|0" "$NOTES|$(grep -c ALERT "$LOGF")|$INKLING_FIRST_OPEN_BY"
tcc_cleanup

tcc_spawn stub-map -1; p=$INKLING_PID
inkling_has_gguf_open "$p"; expect "inkling_has_gguf_open sees a mapping whose fd was closed (gguf.rs)" 0 $?
inkling_tcc_watch
expect "an engine that mapped the GGUF and closed the fd is not killed" 1 "$(alive $p)"
tcc_cleanup

tcc_spawn stub-hang -1; p=$INKLING_PID; LISTENER=$p
inkling_tcc_watch
expect "a listener on :8086 ends the watch without a kill" "1/0/|0" "$(alive $p)/$INKLING_FIRST_OPEN_BY/$NOTES|$(grep -c ALERT "$LOGF")"
tcc_cleanup

tcc_spawn stub-hang -1; p=$INKLING_PID; INKLING_SPAWN_EXE="/nonexistent/phlegethon-ffffffffffff/phlegethon"
inkling_tcc_watch
expect "a pid that is not the engine this slot spawned (recycled) is not signalled" "1/0/|0" "$(alive $p)/$INKLING_FIRST_OPEN_BY/$NOTES|$(grep -c ALERT "$LOGF")"
tcc_cleanup

tcc_spawn stub-hang -1; p=$INKLING_PID; mkdir -p "$tmp/nolsof"; printf '#!/bin/sh\nexit 0\n' > "$tmp/nolsof/lsof"; chmod +x "$tmp/nolsof/lsof"
keepPATH=$PATH; PATH="$tmp/nolsof:$PATH"; inkling_tcc_watch; PATH=$keepPATH
expect "lsof that shows nothing is unknown, not blocked: no kill, no alert, still armed" "1|0|1" "$(alive $p)|$(grep -c ALERT "$LOGF")|$([ "$INKLING_FIRST_OPEN_BY" -gt 0 ] && echo 1 || echo 0)"
tcc_cleanup

tcc_spawn stub-hang -1; p=$INKLING_PID; INKLING_FIRST_OPEN_BY=0
inkling_tcc_watch
expect "not armed (adopted server, or the check disabled): nothing happens" "1|0" "$(alive $p)|$(grep -c ALERT "$LOGF")"
tcc_cleanup

tcc_spawn stub-hang -1; p=$INKLING_PID; kill "$p"; wait "$p" 2>/dev/null
inkling_tcc_watch
expect "an engine that already exited just disarms the watch" "0|0" "$INKLING_FIRST_OPEN_BY|$(grep -c ALERT "$LOGF")"
tcc_cleanup

# a block that is lifted: the path that hung once and now opens the GGUF is forgotten
tcc_spawn stub-fd -1; INKLING_TCC_EXE="$XB"; INKLING_TCC_T=4000
inkling_tcc_watch
expect "a path that now reads the GGUF is no longer held back" "" "$INKLING_TCC_EXE"
tcc_cleanup

# the kill is guarded: pid 0 and non-numbers signal nothing (kill 0 would hit the process group, this shell included)
sleep 30 & sentinel=$!
inkling_kill_engine 0 x; inkling_kill_engine "" x; inkling_kill_engine abc x
expect "inkling_kill_engine 0 / empty / abc signals nothing (same-group sleep survives)" 1 "$(alive $sentinel)"
kill $sentinel 2>/dev/null; wait $sentinel 2>/dev/null
# a TERM-proof engine is KILLed after the grace
cat > "$tmp/stub-deaf" <<'EOF'
#!/bin/bash
trap '' TERM
while :; do sleep 1; done
EOF
chmod +x "$tmp/stub-deaf"; "$tmp/stub-deaf" & dp=$!; sleep 0.5
inkling_kill_engine "$dp" "$tmp/stub-deaf"; settle "$dp"
expect "a TERM-proof engine is killed after the 5 s grace" 0 "$(alive $dp)"
kill -9 "$dp" 2>/dev/null; wait "$dp" 2>/dev/null   # a mutant that cannot kill it must not leave it to hang the run

# the tick runs the watch between guard_single and ensure_mlx
tcc_spawn stub-hang -1; p=$INKLING_PID
guard_single() { CALLS="$CALLS|guard"; }; ensure_mlx() { CALLS="$CALLS|ensure"; }
rm -f "$INKLING_OFF_FILE"; CALLS=""; inkling_tick; settle "$p"
expect "inkling_tick: guard, then the watch kills the hung engine, then ensure_mlx" "0|guard|ensure" "$(alive $p)$CALLS"
tcc_cleanup

# a pid recycled after the watch's identity check (it ran lsof for up to 15 s) is not signalled: kill_engine reads the identity again.
# `ps` is stubbed to answer truthfully once (the watch's own read) and then to show a stranger.
tcc_spawn stub-hang -1; p=$INKLING_PID
rm -f "$tmp/psn"; ps() { echo x >> "$tmp/psn"; if [ "$(wc -l < "$tmp/psn")" -ge 2 ]; then echo "/usr/sbin/cfprefsd --agent"; else command ps "$@"; fi; }
inkling_tcc_watch; rc=$?
unset -f ps
expect "pid recycled between the check and the kill: the stranger is not signalled" 1 "$(alive $p)"
has "and that is logged, not reported as a TCC kill" "pid $p is no longer $XB (recycled during the check) — not signalled" "$LOGF"
expect "no ALERT, no notification, no block recorded, watch disarmed and pid cleared" "0||0|0" "$(grep -c ALERT "$LOGF")|$NOTES$INKLING_TCC_EXE|$INKLING_FIRST_OPEN_BY|$INKLING_PID"
tcc_cleanup
# an engine that crashes on its own during the watch's lsof window is not a TCC block: no alert, no block, no notification
tcc_spawn stub-hang -1; p=$INKLING_PID
saved_has=$(declare -f inkling_has_gguf_open)
inkling_has_gguf_open() { kill "$p" 2>/dev/null; settle "$p"; return 1; }   # the engine dies while lsof runs, and lsof saw no GGUF
inkling_tcc_watch
eval "$saved_has"
expect "an engine that exited during the check: no ALERT, no notification, no block, watch disarmed, pid cleared" "0||0|0|0" "$(grep -c ALERT "$LOGF")|$NOTES$INKLING_TCC_EXE|$INKLING_TCC_T|$INKLING_FIRST_OPEN_BY|$INKLING_PID"
has "and its exit is logged" "pid $p ($XB) exited on its own during the first-open check" "$LOGF"
hasnt "and not reported as killed" "Killed that pid" "$LOGF"
inkling_kill_engine "$p" "$XB"; expect "inkling_kill_engine on a pid that is already gone returns 2" 2 $?
tcc_cleanup
# the same between the TERM and the KILL escalation: a TERM-proof process whose identity then changes is TERMed, never KILLed
"$tmp/stub-deaf" & dp=$!; sleep 0.5
rm -f "$tmp/psn"; ps() { echo x >> "$tmp/psn"; if [ "$(wc -l < "$tmp/psn")" -ge 2 ]; then echo "/usr/sbin/cfprefsd --agent"; else command ps "$@"; fi; }
inkling_kill_engine "$dp" "$tmp/stub-deaf"; rc=$?
unset -f ps
expect "identity lost before the KILL escalation: not KILLed, returns 1" "1/1" "$(alive $dp)/$rc"
kill -9 "$dp" 2>/dev/null; wait "$dp" 2>/dev/null
"$tmp/stub-deaf" & dp=$!; sleep 0.5
inkling_kill_engine "$dp" "/not/this/binary"; rc=$?
expect "a pid that was never this engine is not signalled at all" "1/1" "$(alive $dp)/$rc"
kill -9 "$dp" 2>/dev/null; wait "$dp" 2>/dev/null

# touch then rm inkling-mac.off lifts a TCC block (the "retry now" gesture, once Full Disk Access is granted)
INKLING_EXE_REAL="$RT/phlegethon-$BINSHA12/phlegethon"
reset; INKLING_OFF_SEEN=0; INKLING_TCC_EXE="$INKLING_EXE_REAL"; INKLING_TCC_T=$SECONDS; rm -f "$INKLING_OFF_FILE"; LISTENER=""
inkling_tick
expect "a tick with no off-file ever seen keeps the block" "$INKLING_EXE_REAL" "$INKLING_TCC_EXE"
touch "$INKLING_OFF_FILE"; inkling_tick
expect "the off-file present keeps the block (the slot is held down)" "$INKLING_EXE_REAL" "$INKLING_TCC_EXE"
start_inkling
expect "and a path still blocked is not spawned" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
rm -f "$INKLING_OFF_FILE"; rlog; inkling_tick
expect "the off-file removed: the block is cleared" "|0" "$INKLING_TCC_EXE|$INKLING_TCC_T"
has "and the lifting is logged with the path" "inkling-mac: $INKLING_OFF_FILE removed — the TCC block on $INKLING_EXE_REAL is lifted" "$LOGF"
INKLING_NEXT_START=0; start_inkling; wait "$INKLING_PID" 2>/dev/null
expect "the same path is spawned again at once" 1 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
rlog; inkling_tick
expect "a later tick does not log the lifting again" 0 "$(grep -c 'is lifted' "$LOGF")"
reset; INKLING_TCC_EXE="$INKLING_EXE_REAL"; INKLING_TCC_T=$SECONDS; INKLING_OFF_SEEN=0
inkling_tick; inkling_tick
expect "without an off-file the block is never cleared by ticks alone" "$INKLING_EXE_REAL" "$INKLING_TCC_EXE"
INKLING_TCC_EXE=""; INKLING_TCC_T=0

# start_inkling: the arming, and the backoff of a blocked path
reset
start_inkling; wait "$INKLING_PID" 2>/dev/null
expect "a spawn arms the first-open deadline (now + INKLING_FIRST_OPEN_S)" 1 "$([ "$INKLING_FIRST_OPEN_BY" -ge $(( $(date +%s) + 85 )) ] && [ "$INKLING_FIRST_OPEN_BY" -le $(( $(date +%s) + 91 )) ] && echo 1 || echo 0)"
expect "a spawn records the binary it ran" "$RT/phlegethon-$BINSHA12/phlegethon" "$INKLING_SPAWN_EXE"
reset; INKLING_FIRST_OPEN_S=0; start_inkling; wait "$INKLING_PID" 2>/dev/null
expect "INKLING_FIRST_OPEN_S=0 disables the check (not armed)" 0 "$INKLING_FIRST_OPEN_BY"
reset; INKLING_FIRST_OPEN_S=abc; start_inkling; wait "$INKLING_PID" 2>/dev/null
expect "a non-number falls back to 90 s" "90/1" "$INKLING_FIRST_OPEN_S/$([ "$INKLING_FIRST_OPEN_BY" -gt 0 ] && echo 1 || echo 0)"
INKLING_FIRST_OPEN_S=90

INKLING_EXE_REAL="$RT/phlegethon-$BINSHA12/phlegethon"
reset; INKLING_TCC_EXE="$INKLING_EXE_REAL"; INKLING_TCC_T=$SECONDS
start_inkling; start_inkling; start_inkling
expect "a path killed as TCC-blocked is not respawned (no tight loop)" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
has "the refusal says to grant Full Disk Access to that binary" "grant Full Disk Access to that binary" "$LOGF"
has "the refusal names the path" "REFUSING to launch inkling-mac — $INKLING_EXE_REAL was killed for not opening the GGUF" "$LOGF"
expect "the refusal is logged once per streak" 1 "$(grep -c REFUSING "$LOGF")"
expect "nothing was reaped or spawned while backed off" "" "$REAPS"
INKLING_NEXT_START=0; INKLING_TCC_EXE="/Users/x/.qwen-coprocessor-stack/runtimes/phlegethon-aaaaaaaaaaaa/phlegethon"
start_inkling; wait "$INKLING_PID" 2>/dev/null
expect "a new binary path is spawned at once" 1 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
reset; INKLING_TCC_EXE="$INKLING_EXE_REAL"; INKLING_TCC_T=$((SECONDS - 3601))
start_inkling; wait "$INKLING_PID" 2>/dev/null
expect "the same path is tried again after an hour" 1 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"
reset; INKLING_TCC_EXE="$INKLING_EXE_REAL"; INKLING_TCC_T=$((SECONDS - 3599))
start_inkling; wait 2>/dev/null
expect "and not a minute earlier" 0 "$([ -f "$STUB_OUT" ] && echo 1 || echo 0)"

# the real notify_sam: fixed text, once an hour per kind, muted by QWEN_KEEPALIVE_NOTIFY=0, osascript failures swallowed
mkdir -p "$tmp/fakebin"; printf '#!/bin/sh\necho "$*" >> "$OSA_OUT"\n' > "$tmp/fakebin/osascript"; chmod +x "$tmp/fakebin/osascript"
export OSA_OUT="$tmp/osa-out"; rm -f "$OSA_OUT"
sed -n '/^notify_sam(){$/,/^}$/p' "$ka" > "$tmp/notify.sh"
( PATH="$tmp/fakebin:$PATH"; . "$tmp/notify.sh"; SECONDS=100; notify_sam inkling_tcc "grant FDA"; notify_sam inkling_tcc "grant FDA"; SECONDS=4000; notify_sam inkling_tcc "grant FDA"; wait )
expect "notify_sam: one notification inside the hour, another after it" 2 "$(grep -c 'qwen keepalive' "$OSA_OUT" 2>/dev/null || echo 0)"
rm -f "$OSA_OUT"
( PATH="$tmp/fakebin:$PATH"; QWEN_KEEPALIVE_NOTIFY=0; . "$tmp/notify.sh"; notify_sam inkling_tcc "grant FDA"; wait )
expect "QWEN_KEEPALIVE_NOTIFY=0 mutes it" 0 "$([ -f "$OSA_OUT" ] && echo 1 || echo 0)"
unset -f lsof; guard_single() { :; }; ensure_mlx() { :; }
INKLING_ENABLED=0

# --- logs stay on internal storage (launchd opens them before exec; TCC blocks external volumes) -----------------------
has "the server log goes under \$LOGDIR" '>> "$LOGDIR/inkling-mac.log" 2>&1' "$ka"
has "LOGDIR is under \$HOME" 'LOGDIR="$HOME/.qwen-coprocessor-stack/logs"' "$ka"
expect "no inkling log path names a volume" 0 "$(grep -i 'inkling' "$ka" | grep -c '/Volumes/[A-Za-z]*/[^ ]*\.log')"

# --- slots that were there before are untouched --------------------------------------------------------------------------
expect "coder_prov_ok is still defined once" 1 "$(grep -c '^coder_prov_ok(){$' "$ka")"
expect "coder-mac still reaps by CODER_PAT in the loop" 1 "$(grep -c 'reap_pat "\$CODER_PAT" coder-mac; CODER_PID=0' "$ka")"

# --- the plist examples never point at the SD card (bead zteb) ------------------------------------------------------------
# /Volumes/Transcend Hell silently corrupts sustained writes (CLAUDE.md). The keepalive runs from the WD_BLACK NVMe and
# logs to internal storage: launchd opens the log paths itself before exec, so a path on an external volume fails the job.
plists=$(ls "$here"/../*.plist.example 2>/dev/null)
expect "the plist examples are found (non-vacuity: both)" 2 "$(printf '%s\n' "$plists" | grep -c plist.example)"
expect "no plist example mentions /Volumes/Transcend Hell" 0 "$(printf '%s\n' "$plists" | while read -r f; do grep -l 'Transcend' "$f"; done | wc -l | tr -d ' ')"
expect "the mac plist runs the script from the SanHell checkout" 1 "$(grep -c '<string>/Volumes/SanHell/git/qwen-coprocessor-stack/scripts/ops/keepalive-mac.sh</string>' "$here/../com.qwen.mac-keepalive.plist.example")"
expect "the box plist runs the script from the SanHell checkout" 1 "$(grep -c '/Volumes/SanHell/git/qwen-coprocessor-stack/scripts/ops/keepalive-coprocessor.sh' "$here/../com.qwen.coprocessor-keepalive.plist.example")"
expect "no plist example logs to an external volume" 0 "$(printf '%s\n' "$plists" | while read -r f; do grep -A1 -E 'StandardOutPath|StandardErrorPath' "$f" | grep -c '/Volumes/'; done | paste -sd+ - | bc)"

finished=1
[ "$fails" -eq 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
