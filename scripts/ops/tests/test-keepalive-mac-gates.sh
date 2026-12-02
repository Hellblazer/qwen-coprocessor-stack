#!/bin/bash
# Offline test for the RDR-016 launch gates of vision-mac, reason-mac, embed-local and rerank-local in keepalive-mac.sh
# (bead tz3z): each slot refuses with a REFUSING line when its file is not in the manifest or the size differs (a GGUF
# also when its bytes differ), passes when it matches, logs the QWEN_PROVENANCE_ENFORCE=0 bypass, and never reaches the
# spawn on a refusal. Also: the refs/main check, the .env-aware GGUF path, the refusal cache, the adopt-time gate, the vision
# model watch, and (bead 7mks) the llama-server runtime embed-local and rerank-local run: its binary and dylibs are hashed, a
# binary at another path is refused, and an adopted server running another binary is alerted about and never stopped.
# Functions are extracted from the script and run with stubs; the keepalive itself is never run. The gate calls
# the real provenance.py against a temp manifest built here (the real vision entry; small synthetic embed, rerank
# and llama.cpp runtime entries), over stand-in files at the manifested sizes. The last block checks the real
# models/MANIFEST.json holds the default ids the script gates against.
# Usage: bash scripts/ops/tests/test-keepalive-mac-gates.sh   (~40 s). KEEPALIVE_MAC=<file> points it at a mutated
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
for f in py_bounded inkling_py_timeout inkling_prov_timeout prov_check_file snapshot_prov_ok snapshot_refs_ok gguf_path \
         gguf_prov_ok vision_prov_ok reason_prov_ok embed_prov_ok rerank_prov_ok launch_gate adopt_gate vision_model_watch \
         coder_prov_ok llama_resolve_exe llama_runtime_check llama_prov_ok llama_exe_adopt_ok \
         embed_adopt_ok rerank_adopt_ok inkling_stale_ok inkling_realpath; do
  sed -n "/^$f(){\$/,/^}\$/p" "$ka" >> "$tmp/fns.sh"
  grep -q "^$f(){\$" "$tmp/fns.sh" || { echo "FAIL: $f not found in $ka"; exit 1; }
done
for f in start_vision start_reason ensure_http; do
  sed -n "/^$f() {\$/,/^}\$/p" "$ka" >> "$tmp/fns.sh"
  grep -q "^$f() {\$" "$tmp/fns.sh" || { echo "FAIL: $f not found in $ka"; exit 1; }
done
grep '^log()' "$ka" >> "$tmp/fns.sh"
grep -E '^(CODER_(MANIFEST_ID|FILE_COUNT)|VISION_[A-Z_]+|REASON_(MANIFEST_ID|SNAPSHOT|FILE_COUNT|MAX_TOKENS)|EMBED_MANIFEST_ID|RERANK_MANIFEST_ID|LLAMA_[A-Z_]+|PROV_PY_TIMEOUT|PROV_PY_TIMEOUT_DEFAULT|MAC_BIND_HOST|PROVENANCE_ENFORCE|LOAD_BUDGET|GATE_REFUSAL_CACHE_S|ADOPT_[A-Z_]+)=' "$ka" \
  | sed 's/[[:space:]]*#.*$//' > "$tmp/cfg.sh"
for v in VISION_MANIFEST_ID VISION_SNAPSHOT VISION_FILE_COUNT REASON_MANIFEST_ID REASON_SNAPSHOT REASON_FILE_COUNT EMBED_MANIFEST_ID RERANK_MANIFEST_ID LLAMA_RUNTIME_ID LLAMA_RT_DYLIB_COUNT; do
  grep -q "^$v=" "$tmp/cfg.sh" || { echo "FAIL: $v not found in $ka"; exit 1; }
done

# --- defaults, in a clean environment -------------------------------------------------------------
export HOME="$tmp/home"; mkdir -p "$HOME"
HF_HOME="$tmp/hf"; LOGDIR="$tmp/logs"; mkdir -p "$LOGDIR"
cfg() { ( unset VISION_MANIFEST_ID REASON_MANIFEST_ID EMBED_MANIFEST_ID RERANK_MANIFEST_ID LLAMA_RUNTIME_ID QWEN_PROVENANCE_ENFORCE QWEN_PROV_PY_TIMEOUT QWEN_GATE_REFUSAL_CACHE_S
          . "$tmp/cfg.sh"; eval "echo \"\$$1\"" ); }
expect "VISION_MANIFEST_ID default"  "qwen2.5-vl-7b-instruct-mlx-4bit@fdcc572e" "$(cfg VISION_MANIFEST_ID)"
expect "EMBED_MANIFEST_ID default"   "bge-m3-gguf-q8_0@2d48f173"                 "$(cfg EMBED_MANIFEST_ID)"
expect "RERANK_MANIFEST_ID default"  "bge-reranker-v2-m3-gguf-q8_0@3093af03"     "$(cfg RERANK_MANIFEST_ID)"
expect "LLAMA_RUNTIME_ID default"      "llama.cpp@b12649-macos-arm64"            "$(cfg LLAMA_RUNTIME_ID)"
expect "LLAMA_RT_DYLIB_COUNT is 17"    17                                         "$(cfg LLAMA_RT_DYLIB_COUNT)"
expect "LLAMA_RUNTIME_ID is overridable" "x@4" "$( LLAMA_RUNTIME_ID=x@4; . "$tmp/cfg.sh"; echo "$LLAMA_RUNTIME_ID" )"
expect "VISION_MANIFEST_ID is overridable"  "x@1" "$( VISION_MANIFEST_ID=x@1; . "$tmp/cfg.sh"; echo "$VISION_MANIFEST_ID" )"
expect "EMBED_MANIFEST_ID is overridable"   "x@2" "$( EMBED_MANIFEST_ID=x@2; . "$tmp/cfg.sh"; echo "$EMBED_MANIFEST_ID" )"
expect "RERANK_MANIFEST_ID is overridable"  "x@3" "$( RERANK_MANIFEST_ID=x@3; . "$tmp/cfg.sh"; echo "$RERANK_MANIFEST_ID" )"
expect "the vision snapshot is the pinned revision, not a repo id" \
  "$HF_HOME/hub/models--mlx-community--Qwen2.5-VL-7B-Instruct-4bit/snapshots/fdcc572e8b05ba9daeaf71be8c9e4267c826ff9b" "$(cfg VISION_SNAPSHOT)"
expect "VISION_FILE_COUNT is 3 (two shards and the tokenizer)" 3 "$(cfg VISION_FILE_COUNT)"
expect "REASON_MANIFEST_ID default"  "qwen3.6-35b-a3b-mlx-4bit@38740b84" "$(cfg REASON_MANIFEST_ID)"
expect "the reason snapshot is the pinned revision, not a repo id" \
  "$HF_HOME/hub/models--mlx-community--Qwen3.6-35B-A3B-4bit/snapshots/38740b847e4cb78f352aba30aa41c76e08e6eb46" "$(cfg REASON_SNAPSHOT)"
expect "REASON_FILE_COUNT is 5 (four shards and the tokenizer)" 5 "$(cfg REASON_FILE_COUNT)"
. "$tmp/cfg.sh"
. "$tmp/fns.sh"

# --- fixtures -------------------------------------------------------------------------------------
PYTHON=$(command -v python3)
PROV="$REPO_ROOT/scripts/ops/provenance/provenance.py"
PROV_MANIFEST="$tmp/MANIFEST.json"
EMBED_SIZE=4096; RERANK_SIZE=8192
cat > "$tmp/mkfix.py" <<'EOF'
import copy, hashlib, json, sys
real, out, embed_id, rerank_id, embed_size, rerank_size = sys.argv[1:]
arts = json.load(open(real))["artifacts"]
vision = next(a for a in arts if a["id"] == "qwen2.5-vl-7b-instruct-mlx-4bit@fdcc572e")
reason = next(a for a in arts if a["id"] == "qwen3.6-35b-a3b-mlx-4bit@38740b84")
def gguf(id_, name, size):   # the stand-in file is `size` zero bytes, so the manifested sha256 is theirs
    return {"id": id_, "kind": "model", "status": "verified", "trust_tier": "packager", "format": "gguf",
            "verified_on": ["mac"], "verified_at": "2026-12-01T00:00:00Z",
            "source": {"host": "huggingface", "repo": "gpustack/x-GGUF", "revision": "0" * 40},
            "files": [{"path": name, "sha256": hashlib.sha256(bytes(int(size))).hexdigest(), "size": int(size), "local_path": name}]}
json.dump({"schema_version": 1, "artifacts": [copy.deepcopy(vision), copy.deepcopy(reason),
          gguf(embed_id, "bge-m3-Q8_0.gguf", embed_size), gguf(rerank_id, "bge-reranker-v2-m3-Q8_0.gguf", rerank_size)]},
          open(out, "w"))
gated = lambda e: sum(1 for f in e["files"] if f["path"].endswith(".safetensors") or f["path"] == "tokenizer.json")
print(len(vision["files"]), gated(vision), gated(reason))
EOF
read -r nfiles n nreason < <("$PYTHON" "$tmp/mkfix.py" "$REPO_ROOT/models/MANIFEST.json" "$PROV_MANIFEST" "$EMBED_MANIFEST_ID" "$RERANK_MANIFEST_ID" "$EMBED_SIZE" "$RERANK_SIZE")
[ "${n:-0}" -gt 0 ] && [ "${nreason:-0}" -gt 0 ] || { echo "FAIL: a real entry has no gated files (vacuous run)"; exit 1; }
expect "VISION_FILE_COUNT matches the weights and tokenizer of the manifest entry" "$n" "$VISION_FILE_COUNT"
expect "REASON_FILE_COUNT matches the weights and tokenizer of the manifest entry" "$nreason" "$REASON_FILE_COUNT"
[ "$nfiles" -gt "$n" ] && echo "ok   the vision entry also records its non-weight files ($nfiles in all), which the gate leaves alone" \
  || { echo "FAIL: the vision entry has only $nfiles files, the gate checks $n"; fails=$((fails+1)); }

mksnap() {   # mksnap <dir> [manifest id]: sparse stand-ins at the manifested sizes
  rm -rf "$1"; mkdir -p "$1"
  "$PYTHON" - "$PROV_MANIFEST" "${2:-$VISION_MANIFEST_ID}" "$1" <<'EOF'
import json, os, sys
manifest, wanted, dest = sys.argv[1:]
entry = next(a for a in json.load(open(manifest))["artifacts"] if a["id"] == wanted)
for f in entry["files"]:
    with open(os.path.join(dest, f.get("local_path") or f["path"]), "wb") as fh:
        fh.truncate(f["size"])
EOF
}
# A stand-in llama.cpp release (bead 7mks): the entry LLAMA_RUNTIME_ID of the temp manifest (3 dylibs; LLAMA_RT_DYLIB_COUNT follows) and
# a tree of its files under LLAMA_RUNTIMES_DIR, with the release's versioned-dylib symlinks, which the manifest does not list.
LLAMA_RT_DYLIB_COUNT=3
RTD="$LLAMA_RUNTIMES_DIR/${LLAMA_RUNTIME_ID//@/-}/llama-b1"; RTEXE="$RTD/llama-server"
cat > "$tmp/mkrt.py" <<'EOF'
import hashlib, json, os, shutil, sys
manifest, rt_id, rt_dir, mode = sys.argv[1:]
FILES = {"llama-b1/llama-server": (b"#!/bin/sh\nexit 0\n", 0o755), "llama-b1/libllama.1.0.0.dylib": (b"llama-dylib", 0o644),
         "llama-b1/libggml.1.0.0.dylib": (b"ggml-dylib", 0o644), "llama-b1/libmtmd.1.0.0.dylib": (b"mtmd-dylib", 0o644),
         "llama-b1/LICENSE": (b"mit", 0o644)}
LINKS = {"llama-b1/libllama.1.dylib": "libllama.1.0.0.dylib", "llama-b1/libllama.dylib": "libllama.1.dylib",
         "llama-b1/libggml.1.dylib": "libggml.1.0.0.dylib", "llama-b1/libmtmd.1.dylib": "libmtmd.1.0.0.dylib"}
if mode == "entry":
    doc = json.load(open(manifest))
    doc["artifacts"].append({"id": rt_id, "kind": "runtime", "status": "verified", "trust_tier": "origin", "format": "zip",
        "source": {"host": "github", "repo": "ggml-org/llama.cpp", "revision": "b1", "asset": "llama-b1-bin-macos-arm64.tar.gz",
                   "url": "https://github.com/ggml-org/llama.cpp/releases/download/b1/llama-b1-bin-macos-arm64.tar.gz"},
        "files": [{"path": "zip:llama-b1-bin-macos-arm64.tar.gz", "sha256": "0" * 64, "size": 1}] +
                 [{"path": n, "sha256": hashlib.sha256(d).hexdigest(), "size": len(d)} for n, (d, _) in FILES.items()],
        "verified_on": ["mac"], "verified_at": "2026-12-01T00:00:00Z"})
    json.dump(doc, open(manifest, "w"))
root = os.path.join(rt_dir, rt_id.replace("@", "-"))
shutil.rmtree(root, ignore_errors=True)
for n, (d, m) in FILES.items():
    p = os.path.join(root, n); os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, "wb").write(d); os.chmod(p, m)
for n, t in LINKS.items():
    os.symlink(t, os.path.join(root, n))
EOF
"$PYTHON" "$tmp/mkrt.py" "$PROV_MANIFEST" "$LLAMA_RUNTIME_ID" "$LLAMA_RUNTIMES_DIR" entry
mkrt() { "$PYTHON" "$tmp/mkrt.py" "$PROV_MANIFEST" "$LLAMA_RUNTIME_ID" "$LLAMA_RUNTIMES_DIR" tree; }
MODELS_DIR="$tmp/models"; mkdir -p "$MODELS_DIR"
mkggufs() {
  rm -f "$MODELS_DIR"/*.gguf
  truncate -s "$EMBED_SIZE" "$MODELS_DIR/bge-m3-Q8_0.gguf"
  truncate -s "$RERANK_SIZE" "$MODELS_DIR/bge-reranker-v2-m3-Q8_0.gguf"
}
# the HF cache layout: <repo dir>/snapshots/<sha>, with <repo dir>/refs/main naming the sha a repo-id request loads
VSHA=fdcc572e8b05ba9daeaf71be8c9e4267c826ff9b; RSHA=38740b847e4cb78f352aba30aa41c76e08e6eb46
VREPO="$tmp/hub/models--mlx-community--Qwen2.5-VL-7B-Instruct-4bit"; RREPO="$tmp/hub/models--mlx-community--Qwen3.6-35B-A3B-4bit"
VSNAP="$VREPO/snapshots/$VSHA"; RSNAP="$RREPO/snapshots/$RSHA"
mkdir -p "$VREPO/refs" "$RREPO/refs"; printf '%s' "$VSHA" > "$VREPO/refs/main"; printf '%s' "$RSHA" > "$RREPO/refs/main"
VISION_SNAPSHOT="$VSNAP"; mksnap "$VISION_SNAPSHOT"; mkggufs; mkrt
REASON_SNAPSHOT="$RSNAP"; mksnap "$REASON_SNAPSHOT" "$REASON_MANIFEST_ID"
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
VISION_SNAPSHOT="$VSNAP"; mksnap "$VISION_SNAPSHOT"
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
expect "gguf_path: MODELS_DIR first" "$MODELS_DIR/bge-m3-Q8_0.gguf" "$(gguf_path EMBED_FILE bge-m3-Q8_0.gguf)"
expect "gguf_path: a name that is nowhere resolves to MODELS_DIR (the refusal names it)" "$MODELS_DIR/nope.gguf" "$(gguf_path NOPE_FILE nope.gguf)"
unset MODELS_DIR
expect "gguf_path: MODELS_DIR defaults as the start scripts do" "$HOME/.qwen-coprocessor-stack/models/nope.gguf" "$(gguf_path NOPE_FILE nope.gguf)"
MODELS_DIR="$tmp/models"
has "the embed gate resolves EMBED_FILE as start-embed-server.sh does" 'gguf_prov_ok EMBED_FILE bge-m3-Q8_0.gguf' "$ka"
has "the rerank gate resolves RERANK_FILE as start-rerank-server.sh does" 'gguf_prov_ok RERANK_FILE bge-reranker-v2-m3-Q8_0.gguf' "$ka"
has "start-embed-server.sh defaults to the same file"   'EMBED_FILE="${EMBED_FILE:-bge-m3-Q8_0.gguf}"' "$REPO_ROOT/scripts/start-embed-server.sh"
has "start-rerank-server.sh defaults to the same file"  'RERANK_FILE="${RERANK_FILE:-bge-reranker-v2-m3-Q8_0.gguf}"' "$REPO_ROOT/scripts/start-rerank-server.sh"

# --- the GGUF gate hashes the file: the same size with other bytes refuses -------------------------------------------------
mkggufs; printf 'X' | dd of="$MODELS_DIR/bge-m3-Q8_0.gguf" bs=1 conv=notrunc 2>/dev/null
embed_prov_ok; expect "embed: the same size with different bytes refuses" 1 $?
case "$(reason)" in *"sha256 mismatch"*) echo "ok   embed: the reason is the sha256 mismatch"; ;; *) echo "FAIL embed: reason [$(reason)] is not a sha256 mismatch"; fails=$((fails+1));; esac
mkggufs; printf 'X' | dd of="$MODELS_DIR/bge-reranker-v2-m3-Q8_0.gguf" bs=1 conv=notrunc 2>/dev/null
rerank_prov_ok; expect "rerank: the same size with different bytes refuses" 1 $?
mkggufs; embed_prov_ok; expect "embed: the untouched file passes" 0 $?
expect "embed: a pass records the path it checked" "$MODELS_DIR/bge-m3-Q8_0.gguf" "$GATED_GGUF"
has "the GGUF gates hash with a raised cap" '--verify-sha256 --verify-max-mib 1024' "$ka"

# --- .env: the start scripts source $ROOT/.env (set -a) before they read MODELS_DIR / EMBED_FILE; so does the gate ----------
keep_root=$REPO_ROOT; REPO_ROOT="$tmp/root"; export REPO_ROOT; mkdir -p "$REPO_ROOT/models" "$tmp/moved"
expect "gguf_path: no .env, the environment decides" "$MODELS_DIR/bge-m3-Q8_0.gguf" "$(gguf_path EMBED_FILE bge-m3-Q8_0.gguf)"
printf '# MODELS_DIR=/nowhere\n# EMBED_FILE=x.gguf\n\n' > "$REPO_ROOT/.env"
expect "gguf_path: a .env of only comments changes nothing (the checkout's .env today)" "$MODELS_DIR/bge-m3-Q8_0.gguf" "$(gguf_path EMBED_FILE bge-m3-Q8_0.gguf)"
printf 'MODELS_DIR=%s\n' "$tmp/moved" > "$REPO_ROOT/.env"
expect "gguf_path: a .env that moves MODELS_DIR is followed" "$tmp/moved/bge-m3-Q8_0.gguf" "$(gguf_path EMBED_FILE bge-m3-Q8_0.gguf)"
embed_prov_ok; expect "embed: the gate looks in the moved directory, where the file is missing" 1 $?
case "$(reason)" in *"$tmp/moved/bge-m3-Q8_0.gguf"*) echo "ok   embed: and the refusal names that path"; ;; *) echo "FAIL embed: reason [$(reason)] does not name the moved path"; fails=$((fails+1));; esac
truncate -s "$EMBED_SIZE" "$tmp/moved/bge-m3-Q8_0.gguf"
embed_prov_ok; expect "embed: and passes on the file there" 0 $?
expect "embed: and records the moved path" "$tmp/moved/bge-m3-Q8_0.gguf" "$GATED_GGUF"
printf 'EMBED_FILE=other.gguf\n' > "$REPO_ROOT/.env"
expect "gguf_path: a .env that changes EMBED_FILE is followed" "$MODELS_DIR/other.gguf" "$(gguf_path EMBED_FILE bge-m3-Q8_0.gguf)"
embed_prov_ok; expect "embed: and the gate refuses that unmanifested name" 1 $?
( export EMBED_FILE=from-env.gguf; expect "gguf_path: .env wins over the environment, as in the start script" "$MODELS_DIR/other.gguf" "$(gguf_path EMBED_FILE bge-m3-Q8_0.gguf)" )
( export EMBED_FILE=from-env.gguf; rm "$REPO_ROOT/.env"; expect "gguf_path: with no .env the environment's name is used" "$MODELS_DIR/from-env.gguf" "$(gguf_path EMBED_FILE bge-m3-Q8_0.gguf)" )
printf 'RERANK_FILE=moved-rerank.gguf\n' > "$REPO_ROOT/.env"
expect "gguf_path: RERANK_FILE is followed the same way" "$MODELS_DIR/moved-rerank.gguf" "$(gguf_path RERANK_FILE bge-reranker-v2-m3-Q8_0.gguf)"
printf 'if [ then\n' > "$REPO_ROOT/.env"
expect "gguf_path: a .env that does not source prints nothing" "" "$(gguf_path EMBED_FILE bge-m3-Q8_0.gguf)"
embed_prov_ok; expect "embed: and the gate refuses" 1 $?
case "$(reason)" in *".env"*) echo "ok   embed: and says why"; ;; *) echo "FAIL embed: reason [$(reason)] does not name the .env"; fails=$((fails+1));; esac
rm -f "$REPO_ROOT/.env"; REPO_ROOT=$keep_root; export REPO_ROOT

# --- the llama-server runtime gate (bead 7mks): the binary and every dylib beside it ------------------------------------------------
mkrt; llama_prov_ok; expect "runtime: an intact install passes" 0 $?
expect "runtime: a pass records the path it checked" "$RTEXE" "$LLAMA_EXE"
embed_prov_ok;  expect "runtime: embed passes with the runtime and the GGUF intact" 0 $?
expect "runtime: and records both paths" "$RTEXE $MODELS_DIR/bge-m3-Q8_0.gguf" "$LLAMA_EXE $GATED_GGUF"
rerank_prov_ok; expect "runtime: rerank passes with the runtime and the GGUF intact" 0 $?
expect "runtime: and records both paths" "$RTEXE $MODELS_DIR/bge-reranker-v2-m3-Q8_0.gguf" "$LLAMA_EXE $GATED_GGUF"
printf 'X' | dd of="$RTEXE" bs=1 conv=notrunc 2>/dev/null
llama_prov_ok; expect "runtime: a binary of the same size with other bytes refuses" 1 $?
case "$(reason)" in *"sha256 mismatch"*) echo "ok   runtime: the reason is the sha256 mismatch"; ;; *) echo "FAIL runtime: reason [$(reason)] is not a sha256 mismatch"; fails=$((fails+1));; esac
expect "runtime: a refusal clears the recorded path" "" "$LLAMA_EXE"
embed_prov_ok;  expect "runtime: embed refuses on it, though its GGUF is intact" 1 $?
rerank_prov_ok; expect "runtime: rerank refuses on it" 1 $?
expect "runtime: and neither records a path" "|" "$LLAMA_EXE|$GATED_GGUF"
mkrt; printf 'X' | dd of="$RTD/libllama.1.0.0.dylib" bs=1 conv=notrunc 2>/dev/null
llama_prov_ok; expect "runtime: a dylib of the same size with other bytes refuses" 1 $?
case "$(reason)" in *"libllama.1.0.0.dylib"*"sha256 mismatch"*) echo "ok   runtime: and the reason names the dylib"; ;; *) echo "FAIL runtime: reason [$(reason)]"; fails=$((fails+1));; esac
mkrt; printf x >> "$RTD/libggml.1.0.0.dylib"
llama_prov_ok; expect "runtime: a dylib of the wrong size refuses" 1 $?
mkrt; rm "$RTD/libmtmd.1.0.0.dylib"
llama_prov_ok; expect "runtime: a deleted dylib refuses (the count)" 1 $?
case "$(reason)" in *"2 of 3 manifested dylibs"*|*"does not resolve"*) echo "ok   runtime: and the reason is the count or the dangling link"; ;; *) echo "FAIL runtime: reason [$(reason)]"; fails=$((fails+1));; esac
mkrt; printf 'x' > "$RTD/libextra.dylib"
llama_prov_ok; expect "runtime: a dylib the manifest does not list refuses" 1 $?
mkrt; printf 'x' > "$RTD/libggml-evil.so"
llama_prov_ok; expect "runtime: a .so beside the binary refuses" 1 $?
mkrt; rm "$RTEXE"
llama_prov_ok; expect "runtime: a missing binary refuses" 1 $?
case "$(reason)" in *"install-runtime"*) echo "ok   runtime: and the reason names the install step"; ;; *) echo "FAIL runtime: reason [$(reason)]"; fails=$((fails+1));; esac
mkrt; mv "$RTEXE" "$RTD/real-server"; ln -s real-server "$RTEXE"
llama_prov_ok; expect "runtime: a symlinked binary refuses" 1 $?
mkrt; rm "$RTD/libllama.1.dylib"; ln -s /usr/lib/libSystem.B.dylib "$RTD/libllama.1.dylib"
llama_prov_ok; expect "runtime: a dylib symlink out of the directory refuses" 1 $?
mkrt; rm "$RTD/libllama.1.dylib"; ln -s nothing.dylib "$RTD/libllama.1.dylib"
llama_prov_ok; expect "runtime: a dangling dylib symlink refuses" 1 $?
mkrt; rm "$RTD/libllama.1.dylib"; ln -s llama-server "$RTD/libllama.1.dylib"
llama_prov_ok; expect "runtime: a dylib symlink to a non-dylib refuses" 1 $?
mkrt; llama_prov_ok; expect "runtime: passes again once reinstalled" 0 $?
keep=$LLAMA_RUNTIME_ID; LLAMA_RUNTIME_ID="no-such-entry@00000000"
llama_prov_ok; expect "runtime: an id that is not in the manifest refuses" 1 $?
LLAMA_RUNTIME_ID=$keep
keep=$LLAMA_RT_DYLIB_COUNT; LLAMA_RT_DYLIB_COUNT=4
llama_prov_ok; expect "runtime: a count that does not match refuses" 1 $?
LLAMA_RT_DYLIB_COUNT=$keep
# the wrong path: what the start script would run is not the installed release
keep_root=$REPO_ROOT; REPO_ROOT="$tmp/root"; export REPO_ROOT; mkdir -p "$REPO_ROOT" "$tmp/src/build/bin" "$tmp/elsewhere"
printf 'other build' > "$tmp/src/build/bin/llama-server"; chmod +x "$tmp/src/build/bin/llama-server"
cp "$RTEXE" "$tmp/elsewhere/llama-server"
printf 'LLAMA_DIR=%s\n' "$tmp/src" > "$REPO_ROOT/.env"
expect "runtime: a .env LLAMA_DIR is followed, as the start script follows it" "$tmp/src/build/bin/llama-server" "$(llama_resolve_exe && printf '%s' "$LLAMA_EXE")"
llama_prov_ok; expect "runtime: a source build (LLAMA_DIR) refuses" 1 $?
case "$(reason)" in *"size mismatch"*|*"sha256 mismatch"*|*"not manifested"*) echo "ok   runtime: and says it is not the manifested binary"; ;; *) echo "FAIL runtime: reason [$(reason)]"; fails=$((fails+1));; esac
printf 'LLAMA_BIN=%s\n' "$tmp/elsewhere/llama-server" > "$REPO_ROOT/.env"
llama_prov_ok; expect "runtime: the manifested bytes at another path, with no dylibs beside them, refuse" 1 $?
case "$(reason)" in *"0 of 3 manifested dylibs"*) echo "ok   runtime: and the reason is the count"; ;; *) echo "FAIL runtime: reason [$(reason)]"; fails=$((fails+1));; esac
( export LLAMA_BIN="$tmp/elsewhere/llama-server"; rm -f "$REPO_ROOT/.env"; llama_prov_ok; echo "$?" > "$tmp/rc.out" )
expect "runtime: LLAMA_BIN in the environment is followed too" 1 "$(cat "$tmp/rc.out")"
printf 'LLAMA_RUNTIME_ID=no-such-entry@1\n' > "$REPO_ROOT/.env"
llama_prov_ok; expect "runtime: an .env that names another runtime id refuses" 1 $?
printf 'if [ then\n' > "$REPO_ROOT/.env"
llama_prov_ok; expect "runtime: an .env that does not source refuses" 1 $?
case "$(reason)" in *".env"*) echo "ok   runtime: and says why"; ;; *) echo "FAIL runtime: reason [$(reason)]"; fails=$((fails+1));; esac
rm -f "$REPO_ROOT/.env"; llama_prov_ok; expect "runtime: with no .env the installed release is the default" 0 $?
expect "runtime: which is the path provenance.py runtime-path names" "$RTEXE" "$LLAMA_EXE"
REPO_ROOT=$keep_root; export REPO_ROOT
printf '#!/bin/sh\nexec sleep 30\n' > "$tmp/sleepy"; chmod +x "$tmp/sleepy"
( PYTHON="$tmp/sleepy"; PROV_PY_TIMEOUT=1; t0=$SECONDS; llama_prov_ok; rc=$?; echo "$rc $((SECONDS - t0)) $PROV_REASON" > "$tmp/rttimeout.out" )
read -r rrc rsecs _ < "$tmp/rttimeout.out"
expect "runtime: a hung interpreter refuses" 1 "$rrc"
[ "$rsecs" -le 5 ] && echo "ok   runtime: and within the bound (${rsecs}s)" || { echo "FAIL runtime gate took ${rsecs}s with a 1 s bound"; fails=$((fails+1)); }
has "runtime: the timeout reason names TCC" "TCC" "$tmp/rttimeout.out"
has "the embed gate checks the runtime first" 'llama_prov_ok && gguf_prov_ok EMBED_FILE' "$ka"
has "the rerank gate checks the runtime first" 'llama_prov_ok && gguf_prov_ok RERANK_FILE' "$ka"
has "the runtime check hashes the binary and the dylibs" 'prov_check_file "$f" "$LLAMA_RUNTIME_ID" hash' "$ka"

# --- the start scripts refuse any file but the gated one --------------------------------------------------------------------------
for slot in embed rerank; do
  root="$tmp/ss-$slot"; mkdir -p "$root/scripts" "$root/models"
  cp "$REPO_ROOT/scripts/start-$slot-server.sh" "$root/scripts/"
  ln -s "$REPO_ROOT/scripts/ops" "$root/scripts/ops"   # the default llama-server is asked of provenance.py
  uc=$(echo "$slot" | tr a-z A-Z)
  fileval=$([ "$slot" = embed ] && echo bge-m3-Q8_0.gguf || echo bge-reranker-v2-m3-Q8_0.gguf)
  mkdir -p "$tmp/gated" "$tmp/other"; : > "$tmp/gated/$fileval"; : > "$tmp/other/$fileval"
  run_ss() {   # run_ss <gated GGUF path or empty> [gated llama-server path] -> output in $tmp/ss.out
    ( cd "$root" && HOME="$tmp/home" MODELS_DIR="$tmp/gated" LLAMA_DIR="$tmp/no-llama" QWEN_GATED_GGUF="$1" QWEN_GATED_LLAMA_BIN="${2:-}" \
        bash "$root/scripts/start-$slot-server.sh" ) > "$tmp/ss.out" 2>&1; }
  run_ss "$tmp/gated/$fileval"
  hasnt "$slot start script: the gated path is accepted" "refusing to start" "$tmp/ss.out"
  has   "$slot start script: and goes on to its own checks" "llama-server not found" "$tmp/ss.out"
  run_ss ""
  hasnt "$slot start script: no gated path, no check" "refusing to start" "$tmp/ss.out"
  run_ss "$tmp/other/$fileval"
  has   "$slot start script: another gated path is refused" "refusing to start" "$tmp/ss.out"
  hasnt "$slot start script: and never reaches its own checks" "llama-server not found" "$tmp/ss.out"
  printf 'MODELS_DIR=%s\n' "$tmp/other" > "$root/.env"
  run_ss "$tmp/gated/$fileval"
  has   "$slot start script: an .env that moves MODELS_DIR after the gate is refused" "refusing to start" "$tmp/ss.out"
  printf 'QWEN_GATED_GGUF=%s\n' "$tmp/other/$fileval" > "$root/.env"
  run_ss "$tmp/gated/$fileval"
  hasnt "$slot start script: an .env cannot set the gated path itself" "refusing to start" "$tmp/ss.out"
  rm -f "$root/.env"
  # the llama-server: LLAMA_DIR/build/bin/llama-server here, so the gated path is that one
  run_ss "" "$tmp/no-llama/build/bin/llama-server"
  hasnt "$slot start script: the gated llama-server path is accepted" "refusing to start" "$tmp/ss.out"
  has   "$slot start script: and it goes on to its own checks" "llama-server not found at $tmp/no-llama/build/bin/llama-server" "$tmp/ss.out"
  has   "$slot start script: which name the install step" "install-runtime --id llama.cpp@b12649-macos-arm64" "$tmp/ss.out"
  run_ss "" "$RTEXE"
  has   "$slot start script: another gated llama-server is refused" "refusing to start" "$tmp/ss.out"
  has   "$slot start script: and the refusal names both paths" "gated $RTEXE but this script would run $tmp/no-llama/build/bin/llama-server" "$tmp/ss.out"
  hasnt "$slot start script: and never reaches its own checks" "llama-server not found" "$tmp/ss.out"
  printf 'LLAMA_BIN=%s\n' "$tmp/elsewhere/llama-server" > "$root/.env"
  run_ss "" "$tmp/no-llama/build/bin/llama-server"
  has   "$slot start script: an .env that moves LLAMA_BIN after the gate is refused" "refusing to start" "$tmp/ss.out"
  printf 'QWEN_GATED_LLAMA_BIN=%s\n' "$tmp/elsewhere/llama-server" > "$root/.env"
  run_ss "" "$tmp/no-llama/build/bin/llama-server"
  hasnt "$slot start script: an .env cannot set the gated llama-server itself" "refusing to start" "$tmp/ss.out"
  rm -f "$root/.env"
  # no LLAMA_BIN and no LLAMA_DIR: under the keepalive the gated path is the llama-server and python is never run here (a TCC-blocked
  # interpreter would freeze the synchronous loop, bead b1y); on a manual run the installed release is asked of provenance.py, bounded
  printf '#!/bin/sh\necho called >> "%s"\nexec "%s" "$@"\n' "$tmp/py-called" "$PYTHON" > "$tmp/py-spy"; chmod +x "$tmp/py-spy"
  run_ss_default() {   # run_ss_default <gated llama-server or empty> [python]; the port is one nothing listens on, the stand-in server exits at once
    ( cd "$root" && env HOME="$tmp/home" MODELS_DIR="$tmp/gated" PROV_MANIFEST="$PROV_MANIFEST" PYTHON="${2:-$tmp/py-spy}" QWEN_PROV_PY_TIMEOUT=1 \
        QWEN_GATED_GGUF="" QWEN_GATED_LLAMA_BIN="$1" "${uc}_PORT=1" "${uc}_HEALTH_WAIT_SECS=1" bash "$root/scripts/start-$slot-server.sh" ) > "$tmp/ss.out" 2>&1; }
  rm -f "$tmp/py-called"; run_ss_default "$RTEXE"
  hasnt "$slot start script: the gated llama-server is accepted as the default" "refusing to start" "$tmp/ss.out"
  has   "$slot start script: and it goes on to start it" "Starting llama-server" "$tmp/ss.out"
  expect "$slot start script: and runs no python to find it" 0 "$([ -f "$tmp/py-called" ] && echo 1 || echo 0)"
  rm -f "$tmp/py-called"; run_ss_default ""
  expect "$slot start script: a manual run asks provenance.py for the installed release" 1 "$([ -f "$tmp/py-called" ] && echo 1 || echo 0)"
  has   "$slot start script: and goes on to start it" "Starting llama-server" "$tmp/ss.out"
  ( t0=$SECONDS; run_ss_default "" "$tmp/sleepy"; echo "$? $((SECONDS - t0))" > "$tmp/ss.rc" )
  read -r ssrc sssecs < "$tmp/ss.rc"
  expect "$slot start script: a hung interpreter ends the script with 1" 1 "$ssrc"
  [ "$sssecs" -le 5 ] && echo "ok   $slot start script: within the bound (${sssecs}s)" || { echo "FAIL $slot start script took ${sssecs}s with a 1 s bound"; fails=$((fails+1)); }
  has   "$slot start script: and says the lookup timed out, naming TCC" "timed out after 1s" "$tmp/ss.out"
  has   "$slot start script: with the Full Disk Access hint" "TCC" "$tmp/ss.out"
done

# --- timeout bound: a hung interpreter refuses, it does not hang the loop -----------------------------------------
printf '#!/bin/sh\nexec sleep 30\n' > "$tmp/sleepy"; chmod +x "$tmp/sleepy"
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
# the start script is handed the path the gate checked, and nothing when the gate was bypassed or absent
printf '#!/bin/bash\necho "gated=${QWEN_GATED_GGUF:-}" > "$MARK"\n' > "$tmp/fake-start-env.sh"
run_http_env() { rm -f "$MARK" "$tmp/serving"; HF=0; HD=0; ensure_http 8081 embed-local "$tmp/fake-start-env.sh" embed-mac.log HF HD "$1" > "$LG" 2>&1; }
run_http_env embed_prov_ok
expect "ensure_http: the start script is handed the gated path" "gated=$MODELS_DIR/bge-m3-Q8_0.gguf" "$(cat "$MARK" 2>/dev/null)"
printf x >> "$MODELS_DIR/bge-m3-Q8_0.gguf"; PROVENANCE_ENFORCE=0
run_http_env embed_prov_ok
expect "ensure_http: under the bypass it is handed nothing (it cannot vouch for a path that failed)" "gated=" "$(cat "$MARK" 2>/dev/null)"
PROVENANCE_ENFORCE=1; mkggufs
run_http_env ""
expect "ensure_http: with no gate it is handed nothing" "gated=" "$(cat "$MARK" 2>/dev/null)"
GATED_GGUF="stale"; run_http_env ""
expect "ensure_http: and a stale path from an earlier gate is not passed on" "gated=" "$(cat "$MARK" 2>/dev/null)"
# the start script is handed MAC_BIND_HOST (bead wwqt), also when the keepalive's copy is a plain shell variable, not exported
printf '#!/bin/bash\necho "bind=${MAC_BIND_HOST-unset}" > "$MARK"\n' > "$tmp/fake-start-bind.sh"
run_http_bind() { rm -f "$MARK" "$tmp/serving"; HF=0; HD=0; ensure_http 8081 embed-local "$tmp/fake-start-bind.sh" embed-mac.log HF HD "" > "$LG" 2>&1; }
export -n MAC_BIND_HOST 2>/dev/null; MAC_BIND_HOST=127.0.0.1; run_http_bind
expect "ensure_http: the start script is handed MAC_BIND_HOST (loopback by default)" "bind=127.0.0.1" "$(cat "$MARK" 2>/dev/null)"
MAC_BIND_HOST=0.0.0.0; run_http_bind
expect "ensure_http: and MAC_BIND_HOST=0.0.0.0 reaches it" "bind=0.0.0.0" "$(cat "$MARK" 2>/dev/null)"
MAC_BIND_HOST=127.0.0.1
# the same for the llama-server the gate checked (bead 7mks)
printf '#!/bin/bash\necho "bin=${QWEN_GATED_LLAMA_BIN:-}" > "$MARK"\n' > "$tmp/fake-start-bin.sh"
run_http_bin() { rm -f "$MARK" "$tmp/serving"; HF=0; HD=0; ensure_http 8081 embed-local "$tmp/fake-start-bin.sh" embed-mac.log HF HD "$1" > "$LG" 2>&1; }
run_http_bin embed_prov_ok
expect "ensure_http: the start script is handed the gated llama-server" "bin=$RTEXE" "$(cat "$MARK" 2>/dev/null)"
printf x >> "$RTD/libggml.1.0.0.dylib"; PROVENANCE_ENFORCE=1
run_http_bin embed_prov_ok
expect "ensure_http: a refused runtime does not run the start script" 0 "$([ -f "$MARK" ] && echo 1 || echo 0)"
has "ensure_http: and logs REFUSING" "REFUSING to launch embed-local — " "$LG"
PROVENANCE_ENFORCE=0
run_http_bin embed_prov_ok
expect "ensure_http: under the bypass it is handed no llama-server" "bin=" "$(cat "$MARK" 2>/dev/null)"
PROVENANCE_ENFORCE=1; mkrt
run_http_bin ""
expect "ensure_http: with no gate it is handed none" "bin=" "$(cat "$MARK" 2>/dev/null)"
LLAMA_EXE="stale"; run_http_bin ""
expect "ensure_http: and a stale one from an earlier gate is not passed on" "bin=" "$(cat "$MARK" 2>/dev/null)"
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
VISION_SNAPSHOT="$VSNAP"; mksnap "$VISION_SNAPSHOT"
rm -f "$VOUT"; PROVENANCE_ENFORCE=1; start_vision > "$LG" 2>&1; wait
has "start_vision: serves the snapshot path" "$VISION_SNAPSHOT" "$VOUT"
has "start_vision: with HF_HUB_OFFLINE=1" "HF_HUB_OFFLINE=1" "$VOUT"
expect "start_vision: binds MAC_BIND_HOST (loopback by default, bead 3emk)" "127.0.0.1" "$(grep -A1 -x -e '--host' "$VOUT" | tail -n 1)"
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

# --- refs/main: a request naming the repo id loads refs/main, past the gate ---------------------------------------------------------
mksnap "$VISION_SNAPSHOT"
vision_prov_ok; expect "vision: refs/main at the pinned sha passes" 0 $?
printf '%s\n' "$VSHA" > "$VREPO/refs/main"
vision_prov_ok; expect "vision: a refs/main with a trailing newline passes" 0 $?
printf '%s' "0123456789abcdef0123456789abcdef01234567" > "$VREPO/refs/main"
vision_prov_ok; expect "vision: a refs/main that moved refuses" 1 $?
case "$(reason)" in *refs/main*0123456789abcdef*"$VSHA"*) echo "ok   vision: the reason names refs/main, what it is and the pin"; ;; *) echo "FAIL vision: reason [$(reason)]"; fails=$((fails+1));; esac
: > "$VREPO/refs/main"
vision_prov_ok; expect "vision: an empty refs/main refuses" 1 $?
rm "$VREPO/refs/main"
vision_prov_ok; expect "vision: no refs/main passes (offline, the repo id then resolves to nothing)" 0 $?
printf '%s' "$VSHA" > "$VREPO/refs/main"
printf '%s' "0123456789abcdef0123456789abcdef01234567" > "$RREPO/refs/main"
reason_prov_ok; expect "reason: a refs/main that moved refuses" 1 $?
vision_prov_ok; expect "vision: and does not depend on the reason repo's refs" 0 $?
printf '%s' "$RSHA" > "$RREPO/refs/main"

# --- reason-mac gate ---------------------------------------------------------------------------------------------------------------------
reason_prov_ok; expect "reason: intact snapshot passes" 0 $?
rm "$REASON_SNAPSHOT/model-00004-of-00004.safetensors"
reason_prov_ok; expect "reason: a deleted shard refuses" 1 $?
mksnap "$REASON_SNAPSHOT" "$REASON_MANIFEST_ID"; printf x >> "$REASON_SNAPSHOT/model-00001-of-00004.safetensors"
reason_prov_ok; expect "reason: a shard of the wrong size refuses" 1 $?
mksnap "$REASON_SNAPSHOT" "$REASON_MANIFEST_ID"; : > "$REASON_SNAPSHOT/model-00005-of-00004.safetensors"
reason_prov_ok; expect "reason: an unmanifested shard refuses" 1 $?
mksnap "$REASON_SNAPSHOT" "$REASON_MANIFEST_ID"
keep=$REASON_MANIFEST_ID; REASON_MANIFEST_ID="$VISION_MANIFEST_ID"
reason_prov_ok; expect "reason: the vision entry does not vouch for it" 1 $?
REASON_MANIFEST_ID=$keep
reason_prov_ok; expect "reason: passes again with the right id" 0 $?

# --- start_reason: gated, serves the pinned snapshot offline -----------------------------------------------------------------------
cat > "$tmp/venv/bin/mlx_lm.server" <<'EOF'
#!/bin/sh
printf '%s\n' "HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-unset}" "$@" > "$ROUT"
EOF
chmod +x "$tmp/venv/bin/mlx_lm.server"; export ROUT="$tmp/reason-argv"
REASON_PAT='mlx_lm\.server.*--port 8084( |$)'; REASON_PID=0; REASON_DEADLINE=0; REASON_REFUSED=0; REASON_MAX_TOKENS=4096
reaped=0; reap_pat() { reaped=1; }
rm -f "$ROUT"; start_reason > "$LG" 2>&1; wait
has "start_reason: serves the snapshot path" "$REASON_SNAPSHOT" "$ROUT"
has "start_reason: with HF_HUB_OFFLINE=1" "HF_HUB_OFFLINE=1" "$ROUT"
expect "start_reason: binds MAC_BIND_HOST (loopback by default, bead 3emk)" "127.0.0.1" "$(grep -A1 -x -e '--host' "$ROUT" | tail -n 1)"
hasnt "start_reason: never the repo id" "mlx-community/Qwen3.6" "$ROUT"
expect "start_reason: reaps what it replaces" 1 "$reaped"
printf x >> "$REASON_SNAPSHOT/model-00001-of-00004.safetensors"; REASON_PID=0; REASON_DEADLINE=0; reaped=0
rm -f "$ROUT"; start_reason > "$LG" 2>&1; wait
expect "start_reason: a refusal spawns nothing" 0 "$([ -f "$ROUT" ] && echo 1 || echo 0)"
expect "start_reason: and reaps nothing" 0 "$reaped"
has "start_reason: and logs REFUSING" "REFUSING to launch reason-mac — " "$LG"
expect "start_reason: and arms no load deadline" 0 "$REASON_DEADLINE"
mksnap "$REASON_SNAPSHOT" "$REASON_MANIFEST_ID"; REASON_REFUSED=0

# --- launch_gate: a refusal is remembered for GATE_REFUSAL_CACHE_S, so a refused slot does not re-run python every tick ------
cnt="$tmp/gate.cnt"; : > "$cnt"
counting_gate() { echo x >> "$cnt"; PROV_REASON="stub refuses"; return 1; }
calls() { wc -l < "$cnt" | tr -d ' '; }
PROVENANCE_ENFORCE=1; GATE_REFUSAL_CACHE_S=60; R=0; R_RETRY_AT=0
launch_gate stub counting_gate R > "$LG" 2>&1; rc1=$?
launch_gate stub counting_gate R >> "$LG" 2>&1; rc2=$?
launch_gate stub counting_gate R >> "$LG" 2>&1; rc3=$?
expect "refusal cache: every call still refuses" "1 1 1" "$rc1 $rc2 $rc3"
expect "refusal cache: three asks within the window run the gate once" 1 "$(calls)"
expect "refusal cache: and log one REFUSING line" 1 "$(grep -c REFUSING "$LG")"
R_RETRY_AT=$((SECONDS - 1))
launch_gate stub counting_gate R >> "$LG" 2>&1; rc=$?
expect "refusal cache: after the window the gate runs again" 2 "$(calls)"
expect "refusal cache: and still refuses" 1 $rc
expect "refusal cache: and the streak still logged once" 1 "$(grep -c REFUSING "$LG")"
R2=0; launch_gate other counting_gate R2 >> "$LG" 2>&1
expect "refusal cache: another slot is not suppressed by it" 3 "$(calls)"
PROVENANCE_ENFORCE=0
launch_gate stub counting_gate R >> "$LG" 2>&1; rc=$?
expect "refusal cache: the bypass is not cached (it asks again and goes ahead)" "0 4" "$rc $(calls)"
PROVENANCE_ENFORCE=1; R=1; R_RETRY_AT=$((SECONDS + 600)); fixed_gate() { echo x >> "$cnt"; PROV_REASON=""; return 0; }
launch_gate stub fixed_gate R >> "$LG" 2>&1; rc=$?
expect "refusal cache: a fix waits out the window (a short wait, at most the cache time)" "1 4" "$rc $(calls)"
R_RETRY_AT=0
launch_gate stub fixed_gate R >> "$LG" 2>&1; rc=$?
expect "refusal cache: then the slot starts" "0 5" "$rc $(calls)"
has "the cache time is configurable and defaults to 60 s" 'GATE_REFUSAL_CACHE_S="${QWEN_GATE_REFUSAL_CACHE_S:-60}"' "$ka"

# --- adopt_gate: a server that is already up is gated, alerted about and never stopped -----------------------------------------------
: > "$cnt"; rm -f "$tmp/gate-ok"
FAKE_PID=100; lsof() { printf '%s\n' "$FAKE_PID"; }
killed=0; kill() { killed=1; }; reaped=0; reap_pat() { reaped=1; }
agate() { echo x >> "$cnt"; if [ -f "$tmp/gate-ok" ]; then PROV_REASON=""; return 0; fi; PROV_REASON="stub: 12 bytes, not 34"; return 1; }
PROVENANCE_ENFORCE=1; SECONDS=1000; AL="$tmp/adopt.log"; : > "$AL"
adopt_gate stubslot 8099 agate >> "$AL" 2>&1; rc=$?
expect "adopt_gate: a failing gate returns 1" 1 $rc
has "adopt_gate: and alerts" "ALERT stubslot adopt gate: stub: 12 bytes, not 34 — server pid 100 left running, not stopped; retry in 60s" "$AL"
adopt_gate stubslot 8099 agate >> "$AL" 2>&1; rc=$?
expect "adopt_gate: asked again at once it refuses without running the gate" "1 1" "$rc $(calls)"
expect "adopt_gate: and without a second alert" 1 "$(grep -c ALERT "$AL")"
SECONDS=1061; adopt_gate stubslot 8099 agate >> "$AL" 2>&1
expect "adopt_gate: the retry runs the gate" 2 "$(calls)"
expect "adopt_gate: and the same cause does not alert again" 1 "$(grep -c ALERT "$AL")"
SECONDS=1200; adopt_gate stubslot 8099 agate >> "$AL" 2>&1
expect "adopt_gate: the next retry is 300 s on, not 60" 2 "$(calls)"
SECONDS=1362; adopt_gate stubslot 8099 agate >> "$AL" 2>&1
expect "adopt_gate: and then it runs" 3 "$(calls)"
touch "$tmp/gate-ok"; SECONDS=1700
adopt_gate stubslot 8099 agate >> "$AL" 2>&1; rc=$?
expect "adopt_gate: a fixed server passes" 0 $rc
has "adopt_gate: and says so" "stubslot adopt gate now passes (pid 100)" "$AL"
adopt_gate stubslot 8099 agate >> "$AL" 2>&1
expect "adopt_gate: a pass is reused for the pid" "4" "$(calls)"
SECONDS=$((1700 + ADOPT_REGATE_EVERY + 1)); adopt_gate stubslot 8099 agate >> "$AL" 2>&1
expect "adopt_gate: and re-gated after the regate time" 5 "$(calls)"
FAKE_PID=101; adopt_gate stubslot 8099 agate >> "$AL" 2>&1
expect "adopt_gate: a new pid is gated at once" 6 "$(calls)"
rm "$tmp/gate-ok"; FAKE_PID=102; adopt_gate stubslot 8099 agate >> "$AL" 2>&1; rc=$?
expect "adopt_gate: a new pid that fails refuses" 1 $rc
has "adopt_gate: and alerts for that pid" "server pid 102 left running" "$AL"
FAKE_PID=""; adopt_gate stubslot 8099 agate >> "$AL" 2>&1; rc=$?
expect "adopt_gate: with nothing listening it does nothing" "0 7" "$rc $(calls)"
expect "adopt_gate: it never stopped anything" "0 0" "$killed $reaped"
PROVENANCE_ENFORCE=0; FAKE_PID=103; : > "$AL"; AG_ALERT_stubslot=""
adopt_gate stubslot 8099 agate >> "$AL" 2>&1; rc=$?
expect "adopt_gate: the bypass goes on" 0 $rc
has "adopt_gate: and is logged" "PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): adopted stubslot not verified — stub: 12 bytes, not 34" "$AL"
hasnt "adopt_gate: with no alert" "ALERT" "$AL"
PROVENANCE_ENFORCE=1; unset -f lsof kill
for slot in 'adopt_gate vision-mac 8083 vision_prov_ok' 'adopt_gate reason-mac 8084 reason_prov_ok' 'adopt_gate coder-mac 8085 coder_prov_ok' \
            'adopt_gate embed-local 8081 embed_adopt_ok' 'adopt_gate rerank-local 8082 rerank_adopt_ok'; do
  has "the loop adopt-gates: $slot" "$slot" "$ka"
done

# --- an adopted embed/rerank server must be running the gated llama-server, and is never stopped (bead 7mks) --------------------------------
# The running servers are stood in for by processes started after the install, so the "binary changed after the process started" check
# has a real start time. The process table lookup is stubbed to give the command line a server would have, and lsof the listening pid.
mkggufs; mkrt
sleep 60 & SP1=$!
sleep 60 & SP2=$!
ps() { case "$*" in *command=*) printf '%s -m x --port 8081 --host 0.0.0.0\n' "$FAKE_ARGV0" ;; *) command ps "$@" ;; esac; }
lsof() { printf '%s\n' "$FAKE_PID"; }
killed=0; kill() { killed=1; }; reaped=0; reap_pat() { reaped=1; }
FAKE_PID=$SP1; FAKE_ARGV0="$RTEXE"
embed_prov_ok && llama_exe_adopt_ok 8081; expect "adopt: a server running the gated binary passes" 0 $?
FAKE_ARGV0="$HOME/src/llama.cpp/build/bin/llama-server"
embed_prov_ok && llama_exe_adopt_ok 8081; expect "adopt: a server running another llama-server (the old source build) refuses" 1 $?
case "$(reason)" in "pid $SP1 runs $FAKE_ARGV0, not the gated $RTEXE") echo "ok   adopt: and the reason names both paths"; ;; *) echo "FAIL adopt: reason [$(reason)]"; fails=$((fails+1));; esac
FAKE_ARGV0="llama-server"
embed_prov_ok && llama_exe_adopt_ok 8081; expect "adopt: a bare argv0 refuses (it cannot be told from another binary)" 1 $?
FAKE_ARGV0="$tmp/elsewhere/llama-server"
embed_prov_ok && llama_exe_adopt_ok 8081; expect "adopt: the manifested bytes run from another path refuse" 1 $?
FAKE_ARGV0="$RTEXE"; FAKE_PID=""
embed_prov_ok && llama_exe_adopt_ok 8081; expect "adopt: nothing listening passes (adopt_gate has nothing to judge)" 0 $?
FAKE_PID=$SP1
printf x >> "$RTD/libggml.1.0.0.dylib"
embed_adopt_ok; expect "adopt: a runtime that fails its hash refuses even when the server runs the right path" 1 $?
mkrt; sleep 1; chmod 755 "$RTEXE"
rerank_adopt_ok; expect "adopt: a binary changed after the server started refuses" 1 $?
case "$(reason)" in *"newer than pid $SP1"*) echo "ok   adopt: and says the process runs an older image"; ;; *) echo "FAIL adopt: reason [$(reason)]"; fails=$((fails+1));; esac
mkrt
sleep 60 & SP4=$!   # started after the install
FAKE_PID=$SP4; FAKE_ARGV0="$RTEXE"
embed_adopt_ok; expect "adopt: a server started after the install, binary and dylibs, passes" 0 $?
sleep 1; chmod 640 "$RTD/libllama.1.0.0.dylib"
embed_adopt_ok; expect "adopt: a dylib changed after the server started refuses" 1 $?
case "$(reason)" in *"libllama.1.0.0.dylib is newer than pid $SP4"*) echo "ok   adopt: and the reason names the dylib"; ;; *) echo "FAIL adopt: reason [$(reason)]"; fails=$((fails+1));; esac
command kill "$SP4" 2>/dev/null
mkrt
# through adopt_gate: an ALERT, the server left running, and it is retried
PROVENANCE_ENFORCE=1; SECONDS=9000; AL="$tmp/adopt-llama.log"; : > "$AL"
FAKE_PID=$SP2; FAKE_ARGV0="$HOME/src/llama.cpp/build/bin/llama-server"
adopt_gate embed-local 8081 embed_adopt_ok >> "$AL" 2>&1; rc=$?
expect "adopt_gate: an embed server on the old binary refuses" 1 $rc
has "adopt_gate: and alerts, naming both binaries" "ALERT embed-local adopt gate: pid $SP2 runs $FAKE_ARGV0, not the gated $RTEXE — server pid $SP2 left running, not stopped; retry in 60s" "$AL"
adopt_gate rerank-local 8082 rerank_adopt_ok >> "$AL" 2>&1; rc=$?
expect "adopt_gate: so does a rerank server on it" 1 $rc
has "adopt_gate: with its own alert" "ALERT rerank-local adopt gate: pid $SP2 runs" "$AL"
expect "adopt_gate: nothing was stopped" "0 0" "$killed $reaped"
sleep 60 & SP3=$!   # started after the last install, as a server restarted onto the new binary is
FAKE_PID=$SP3; FAKE_ARGV0="$RTEXE"
adopt_gate embed-local 8081 embed_adopt_ok >> "$AL" 2>&1; rc=$?
expect "adopt_gate: a server (a new pid) on the gated binary passes" 0 $rc
has "adopt_gate: and says the gate now passes" "embed-local adopt gate now passes (pid $SP3)" "$AL"
PROVENANCE_ENFORCE=0; FAKE_PID=$SP2; FAKE_ARGV0="$HOME/src/llama.cpp/build/bin/llama-server"; AG_ALERT_embed_local=""; : > "$AL"
adopt_gate embed-local 8081 embed_adopt_ok >> "$AL" 2>&1; rc=$?
expect "adopt_gate: the bypass goes on" 0 $rc
has "adopt_gate: and is logged" "PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): adopted embed-local not verified — pid $SP2 runs" "$AL"
PROVENANCE_ENFORCE=1
unset -f kill ps lsof reap_pat
for pid in $SP1 $SP2 $SP3; do kill "$pid" 2>/dev/null; done; wait 2>/dev/null

# --- coder-mac's gate on a running server: coder_prov_ok, whose interpreter calls are bounded (bead 8f2i) -------------------------------------------------------------------
"$PYTHON" - "$REPO_ROOT/models/MANIFEST.json" "$CODER_MANIFEST_ID" "$tmp/csnap" <<'EOF'
import json, os, sys
manifest, wanted, dest = sys.argv[1:]
os.makedirs(dest, exist_ok=True)
for f in next(a for a in json.load(open(manifest))["artifacts"] if a["id"] == wanted)["files"]:
    with open(os.path.join(dest, f["path"]), "wb") as fh:
        fh.truncate(f["size"])
EOF
CODER_SNAPSHOT="$tmp/csnap"; LOGDIR="$tmp/logs"; keep_manifest=$PROV_MANIFEST; PROV_MANIFEST="$REPO_ROOT/models/MANIFEST.json"   # the coder entry is in the real manifest only
coder_prov_ok; expect "coder adopt gate: an intact snapshot passes" 0 $?
printf x >> "$tmp/csnap/tokenizer.json"
coder_prov_ok; expect "coder adopt gate: a changed file refuses" 1 $?
( PYTHON="$tmp/sleepy"; PROV_PY_TIMEOUT=1; t0=$SECONDS; coder_prov_ok; rc=$?
  echo "$rc $((SECONDS - t0)) $PROV_REASON" > "$tmp/ctimeout.out" )
read -r crc csecs _ < "$tmp/ctimeout.out"
expect "coder adopt gate: a hung interpreter refuses" 1 "$crc"
[ "$csecs" -le 5 ] && echo "ok   coder adopt gate: and within the bound (${csecs}s)" || { echo "FAIL coder adopt gate took ${csecs}s with a 1 s bound"; fails=$((fails+1)); }
has "coder adopt gate: the reason names TCC" "TCC" "$tmp/ctimeout.out"
PROV_MANIFEST=$keep_manifest
has "coder_prov_ok is the bounded snapshot gate, one function for the launch and the adopt path" 'snapshot_prov_ok "$CODER_SNAPSHOT" "$CODER_MANIFEST_ID" "$CODER_FILE_COUNT"' "$ka"

# --- the vision model watch ---------------------------------------------------------------------------------------------------------------------
WL="$tmp/watch.log"; : > "$WL"; VISION_MODEL_WARNED=""
curl() { printf '%s' "$FAKE_HEALTH"; }
FAKE_HEALTH='{"status":"healthy","loaded_model":"mlx-community/Qwen2.5-VL-7B-Instruct-4bit","loaded_adapter":null}'
vision_model_watch >> "$WL" 2>&1
has "model watch: a repo id in place of the snapshot warns" "WARN vision-mac is serving mlx-community/Qwen2.5-VL-7B-Instruct-4bit, not the pinned snapshot $VISION_SNAPSHOT" "$WL"
has "model watch: and names the fix" "must be the snapshot path" "$WL"
vision_model_watch >> "$WL" 2>&1
expect "model watch: once per model" 1 "$(grep -c WARN "$WL")"
FAKE_HEALTH="{\"status\":\"healthy\",\"loaded_model\":\"$VISION_SNAPSHOT\"}"; vision_model_watch >> "$WL" 2>&1
expect "model watch: the snapshot loaded again is quiet" 1 "$(grep -c WARN "$WL")"
FAKE_HEALTH='{"status":"healthy","loaded_model":"mlx-community/Qwen2.5-VL-7B-Instruct-4bit"}'; vision_model_watch >> "$WL" 2>&1
expect "model watch: and a later swap warns again" 2 "$(grep -c WARN "$WL")"
: > "$WL"; VISION_MODEL_WARNED=""
FAKE_HEALTH='{"status":"healthy","loaded_model":null}'; vision_model_watch >> "$WL" 2>&1
expect "model watch: no model loaded yet is quiet" 0 "$(wc -c < "$WL" | tr -d ' ')"
FAKE_HEALTH=''; vision_model_watch >> "$WL" 2>&1
expect "model watch: an unreachable server is quiet" 0 "$(wc -c < "$WL" | tr -d ' ')"
unset -f curl
has "the loop runs the model watch" 'vision_model_watch' "$ka"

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
bad=$("$PYTHON" "$tmp/ids.py" "$REPO_ROOT/models/MANIFEST.json" "$(cfg VISION_MANIFEST_ID)" "$(cfg REASON_MANIFEST_ID)" "$(cfg EMBED_MANIFEST_ID)" "$(cfg RERANK_MANIFEST_ID)")
expect "models/MANIFEST.json holds every default id as verified on mac" "" "$bad"
bad=$("$PYTHON" "$tmp/ids.py" "$REPO_ROOT/models/MANIFEST.json" "$(cfg LLAMA_RUNTIME_ID)")
expect "models/MANIFEST.json holds the llama.cpp runtime id as verified on mac" "" "$bad"
# LLAMA_RT_DYLIB_COUNT is the regular dylibs of that entry, llama-server is in it once, and its files are what the gate hashes
"$PYTHON" - "$REPO_ROOT/models/MANIFEST.json" "$(cfg LLAMA_RUNTIME_ID)" > "$tmp/rtreal.out" <<'EOF'
import json, sys
e = next(a for a in json.load(open(sys.argv[1]))["artifacts"] if a["id"] == sys.argv[2])
members = [f for f in e["files"] if not f["path"].startswith("zip:")]
print(sum(1 for f in members if f["path"].endswith(".dylib")), sum(1 for f in members if f["path"].endswith("/llama-server")), e["trust_tier"], e["kind"])
EOF
read -r real_dylibs real_servers real_tier real_kind < "$tmp/rtreal.out"
expect "LLAMA_RT_DYLIB_COUNT matches the dylibs of the manifest entry" "$real_dylibs" "$(cfg LLAMA_RT_DYLIB_COUNT)"
expect "the runtime entry has exactly one llama-server" 1 "$real_servers"
expect "the runtime entry is an origin-tier runtime (install-runtime installs nothing else)" "origin runtime" "$real_tier $real_kind"
for slot in embed rerank; do
  d=$(sed -n 's/^LLAMA_RUNTIME_ID="${LLAMA_RUNTIME_ID:-\(.*\)}"$/\1/p' "$REPO_ROOT/scripts/start-$slot-server.sh")
  expect "start-$slot-server.sh defaults to the same runtime id as the keepalive" "$(cfg LLAMA_RUNTIME_ID)" "$d"
done
expect "the keepalive installs where the start scripts look (the runtimes dir)" "$HOME/.qwen-coprocessor-stack/runtimes" "$(cfg LLAMA_RUNTIMES_DIR)"
has "the start scripts look in the same runtimes dir" '--runtimes-dir "$HOME/.qwen-coprocessor-stack/runtimes"' "$REPO_ROOT/scripts/start-embed-server.sh"

finished=1
[ "$fails" -eq 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
