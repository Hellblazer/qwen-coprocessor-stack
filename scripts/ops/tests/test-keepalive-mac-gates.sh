#!/bin/bash
# Offline test for the RDR-016 launch gates of vision-mac, embed-local and rerank-local in keepalive-mac.sh
# (bead tz3z): each slot refuses with a REFUSING line when its file is not in the manifest or the size differs,
# passes when it matches, logs the QWEN_PROVENANCE_ENFORCE=0 bypass, and never reaches the spawn on a refusal.
# Functions are extracted from the script and run with stubs; the keepalive itself is never run. The gate calls
# the real provenance.py against a temp manifest built here (the real vision entry; small synthetic embed and
# rerank entries), over sparse stand-in files at the manifested sizes. The last block checks the real
# models/MANIFEST.json holds the default ids the script gates against.
# Usage: bash scripts/ops/tests/test-keepalive-mac-gates.sh   (~5 s). KEEPALIVE_MAC=<file> points it at a mutated
# copy of the script. test-keepalive-mac-inkling.sh runs this file, so CI covers it. Exits non-zero if any case fails.
set -u
here=$(cd "$(dirname "$0")" && pwd)
ka="${KEEPALIVE_MAC:-$here/../keepalive-mac.sh}"
REPO_ROOT=$(cd "$here/../../.." && pwd)
tmp=$(mktemp -d)
finished=0
trap 'rc=$?; rm -rf "$tmp"; if [ "$finished" != 1 ]; then [ "$rc" -ne 0 ] || rc=1; echo "FAIL: the test ended before its last line (status $rc)"; fi; exit $rc' EXIT
fails=0
expect() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: want [$2] got [$3]"; fails=$((fails+1)); fi; }
has()    { if grep -qF -- "$2" "$3" 2>/dev/null; then echo "ok   $1"; else echo "FAIL $1: [$2] not in $3"; fails=$((fails+1)); fi; }
hasnt()  { if grep -qF -- "$2" "$3" 2>/dev/null; then echo "FAIL $1: [$2] found in $3"; fails=$((fails+1)); else echo "ok   $1"; fi; }

# --- extract -------------------------------------------------------------------------------------
: > "$tmp/fns.sh"
for f in py_bounded inkling_py_timeout inkling_prov_timeout prov_check_file snapshot_prov_ok gguf_path \
         vision_prov_ok embed_prov_ok rerank_prov_ok launch_gate; do
  sed -n "/^$f(){\$/,/^}\$/p" "$ka" >> "$tmp/fns.sh"
  grep -q "^$f(){\$" "$tmp/fns.sh" || { echo "FAIL: $f not found in $ka"; exit 1; }
done
for f in start_vision ensure_http; do
  sed -n "/^$f() {\$/,/^}\$/p" "$ka" >> "$tmp/fns.sh"
  grep -q "^$f() {\$" "$tmp/fns.sh" || { echo "FAIL: $f not found in $ka"; exit 1; }
done
grep '^log()' "$ka" >> "$tmp/fns.sh"
grep -E '^(VISION_[A-Z_]+|EMBED_MANIFEST_ID|RERANK_MANIFEST_ID|PROV_PY_TIMEOUT|PROV_PY_TIMEOUT_DEFAULT|PROVENANCE_ENFORCE|LOAD_BUDGET)=' "$ka" \
  | sed 's/[[:space:]]*#.*$//' > "$tmp/cfg.sh"
for v in VISION_MANIFEST_ID VISION_SNAPSHOT VISION_FILE_COUNT EMBED_MANIFEST_ID RERANK_MANIFEST_ID; do
  grep -q "^$v=" "$tmp/cfg.sh" || { echo "FAIL: $v not found in $ka"; exit 1; }
done

# --- defaults, in a clean environment -------------------------------------------------------------
export HOME="$tmp/home"; mkdir -p "$HOME"
HF_HOME="$tmp/hf"; LOGDIR="$tmp/logs"; mkdir -p "$LOGDIR"
cfg() { ( unset VISION_MANIFEST_ID EMBED_MANIFEST_ID RERANK_MANIFEST_ID QWEN_PROVENANCE_ENFORCE QWEN_PROV_PY_TIMEOUT
          . "$tmp/cfg.sh"; eval "echo \"\$$1\"" ); }
expect "VISION_MANIFEST_ID default"  "qwen2.5-vl-7b-instruct-mlx-4bit@fdcc572e" "$(cfg VISION_MANIFEST_ID)"
expect "EMBED_MANIFEST_ID default"   "bge-m3-gguf-q8_0@2d48f173"                 "$(cfg EMBED_MANIFEST_ID)"
expect "RERANK_MANIFEST_ID default"  "bge-reranker-v2-m3-gguf-q8_0@3093af03"     "$(cfg RERANK_MANIFEST_ID)"
expect "VISION_MANIFEST_ID is overridable"  "x@1" "$( VISION_MANIFEST_ID=x@1; . "$tmp/cfg.sh"; echo "$VISION_MANIFEST_ID" )"
expect "EMBED_MANIFEST_ID is overridable"   "x@2" "$( EMBED_MANIFEST_ID=x@2; . "$tmp/cfg.sh"; echo "$EMBED_MANIFEST_ID" )"
expect "RERANK_MANIFEST_ID is overridable"  "x@3" "$( RERANK_MANIFEST_ID=x@3; . "$tmp/cfg.sh"; echo "$RERANK_MANIFEST_ID" )"
expect "the vision snapshot is the pinned revision, not a repo id" \
  "$HF_HOME/hub/models--mlx-community--Qwen2.5-VL-7B-Instruct-4bit/snapshots/fdcc572e8b05ba9daeaf71be8c9e4267c826ff9b" "$(cfg VISION_SNAPSHOT)"
expect "VISION_FILE_COUNT is 3 (two shards and the tokenizer)" 3 "$(cfg VISION_FILE_COUNT)"
. "$tmp/cfg.sh"
. "$tmp/fns.sh"

# --- fixtures -------------------------------------------------------------------------------------
PYTHON=$(command -v python3)
PROV="$REPO_ROOT/scripts/ops/provenance/provenance.py"
PROV_MANIFEST="$tmp/MANIFEST.json"
EMBED_SIZE=4096; RERANK_SIZE=8192
cat > "$tmp/mkfix.py" <<'EOF'
import copy, json, sys
real, out, embed_id, rerank_id, embed_size, rerank_size = sys.argv[1:]
arts = json.load(open(real))["artifacts"]
vision = next(a for a in arts if a["id"] == "qwen2.5-vl-7b-instruct-mlx-4bit@fdcc572e")
def gguf(id_, name, size):
    return {"id": id_, "kind": "model", "status": "verified", "trust_tier": "packager", "format": "gguf",
            "verified_on": ["mac"], "verified_at": "2026-12-01T00:00:00Z",
            "source": {"host": "huggingface", "repo": "gpustack/x-GGUF", "revision": "0" * 40},
            "files": [{"path": name, "sha256": "a" * 64, "size": int(size), "local_path": name.lower()}]}
json.dump({"schema_version": 1, "artifacts": [copy.deepcopy(vision),
          gguf(embed_id, "bge-m3-Q8_0.gguf", embed_size), gguf(rerank_id, "bge-reranker-v2-m3-Q8_0.gguf", rerank_size)]},
          open(out, "w"))
print(len(vision["files"]))
EOF
n=$("$PYTHON" "$tmp/mkfix.py" "$REPO_ROOT/models/MANIFEST.json" "$PROV_MANIFEST" "$EMBED_MANIFEST_ID" "$RERANK_MANIFEST_ID" "$EMBED_SIZE" "$RERANK_SIZE")
[ "${n:-0}" -gt 0 ] || { echo "FAIL: the real vision entry has no files (vacuous run)"; exit 1; }
expect "VISION_FILE_COUNT matches the manifest entry" "$n" "$VISION_FILE_COUNT"

mksnap() {   # sparse stand-ins at the manifested sizes
  rm -rf "$1"; mkdir -p "$1"
  "$PYTHON" - "$PROV_MANIFEST" "$VISION_MANIFEST_ID" "$1" <<'EOF'
import json, os, sys
manifest, wanted, dest = sys.argv[1:]
entry = next(a for a in json.load(open(manifest))["artifacts"] if a["id"] == wanted)
for f in entry["files"]:
    with open(os.path.join(dest, f.get("local_path") or f["path"]), "wb") as fh:
        fh.truncate(f["size"])
EOF
}
MODELS_DIR="$tmp/models"; mkdir -p "$MODELS_DIR"
mkggufs() {
  rm -f "$MODELS_DIR"/*.gguf
  truncate -s "$EMBED_SIZE" "$MODELS_DIR/bge-m3-Q8_0.gguf"
  truncate -s "$RERANK_SIZE" "$MODELS_DIR/bge-reranker-v2-m3-Q8_0.gguf"
}
VISION_SNAPSHOT="$tmp/snap"; mksnap "$VISION_SNAPSHOT"; mkggufs
export REPO_ROOT PROV PROV_MANIFEST
reason() { printf '%s' "$PROV_REASON"; }

# --- vision-mac gate ------------------------------------------------------------------------------
vision_prov_ok; expect "vision: intact snapshot passes" 0 $?
rm "$VISION_SNAPSHOT/model-00002-of-00002.safetensors"
vision_prov_ok; expect "vision: a deleted shard refuses" 1 $?
mksnap "$VISION_SNAPSHOT"; printf x >> "$VISION_SNAPSHOT/model-00001-of-00002.safetensors"
vision_prov_ok; expect "vision: a shard of the wrong size refuses" 1 $?
case "$(reason)" in *size*|*Size*) echo "ok   vision: the reason names the size"; ;; *) echo "FAIL vision: reason [$(reason)] does not name the size"; fails=$((fails+1));; esac
mksnap "$VISION_SNAPSHOT"; : > "$VISION_SNAPSHOT/model-00003-of-00002.safetensors"
vision_prov_ok; expect "vision: an unmanifested shard refuses" 1 $?
mksnap "$VISION_SNAPSHOT"; rm "$VISION_SNAPSHOT/tokenizer.json"
vision_prov_ok; expect "vision: a missing tokenizer refuses" 1 $?
VISION_SNAPSHOT="$tmp/absent"
vision_prov_ok; expect "vision: an absent snapshot refuses" 1 $?
VISION_SNAPSHOT="$tmp/snap"; mksnap "$VISION_SNAPSHOT"
keep=$VISION_MANIFEST_ID; VISION_MANIFEST_ID="no-such-entry@00000000"
vision_prov_ok; expect "vision: an id that is not in the manifest refuses" 1 $?
VISION_MANIFEST_ID=$keep
vision_prov_ok; expect "vision: passes again with the right id" 0 $?

# --- embed-local and rerank-local gates ---------------------------------------------------------------
embed_prov_ok;  expect "embed: matching file passes" 0 $?
rerank_prov_ok; expect "rerank: matching file passes" 0 $?
printf x >> "$MODELS_DIR/bge-m3-Q8_0.gguf"
embed_prov_ok;  expect "embed: a file of the wrong size refuses" 1 $?
rerank_prov_ok; expect "rerank: is unaffected by the embed file" 0 $?
mkggufs; printf x >> "$MODELS_DIR/bge-reranker-v2-m3-Q8_0.gguf"
rerank_prov_ok; expect "rerank: a file of the wrong size refuses" 1 $?
embed_prov_ok;  expect "embed: is unaffected by the rerank file" 0 $?
mkggufs; rm "$MODELS_DIR/bge-m3-Q8_0.gguf"
embed_prov_ok;  expect "embed: a missing file refuses" 1 $?
mkggufs; rm "$MODELS_DIR/bge-reranker-v2-m3-Q8_0.gguf"
rerank_prov_ok; expect "rerank: a missing file refuses" 1 $?
mkggufs
keep=$EMBED_MANIFEST_ID; EMBED_MANIFEST_ID="no-such-entry@00000000"
embed_prov_ok;  expect "embed: an id that is not in the manifest refuses" 1 $?
EMBED_MANIFEST_ID=$keep
keep=$RERANK_MANIFEST_ID; RERANK_MANIFEST_ID="bge-m3-gguf-q8_0@2d48f173"   # a real id, but not this file's entry
rerank_prov_ok; expect "rerank: the embed entry does not vouch for the rerank file" 1 $?
RERANK_MANIFEST_ID=$keep
# a GGUF whose name is not in the entry at all
mkggufs; mv "$MODELS_DIR/bge-m3-Q8_0.gguf" "$MODELS_DIR/other.gguf"
EMBED_FILE=other.gguf; embed_prov_ok; expect "embed: an unmanifested file name refuses" 1 $?
unset EMBED_FILE; mkggufs
# the start script falls back to the repo's models/ when the file is not in MODELS_DIR; the gate must look where it will
expect "gguf_path: MODELS_DIR first" "$MODELS_DIR/bge-m3-Q8_0.gguf" "$(gguf_path bge-m3-Q8_0.gguf)"
expect "gguf_path: a name that is nowhere resolves to MODELS_DIR (the refusal names it)" "$MODELS_DIR/nope.gguf" "$(gguf_path nope.gguf)"
unset MODELS_DIR
expect "gguf_path: MODELS_DIR defaults as the start scripts do" "$HOME/.qwen-coprocessor-stack/models/nope.gguf" "$(gguf_path nope.gguf)"
MODELS_DIR="$tmp/models"
has "the embed gate resolves EMBED_FILE as start-embed-server.sh does" 'EMBED_FILE:-bge-m3-Q8_0.gguf' "$ka"
has "the rerank gate resolves RERANK_FILE as start-rerank-server.sh does" 'RERANK_FILE:-bge-reranker-v2-m3-Q8_0.gguf' "$ka"
has "start-embed-server.sh defaults to the same file"   'EMBED_FILE="${EMBED_FILE:-bge-m3-Q8_0.gguf}"' "$REPO_ROOT/scripts/start-embed-server.sh"
has "start-rerank-server.sh defaults to the same file"  'RERANK_FILE="${RERANK_FILE:-bge-reranker-v2-m3-Q8_0.gguf}"' "$REPO_ROOT/scripts/start-rerank-server.sh"

# --- timeout bound: a hung interpreter refuses, it does not hang the loop -----------------------------------------
printf '#!/bin/sh\nsleep 30\n' > "$tmp/sleepy"; chmod +x "$tmp/sleepy"
( PYTHON="$tmp/sleepy"; PROV_PY_TIMEOUT=1; t0=$SECONDS; embed_prov_ok; rc=$?
  echo "$rc $((SECONDS - t0)) $PROV_REASON" > "$tmp/timeout.out" )
read -r trc tsecs _ < "$tmp/timeout.out"
expect "a hung interpreter refuses" 1 "$trc"
[ "$tsecs" -le 5 ] && echo "ok   and within the bound (${tsecs}s)" || { echo "FAIL the gate took ${tsecs}s with a 1 s bound"; fails=$((fails+1)); }
has "the timeout reason names TCC" "TCC" "$tmp/timeout.out"

# --- launch_gate: refuse / pass / bypass --------------------------------------------------------------------------------
LG="$tmp/lg.log"
mkggufs; printf x >> "$MODELS_DIR/bge-m3-Q8_0.gguf"
PROVENANCE_ENFORCE=1; R=0
launch_gate embed-local embed_prov_ok R >"$LG" 2>&1; rc=$?
expect "launch_gate: a failing gate returns 1 under enforcement" 1 $rc
has "launch_gate: a REFUSING line names the slot" "REFUSING to launch embed-local — " "$LG"
has "launch_gate: it names the fix and the bypass" "QWEN_PROVENANCE_ENFORCE=0 to bypass, logged" "$LG"
expect "launch_gate: the refusal is remembered" 1 "$R"
launch_gate embed-local embed_prov_ok R >"$LG" 2>&1; rc=$?
expect "launch_gate: a second refusal still returns 1" 1 $rc
expect "launch_gate: and logs nothing (once per streak)" 0 "$(wc -c < "$LG" | tr -d ' ')"
PROVENANCE_ENFORCE=0
launch_gate embed-local embed_prov_ok R >"$LG" 2>&1; rc=$?
expect "launch_gate: the bypass proceeds" 0 $rc
has "launch_gate: the bypass is logged" "PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): " "$LG"
has "launch_gate: the bypass names the slot" "— launching embed-local anyway" "$LG"
expect "launch_gate: the bypass clears the refusal" 0 "$R"
PROVENANCE_ENFORCE=1; mkggufs
launch_gate embed-local embed_prov_ok R >"$LG" 2>&1; rc=$?
expect "launch_gate: a passing gate proceeds" 0 $rc
expect "launch_gate: and logs nothing" 0 "$(wc -c < "$LG" | tr -d ' ')"

# --- ensure_http: the start script is not reached on a refusal --------------------------------------------------------------
printf '#!/bin/bash\necho ran >> "$MARK"\n' > "$tmp/fake-start.sh"; export MARK="$tmp/mark"
uph() { [ -f "$tmp/serving" ]; }; sleep() { :; }
run_http() {   # run_http <gatefn> -> log in $LG, marker in $MARK
  rm -f "$MARK" "$tmp/serving"; HF=0; HD=0
  ensure_http 8081 embed-local "$tmp/fake-start.sh" embed-mac.log HF HD "$1" > "$LG" 2>&1
}
printf x >> "$MODELS_DIR/bge-m3-Q8_0.gguf"; PROVENANCE_ENFORCE=1
run_http embed_prov_ok
expect "ensure_http: a refusal does not run the start script" 0 "$([ -f "$MARK" ] && echo 1 || echo 0)"
has "ensure_http: and logs REFUSING" "REFUSING to launch embed-local — " "$LG"
hasnt "ensure_http: and does not log a start" "starting embed-local" "$LG"
expect "ensure_http: and records no backoff" 0 "$HD"
PROVENANCE_ENFORCE=0
run_http embed_prov_ok
expect "ensure_http: the bypass runs the start script" 1 "$([ -f "$MARK" ] && echo 1 || echo 0)"
has "ensure_http: and logs the bypass" "PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): " "$LG"
PROVENANCE_ENFORCE=1; mkggufs
run_http embed_prov_ok
expect "ensure_http: a matching file runs the start script" 1 "$([ -f "$MARK" ] && echo 1 || echo 0)"
hasnt "ensure_http: and logs no refusal" "REFUSING" "$LG"
run_http ""
expect "ensure_http: with no gate argument it still starts (back-compat)" 1 "$([ -f "$MARK" ] && echo 1 || echo 0)"
# the rerank slot
printf x >> "$MODELS_DIR/bge-reranker-v2-m3-Q8_0.gguf"
rm -f "$MARK"; HF=0; HD=0; ensure_http 8082 rerank-local "$tmp/fake-start.sh" rerank-mac.log HF HD rerank_prov_ok > "$LG" 2>&1
expect "ensure_http: rerank refuses a wrong-size file" 0 "$([ -f "$MARK" ] && echo 1 || echo 0)"
has "ensure_http: and logs REFUSING for rerank-local" "REFUSING to launch rerank-local — " "$LG"
mkggufs
# the script wires both slots to their gates
has "the loop gates embed-local"  'embed-mac.log  EMBED_FAILS  EMBED_DUE embed_prov_ok'  "$ka"
has "the loop gates rerank-local" 'rerank-mac.log RERANK_FAILS RERANK_DUE rerank_prov_ok' "$ka"

# --- start_vision: gated, serves the pinned snapshot offline -----------------------------------------------------------------
mkdir -p "$tmp/venv/bin"
cat > "$tmp/venv/bin/mlx_vlm.server" <<'EOF'
#!/bin/sh
printf '%s\n' "HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-unset}" "$@" > "$VOUT"
EOF
chmod +x "$tmp/venv/bin/mlx_vlm.server"
VENV="$tmp/venv"; export VOUT="$tmp/vision-argv"; VISION_PAT='mlx_vlm\.server.*--port 8083( |$)'
reap_pat() { :; }; VISION_REFUSED=0; VISION_PID=0; VISION_DEADLINE=0
VISION_SNAPSHOT="$tmp/snap"; mksnap "$VISION_SNAPSHOT"
rm -f "$VOUT"; PROVENANCE_ENFORCE=1; start_vision > "$LG" 2>&1; wait
has "start_vision: serves the snapshot path" "$VISION_SNAPSHOT" "$VOUT"
has "start_vision: with HF_HUB_OFFLINE=1" "HF_HUB_OFFLINE=1" "$VOUT"
hasnt "start_vision: never the repo id" "mlx-community/Qwen2.5" "$VOUT"
has "start_vision: logs the start" "starting vision-mac" "$LG"
printf x >> "$VISION_SNAPSHOT/model-00001-of-00002.safetensors"; VISION_PID=0; VISION_DEADLINE=0
rm -f "$VOUT"; start_vision > "$LG" 2>&1; wait
expect "start_vision: a refusal spawns nothing" 0 "$([ -f "$VOUT" ] && echo 1 || echo 0)"
has "start_vision: and logs REFUSING" "REFUSING to launch vision-mac — " "$LG"
expect "start_vision: and arms no load deadline" 0 "$VISION_DEADLINE"
expect "start_vision: and leaves no pid" 0 "$VISION_PID"
PROVENANCE_ENFORCE=0; rm -f "$VOUT"; start_vision > "$LG" 2>&1; wait
has "start_vision: the bypass is logged" "PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): " "$LG"
has "start_vision: and the server starts" "$VISION_SNAPSHOT" "$VOUT"
PROVENANCE_ENFORCE=1
# a refusal must not reap a server: the reap comes after the gate
reaped=0; reap_pat() { reaped=1; }; VISION_REFUSED=0
start_vision > "$LG" 2>&1; wait
expect "start_vision: a refusal reaps nothing" 0 "$reaped"
unset -f sleep

# --- the real manifest holds what the script gates against -----------------------------------------------------------------------
# The gates refuse a slot whose id is not a verified mac entry: merging them before the manifest has the entries would take
# the slot down at the next keepalive restart.
cat > "$tmp/ids.py" <<'EOF'
import json, sys
manifest, *ids = sys.argv[1:]
arts = {a["id"]: a for a in json.load(open(manifest))["artifacts"]}
bad = [i for i in ids if i not in arts or arts[i].get("status") != "verified" or "mac" not in arts[i].get("verified_on", [])]
print(" ".join(bad))
EOF
bad=$("$PYTHON" "$tmp/ids.py" "$REPO_ROOT/models/MANIFEST.json" "$(cfg VISION_MANIFEST_ID)" "$(cfg EMBED_MANIFEST_ID)" "$(cfg RERANK_MANIFEST_ID)")
expect "models/MANIFEST.json holds every default id as verified on mac" "" "$bad"

finished=1
[ "$fails" -eq 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
