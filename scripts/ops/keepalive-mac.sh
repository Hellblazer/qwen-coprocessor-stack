#!/usr/bin/env bash
# Keepalive for the Mac-side coprocessor servers (vision-on-mac migration, 2026-06-12).
# Holds, all co-resident on the M4 Max, restarting any that fall over:
#   - vision-mac  (:8083, Qwen2.5-VL-7B  via mlx_vlm)  — MLX, mlx-venv
#   - reason-mac  (:8084, Qwen3.6-35B-A3B via mlx_lm)  — MLX, mlx-venv (off by default)
#   - coder-mac   (:8085, Qwen3-Coder-Next 4-bit via mlx_lm) — MLX, mlx-venv, ~45 GB resident
#   - inkling-mac (:8086, Inkling-2-Mini Q4_K_M via `phlegethon serve-openai`) — OFF by default (RDR-017)
#     coder-mac and inkling-mac are mutually exclusive (RDR-017 G2f: they do not fit in memory together); see coder_blocks_inkling.
#   - embed-local (:8081, bge-m3)                      — llama.cpp, via start-embed-server.sh
#   - rerank-local(:8082, bge-reranker-v2-m3)          — llama.cpp, via start-rerank-server.sh
# Local processes (no SSH). Run under launchd (KeepAlive) so it survives logout.
#
# WHY: coder-box (coding) stays on the box ALONE; vision + the 35B (general/reasoning) +
# the small embed/rerank servers live here. This split removed the box co-residency that
# crashed coder-box (081/akf). embed/rerank were added to this keepalive (qwen-…-hvr,
# 2026-06-13) because they have no other holder and silently dropped on every Mac reboot.
# The big MLX models load off the external disk (HF_HOME, the WD_BLACK NVMe) so first start is slow.
set -u
VENV="$HOME/.qwen-coprocessor-stack/mlx-venv"
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"  # …/qwen-coprocessor-stack
export HF_HOME="/Volumes/SanHell/hf-cache"
LOGDIR="$HOME/.qwen-coprocessor-stack/logs"; mkdir -p "$LOGDIR"
# vision-mac serves the pinned snapshot DIRECTORY of mlx-community/Qwen2.5-VL-7B-Instruct-4bit, as coder-mac does,
# gated by VISION_MANIFEST_ID (RDR-016, bead tz3z). VISION_MANIFEST_ID, VISION_SNAPSHOT and VISION_FILE_COUNT change
# together: the count is the files[] of the entry (2 weight shards + tokenizer.json).
VISION_MANIFEST_ID="${VISION_MANIFEST_ID:-qwen2.5-vl-7b-instruct-mlx-4bit@fdcc572e}"
VISION_SNAPSHOT="$HF_HOME/hub/models--mlx-community--Qwen2.5-VL-7B-Instruct-4bit/snapshots/fdcc572e8b05ba9daeaf71be8c9e4267c826ff9b"
VISION_FILE_COUNT=3
# embed-local and rerank-local are gated on the GGUF their start script will load (RDR-016, bead tz3z).
EMBED_MANIFEST_ID="${EMBED_MANIFEST_ID:-bge-m3-gguf-q8_0@2d48f173}"
RERANK_MANIFEST_ID="${RERANK_MANIFEST_ID:-bge-reranker-v2-m3-gguf-q8_0@3093af03}"
# ...and on the llama-server they run (bead 7mks): the manifested release archive, installed by `provenance.py install-runtime` under
# LLAMA_RUNTIMES_DIR. The binary and every dylib beside it are hashed at launch and on adopt. LLAMA_RUNTIME_ID and
# LLAMA_RT_DYLIB_COUNT (the regular *.dylib files of the entry; the non-vacuity assert) change together, and with the default
# id in start-embed-server.sh and start-rerank-server.sh.
LLAMA_RUNTIME_ID="${LLAMA_RUNTIME_ID:-llama.cpp@b12649-macos-arm64}"
LLAMA_RT_DYLIB_COUNT=17
LLAMA_RUNTIMES_DIR="$HOME/.qwen-coprocessor-stack/runtimes"
# reason-mac serves the pinned snapshot DIRECTORY of mlx-community/Qwen3.6-35B-A3B-4bit, gated like vision-mac (bead tz3z).
# REASON_MANIFEST_ID, REASON_SNAPSHOT and REASON_FILE_COUNT change together: 4 weight shards + tokenizer.json.
REASON_MANIFEST_ID="${REASON_MANIFEST_ID:-qwen3.6-35b-a3b-mlx-4bit@38740b84}"
REASON_SNAPSHOT="$HF_HOME/hub/models--mlx-community--Qwen3.6-35B-A3B-4bit/snapshots/38740b847e4cb78f352aba30aa41c76e08e6eb46"
REASON_FILE_COUNT=5
REASON_ENABLED="${REASON_ENABLED:-0}"  # 2026-09-12: reason-mac OFF by default to free ~20 GB of unified memory for large-model work (DeepSeek-V4-Flash trial). REASON_ENABLED=1 restores it; also re-add the reason-mac backend to ~/.qwen-coprocessor-stack/config.json.
REASON_MAX_TOKENS="${REASON_MAX_TOKENS:-4096}"  # generation-length guardrail for reason-mac (mlx_lm.server has no --max-kv-size; --max-tokens bounds generation -> bounds KV growth since operator prompts are small). Override via env.
MIN_FREE_GB="${MIN_FREE_GB:-6}"   # memory backstop: don't (re)spawn a ~4.5G+ MLX model when reclaimable RAM is below this — defers respawn (logs) instead of thrashing disk under pressure (qwen-coprocessor-stack-25s, spec item 4). Override via env.
LOAD_BUDGET="${LOAD_BUDGET:-900}"  # seconds a freshly-spawned MLX server is allowed to load off the slow external disk before we treat a still-down port as stuck and respawn. Generous so a slow-but-progressing cold load is not killed (qwen-coprocessor-stack-hxp). Override via env.
# The address the three MLX servers (vision-mac, reason-mac, coder-mac) bind (bead 3emk). They had no client but this machine
# (every Mac backend in config.json is http://localhost:<port>), and mlx_lm.server / mlx_vlm.server take any request with no
# authentication and load whatever cached model it names, so they listen on loopback by default. MAC_BIND_HOST=0.0.0.0 in the
# plist's environment restores the old reach, for a client on another machine. Only 127.0.0.1, localhost and 0.0.0.0 are
# accepted (mac_bind_check, at start): the keepalive's own probes use http://localhost:<port>, so a server bound to any other
# address would look dead and be reaped and respawned in a loop. The embed and rerank start scripts take the same variable
# (ensure_http hands over the checked value) and refuse any other value themselves (bead wwqt).
MAC_BIND_HOST="${MAC_BIND_HOST:-127.0.0.1}"
# coder-mac (bead 4f81, 2026-10-12): Qwen3-Coder-Next MLX 4-bit, pooled with coder-box. Measured on
# this M4 Max (bead c2m0): 1232/58 tok/s prefill/decode at 8K, 580/42 at 60K, battery 9/9; two
# concurrent 121K sessions peaked at 84 GB wired with no Metal OOM.
# Served from the pinned snapshot DIRECTORY, not the repo id: a repo id follows the cache's
# refs/main, which a later download moves, and the manifest verifies this revision only.
# CODER_MANIFEST_ID, CODER_SNAPSHOT and CODER_FILE_COUNT change together.
CODER_ENABLED="${CODER_MAC_ENABLED:-1}"   # CODER_MAC_ENABLED=0 in the plist's environment removes the slot
CODER_OFF_FILE="$HOME/.qwen-coprocessor-stack/coder-mac.off"  # touch = stop and hold coder-mac down within one tick (frees ~45 GB without a keepalive restart); rm = start it again
CODER_MANIFEST_ID="qwen3-coder-next-mlx-4bit@7b9321ea"
CODER_SNAPSHOT="$HF_HOME/hub/models--mlx-community--Qwen3-Coder-Next-4bit/snapshots/7b9321eabb85ce79625cac3f61ea691e4ea984b5"
CODER_FILE_COUNT=10   # 9 weight shards + tokenizer.json, the files[] of CODER_MANIFEST_ID
CODER_MAX_TOKENS="${CODER_MAX_TOKENS:-16384}"   # a low cap truncates tool calls mid-write (CLAUDE.md eval rule 4)
CODER_MIN_FREE_GB="${CODER_MIN_FREE_GB:-50}"    # MIN_FREE_GB is sized for the 4.5 GB vision model; this one wires ~45 GB
# Liveness of coder-mac's generation thread once it is ready (bead 3emk): a one-token completion every CODER_LIVE_EVERY s, each
# bounded by CODER_LIVE_TIMEOUT s. CODER_LIVE_FAILS_MAX failed probes in a row (at least 3) log an ALERT and notify Sam; that is
# all it does by default (the server is left running). CODER_LIVE_RESTART=1 also sends coder-mac back to the readiness check,
# which restarts it through ensure_mlx's probe-failure streak if it stays silent: a restart rereads 42 GB and ends every session,
# and the CPU test below is not measured on a live generating server, so the restart is opt-in. CODER_LIVE_EVERY=0 turns the
# probe off. A timeout while the server's process used CODER_LIVE_BUSY_CPU_S s of CPU during the probe is a busy server, not
# counted, and ends the streak (failures must be in a row).
CODER_API_URL="http://localhost:8085"
CODER_MODEL_NAME="default_model"   # what mlx_lm.server swaps for its --model; the coder-mac backend's `model` in config.json is this too
CODER_LIVE_EVERY="${CODER_LIVE_EVERY:-300}"
CODER_LIVE_TIMEOUT="${CODER_LIVE_TIMEOUT:-120}"
CODER_LIVE_FAILS_MAX="${CODER_LIVE_FAILS_MAX:-3}"
CODER_LIVE_BUSY_CPU_S="${CODER_LIVE_BUSY_CPU_S:-5}"
CODER_LIVE_RESTART="${CODER_LIVE_RESTART:-0}"
CODER_READY_TIMEOUT=30   # s the readiness completion may take
CODER_LIVE_NEXT=0; CODER_LIVE_FAILS=0; CODER_LIVE_DEAD=0
CODER_PAT='mlx_lm\.server.*--port 8085( |$)'
REASON_PAT='mlx_lm\.server.*--port 8084( |$)'  # port-specific and end-anchored: both are mlx_lm.server, a bare pattern makes each reap the other, and an open-ended one takes a bench on :80850 too
VISION_PAT='mlx_vlm\.server.*--port 8083( |$)'  # same reason: a bare mlx_vlm.server pattern reaped any second mlx_vlm.server (a bench, a trial model) as a vision-mac duplicate
# inkling-mac (RDR-017 P2, bead gj36.3.7): Inkling-2-Mini Q4_K_M served by the self-built phlegethon
# engine (`phlegethon serve-openai`), one engine at a time. OFF by default: INKLING_ENABLED=1 in the plist's
# environment turns it on, and only after INKLING_MANIFEST_ID names a verified phlegethon@<commit12> entry
# in models/MANIFEST.json (the default id matches none, so an enabled slot refuses and logs REFUSING).
# The binary is served from its install copy runtimes/phlegethon-<binsha12>/phlegethon (the hash of the binary,
# not the commit), which INKLING_PAT keys on; an INKLING_BIN override must live in such a directory under
# INKLING_RUNTIMES_DIR too (a phlegethon-<hex> directory anywhere else is not this slot's server and is never reaped).
INKLING_ENABLED="${INKLING_ENABLED:-0}"
INKLING_OFF_FILE="$HOME/.qwen-coprocessor-stack/inkling-mac.off"  # touch = stop and hold inkling-mac down within one tick; rm = start it again
INKLING_EFFORT="${INKLING_EFFORT:-0.9}"
INKLING_MIN_FREE_GB="${INKLING_MIN_FREE_GB:-27}"  # 16.3 weights + 4 parked-context cap + 1.6 prefill scratch + 4 KV at 128K + 0.49 live checkpoints = 26.4, rounded up (gj36.3.1 reviews)
INKLING_MANIFEST_ID="${INKLING_MANIFEST_ID:-phlegethon@unset}"
INKLING_BIN="${INKLING_BIN:-}"   # empty = the install path of INKLING_MANIFEST_ID, derived from the manifest at each gate
INKLING_RUNTIMES_DIR="$HOME/.qwen-coprocessor-stack/runtimes"
INKLING_GGUF_ID="inkling-2-mini-gguf@23c938b0"
INKLING_GGUF="$HF_HOME/provenance/lmstudio-community__Inkling-2-Mini-GGUF/23c938b028945d4b0fa9f71fb603b5cd1a683e71/Inkling-2-Mini-Q4_K_M.gguf"
INKLING_CTX=131072
INKLING_RETRY_FIRST=60    # s to the first retry of a refused adopt gate
INKLING_RETRY_EVERY=300   # s between later retries
INKLING_FIRST_OPEN_S="${INKLING_FIRST_OPEN_S:-90}"   # s after a spawn within which the engine must have the GGUF open (or be listening), else it is treated as a macOS TCC block (RDR-017 close-critique S6); 0 disables the check
INKLING_TCC_BACKOFF_S=3600  # s a binary path that was killed as TCC-blocked is not spawned again (a new path is spawned at once)
INKLING_REGATE_EVERY=3600 # s a pass is reused for its pid; then re-gated. A refusal alerts again after the same time
INKLING_RUNTIMES_RE=$(printf '%s' "$INKLING_RUNTIMES_DIR" | sed 's/[][\.*^$+?(){}|]/\\&/g')   # the runtimes dir as a literal in an ERE (a dot in $HOME must not match any character)
INKLING_PAT="^${INKLING_RUNTIMES_RE}/phlegethon-[0-9a-f]+/phlegethon serve-openai .*--port 8086( |\$)"  # an install dir (hex) directly under the runtimes dir, argv0 first, port 8086 only, end-anchored: spares :80861, :8085, a build tree's or a checkout's binary and a phlegethon-<hex> dir elsewhere (dogv S6, bead 41t3)
INKLING_ENGINE_PAT='^([^ ]*/)?phlegethon( |$)'  # any phlegethon engine process, by executable basename: the one-engine-at-a-time check (inkling_other_engine)
PROBE_FAILS_MAX="${PROBE_FAILS_MAX:-3}"   # failed probes in a row before a server that still holds its port is reaped
PROV="$REPO_ROOT/scripts/ops/provenance/provenance.py"
PROV_MANIFEST="${PROV_MANIFEST:-$REPO_ROOT/models/MANIFEST.json}"   # every slot's gate (coder, vision, reason, embed, rerank, llama runtime, inkling) passes it to provenance.py (a test points it at a temp manifest)
PROV_PY_TIMEOUT_DEFAULT=20
PROV_PY_TIMEOUT="${QWEN_PROV_PY_TIMEOUT:-$PROV_PY_TIMEOUT_DEFAULT}"   # per-$PYTHON wall-clock bound in the inkling gate (bead b1y); 0 or a non-number falls back to the default (inkling_py_timeout)
PYTHON=$(command -v /opt/homebrew/bin/python3 2>/dev/null || command -v python3 2>/dev/null || echo python3)
PROVENANCE_ENFORCE=${QWEN_PROVENANCE_ENFORCE:-1}
VISION_PID=0; REASON_PID=0; CODER_PID=0
VISION_REFUSED=0; REASON_REFUSED=0   # a refusal already logged for this slot; launch_gate clears it on a pass or a bypass
GATE_REFUSAL_CACHE_S="${QWEN_GATE_REFUSAL_CACHE_S:-60}"   # s a refused launch gate is not asked again: each ask runs bounded python, and under a TCC hang that is up to 20 s per slot per tick
ADOPT_RETRY_FIRST=60; ADOPT_RETRY_EVERY=300; ADOPT_REGATE_EVERY=3600   # adopt-time gate cadence, as inkling's (INKLING_RETRY_*, INKLING_REGATE_EVERY)
VISION_MODEL_WARNED=""
GATED_GGUF=""   # the GGUF path the last embed/rerank gate passed; ensure_http hands it to the start script
LLAMA_EXE=""    # the llama-server path the last embed/rerank gate passed, likewise
VISION_DEADLINE=0; REASON_DEADLINE=0; CODER_DEADLINE=0  # epoch when each in-flight load's budget expires (0 = not loading)
CODER_REFUSED=0; PROV_REASON=""
CODER_EXCL_REFUSED=0; CODER_BLOCK_WHY=""   # mutual exclusion with inkling-mac: the coder refusal already logged, and why coder-mac blocks inkling-mac
CODER_READY=0; CODER_STARTS=0; CODER_NEXT_START=0
INKLING_PID=0; INKLING_DEADLINE=0; INKLING_REFUSED=""; INKLING_EXE=""
# Adopt-gate state (bead mfe3, as the box keepalive's adopt-fail, bead 5il): the verdict for the :8086 listener.
INKLING_GATE_PID=0; INKLING_GATE_STATE=""; INKLING_GATE_T=0; INKLING_GATE_RETRY_AT=0; INKLING_GATE_STREAK=0
INKLING_GATE_ALERT=""; INKLING_GATE_ALERT_T=0
INKLING_FOREIGN_PID=0; INKLING_FOREIGN_T=0   # the foreign :8086 listener last alerted about, and when
INKLING_READY=0; INKLING_STARTS=0; INKLING_NEXT_START=0
INKLING_FIRST_OPEN_BY=0; INKLING_SPAWN_EXE=""; INKLING_TCC_EXE=""; INKLING_TCC_T=0; INKLING_OFF_SEEN=0   # TCC watch: the first-open deadline of the last spawn (0 = not armed), the binary it ran, the binary path last killed as TCC-blocked and when
up()  { curl -s --max-time 5 "http://localhost:$1/v1/models" 2>/dev/null | grep -q '"object"'; }
uph() { curl -sf --max-time 5 "http://localhost:$1/health" 2>/dev/null | grep -q 'ok'; }  # llama.cpp embed/rerank expose /health, not a model list
log() { echo "$(date '+%H:%M:%S') $*"; }
kpid(){ [ "${1:-0}" -gt 0 ] 2>/dev/null && kill "$1" 2>/dev/null; }
# A macOS notification Sam sees, at most one per hour per kind. QWEN_KEEPALIVE_NOTIFY=0 mutes it (the same switch as
# keepalive-coprocessor.sh). Never breaks the loop: backgrounded, every failure swallowed. Messages are fixed text.
notify_sam(){
  local kind=$1 msg=$2 last
  [ "${QWEN_KEEPALIVE_NOTIFY:-1}" = 0 ] && return 0
  eval "last=\${NOTIFY_T_$kind:-}"
  if [ -n "$last" ] && [ $((SECONDS - last)) -lt 3600 ]; then return 0; fi
  eval "NOTIFY_T_$kind=\$SECONDS"
  { osascript -e "display notification \"$msg\" with title \"qwen keepalive\"" </dev/null >/dev/null 2>&1 || true; } &
  return 0
}
# Only signal a pid the pidfile still legitimately owns. A pidfile outlives its process, the
# OS recycles the number, and an unvalidated `kill` then lands on a stranger: the rerank
# pidfile held 1464, which by then was a WebKit networking process (jh3).
kpidfile(){
  local f="$1" p
  [ -f "$f" ] || return 0
  p="$(cat "$f" 2>/dev/null)"
  [ "${p:-0}" -gt 0 ] 2>/dev/null || return 0
  case "$(ps -p "$p" -o comm= 2>/dev/null)" in
    *llama-server) kpid "$p" ;;
    *) log "stale pidfile $f (pid $p is not llama-server) — not signalling" ;;
  esac
}
# Hard-reap every process matching a pattern: SIGTERM, wait, then SIGKILL-escalate.
# MLX servers (mlx_vlm.server / mlx_lm.server) IGNORE SIGTERM while loading the 4-bit
# model off the slow external disk, so a lone `kpid` SIGTERM never reaps them — the prior
# instance survives and the respawn loop stacks ~4.3G/cycle until the 128G host is full
# (qwen-coprocessor-stack-25s). reap_pat pkills by pattern (catches reparented/multiple),
# escalating to -9 after a 5s grace. Returns once nothing matches.
reap_pat(){
  local pat="$1" label="$2" i
  pgrep -f "$pat" >/dev/null 2>&1 || return 0
  pkill -f "$pat" 2>/dev/null
  for i in 1 2 3 4 5; do
    sleep 1
    pgrep -f "$pat" >/dev/null 2>&1 || { log "$label reaped (TERM)"; return 0; }
  done
  pkill -9 -f "$pat" 2>/dev/null
  sleep 1
  if pgrep -f "$pat" >/dev/null 2>&1; then
    log "$label: STILL ALIVE after SIGKILL (zombie?) — spawning anyway"
  else
    log "$label reaped (KILL — SIGTERM ignored mid-load)"
  fi
}
# Defensive backstop for duplicate instances (e.g. orphans from a prior keepalive that
# launchd restarted mid-load). Port-aware: keep the PID currently LISTENing on $port (the
# healthy server — never force an unnecessary multi-minute reload of a serving model) and
# SIGKILL the rest. If nothing is serving (the leak case — forensics showed N zombies, none
# bound to 8083), all get reaped and the next up-check respawns a clean singleton.
guard_single(){
  local pat="$1" port="$2" label="$3" pids n keep p
  pids=$(pgrep -f "$pat" 2>/dev/null)
  n=$(printf '%s\n' "$pids" | grep -c .)
  [ "${n:-0}" -gt 1 ] || return 0
  keep=$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null | head -1)
  log "$label: $n instances detected — pruning to singleton (keep=${keep:-none})"
  for p in $pids; do
    [ -n "$keep" ] && [ "$p" = "$keep" ] && continue
    kill -9 "$p" 2>/dev/null
  done
  sleep 1
}
# Reclaimable memory (free + inactive + speculative) in whole GB, via vm_stat. Used by the
# memory backstop to refuse a respawn that would only deepen memory pressure.
free_gb(){
  local ps
  ps=$(sysctl -n hw.pagesize 2>/dev/null || echo 16384)
  vm_stat 2>/dev/null | awk -v ps="$ps" '
    /Pages free/        {gsub(/\./,"",$3); f=$3}
    /Pages inactive/    {gsub(/\./,"",$3); i=$3}
    /Pages speculative/ {gsub(/\./,"",$3); s=$3}
    END { printf "%d", (f+i+s)*ps/1073741824 }'
}
mem_ok(){ [ "$(free_gb)" -ge "${1:-$MIN_FREE_GB}" ] 2>/dev/null; }
# RDR-016 gate for coder-mac, the Mac twin of prov_gate() in keepalive-coprocessor.sh: every weight shard and the tokenizer must be
# a file of CODER_MANIFEST_ID, verified on host mac, at the manifested byte length, and exactly CODER_FILE_COUNT of them must be
# present (the non-vacuity assert: a deleted shard fails no per-file check). Membership + size, no hashing (`provenance.py verify`
# hashes). It is snapshot_prov_ok, so every interpreter call is bounded by py_bounded (bead 8f2i): a TCC-blocked python refuses
# instead of stalling the loop, on the launch path (start_coder, through launch_gate and its refusal cache) and the adopt path alike.
coder_prov_ok(){
  snapshot_prov_ok "$CODER_SNAPSHOT" "$CODER_MANIFEST_ID" "$CODER_FILE_COUNT"
}
# RDR-016 gates for vision-mac, reason-mac, embed-local and rerank-local (bead tz3z), the same shape as coder_prov_ok: membership in
# the slot's manifest entry, verified on host mac, at the manifested byte length (no hashing for a snapshot's multi-GB shards;
# `provenance.py verify` hashes those). A GGUF slot is also hashed: check-path --verify-sha256 with a raised cap (a 635 MB file
# reads in about 0.2 s). Every interpreter call is bounded by py_bounded, so a TCC-blocked python refuses instead of hanging the loop.
# prov_check_file <path> <manifest id> [hash]: sets PROV_REASON on failure; a third argument "hash" adds --verify-sha256.
prov_check_file(){
  local f="$1" id="$2" sz rc
  local -a extra=()
  [ "${3:-}" = hash ] && extra=(--verify-sha256 --verify-max-mib 1024)
  [ -f "$f" ] || { PROV_REASON="missing $f"; return 1; }
  sz=$(wc -c < "$f" | tr -d ' ')
  py_bounded "$PROV" check-path "$f" --manifest "$PROV_MANIFEST" --host mac --id "$id" --size "$sz" ${extra[@]+"${extra[@]}"} \
    >/dev/null 2>"$LOGDIR/slot-prov.err"
  rc=$?
  [ "$rc" -eq 124 ] && { inkling_prov_timeout "check of $(basename "$f")"; return 1; }
  [ "$rc" -eq 0 ] || { PROV_REASON="$(basename "$f"): $(tail -n 1 "$LOGDIR/slot-prov.err" 2>/dev/null)"; return 1; }
}
# snapshot_prov_ok <dir> <manifest id> <file count>: every *.safetensors and tokenizer.json of the snapshot passes
# prov_check_file, and exactly <file count> files were checked (the non-vacuity assert: a deleted shard fails no per-file check).
snapshot_prov_ok(){
  local dir="$1" id="$2" want="$3" f n=0
  PROV_REASON=""
  for f in "$dir"/*.safetensors "$dir/tokenizer.json"; do
    [ -f "$f" ] || { PROV_REASON="missing $f"; return 1; }
    prov_check_file "$f" "$id" || return 1
    n=$((n+1))
  done
  [ "$n" -eq "$want" ] || { PROV_REASON="$n of $want manifested files present in $dir"; return 1; }
}
# snapshot_refs_ok <snapshot dir>: a request that names the repo id loads the cache's refs/main, not the pinned snapshot, so
# refs/main must be the pinned sha (the snapshot directory's name). An absent refs/main passes: offline, the repo id then
# resolves to nothing. mlx_vlm.server and mlx_lm.server load whatever model a request names.
snapshot_refs_ok(){
  local dir="$1" sha repo main
  sha=$(basename "$dir"); repo=$(dirname "$(dirname "$dir")")
  [ -f "$repo/refs/main" ] || return 0
  main=$(tr -d ' \n\r' < "$repo/refs/main")
  [ "$main" = "$sha" ] || { PROV_REASON="refs/main of $(basename "$repo") is ${main:-empty}, not the pinned $sha: a request naming the repo id would load it"; return 1; }
}
vision_prov_ok(){
  snapshot_prov_ok "$VISION_SNAPSHOT" "$VISION_MANIFEST_ID" "$VISION_FILE_COUNT" && snapshot_refs_ok "$VISION_SNAPSHOT"
}
reason_prov_ok(){
  snapshot_prov_ok "$REASON_SNAPSHOT" "$REASON_MANIFEST_ID" "$REASON_FILE_COUNT" && snapshot_refs_ok "$REASON_SNAPSHOT"
}
# gguf_path <file variable name> <default file name>: the path start-embed-server.sh / start-rerank-server.sh will load,
# resolved as they do: they source $REPO_ROOT/.env (set -a) before reading MODELS_DIR and EMBED_FILE / RERANK_FILE, so
# this does too, in a subshell. Then $MODELS_DIR (default ~/.qwen-coprocessor-stack/models), else the repo's models/ when
# the file is only there. An .env that does not source cleanly prints nothing and the caller refuses.
gguf_path(){
  (
    set -a
    # shellcheck disable=SC1091
    if [ -f "$REPO_ROOT/.env" ]; then . "$REPO_ROOT/.env" || exit 1; fi
    set +a
    name="${!1:-$2}"
    p="${MODELS_DIR:-$HOME/.qwen-coprocessor-stack/models}/$name"
    [ -f "$p" ] || { [ -f "$REPO_ROOT/models/$name" ] && p="$REPO_ROOT/models/$name"; }
    printf '%s' "$p"
  ) 2>/dev/null
}
# gguf_prov_ok <file variable> <default name> <manifest id>: sets GATED_GGUF to the checked path on a pass.
gguf_prov_ok(){
  local p
  PROV_REASON=""; GATED_GGUF=""
  p=$(gguf_path "$1" "$2")
  [ -n "$p" ] || { PROV_REASON="cannot resolve the path of $2: $REPO_ROOT/.env does not source cleanly"; return 1; }
  prov_check_file "$p" "$3" hash || return 1
  GATED_GGUF="$p"
}
# llama_resolve_exe: sets LLAMA_EXE to the llama-server the start scripts will run, resolved as they do: they source
# $REPO_ROOT/.env (set -a) first, then LLAMA_BIN, else LLAMA_DIR/build/bin/llama-server (a source build), else the installed
# release archive, whose path provenance.py (runtime-path) names. The default is the only manifested one: a build tree or another
# path is refused by the check-path below ("not manifested"). A path with a timeout or an .env that does not source refuses too.
llama_resolve_exe(){
  local out rc
  out=$(
    set -a
    # shellcheck disable=SC1091
    if [ -f "$REPO_ROOT/.env" ]; then . "$REPO_ROOT/.env" || exit 1; fi
    set +a
    if [ -n "${LLAMA_BIN:-}" ]; then printf '%s' "$LLAMA_BIN"
    elif [ -n "${LLAMA_DIR:-}" ]; then printf '%s' "$LLAMA_DIR/build/bin/llama-server"
    else py_bounded "$PROV" runtime-path --manifest "$PROV_MANIFEST" --id "$LLAMA_RUNTIME_ID" --runtimes-dir "$LLAMA_RUNTIMES_DIR" \
           2>"$LOGDIR/llama-runtime-prov.err"
    fi
  ) 2>/dev/null
  rc=$?
  if [ "$rc" -eq 124 ]; then inkling_prov_timeout "runtime-path lookup"; return 1; fi
  if [ "$rc" -ne 0 ] || [ -z "$out" ]; then
    PROV_REASON="no llama-server path for $LLAMA_RUNTIME_ID: $(tail -n 1 "$LOGDIR/llama-runtime-prov.err" 2>/dev/null) (or $REPO_ROOT/.env does not source cleanly)"
    return 1
  fi
  LLAMA_EXE="$out"
}
# llama_runtime_check: the body of llama_prov_ok. llama-server and every *.dylib in its directory (the rpath is @loader_path, and
# ggml loads its backends from there) must be files of LLAMA_RUNTIME_ID at their manifested sha256. A versioned-dylib symlink
# must be a bare name that resolves, in the same directory, to a regular *.dylib, which is then checked as itself. A *.so, a
# dylib the entry does not list, a wrong hash, or a count other than LLAMA_RT_DYLIB_COUNT refuses.
llama_runtime_check(){
  local dir f r t hops n=0
  llama_resolve_exe || return 1
  [ -f "$LLAMA_EXE" ] || { PROV_REASON="missing $LLAMA_EXE (install it: provenance.py install-runtime --id $LLAMA_RUNTIME_ID)"; return 1; }
  dir=$(dirname "$LLAMA_EXE")
  prov_check_file "$LLAMA_EXE" "$LLAMA_RUNTIME_ID" hash || return 1
  for f in "$dir"/*.dylib "$dir"/*.so; do
    [ -e "$f" ] || [ -L "$f" ] || continue
    case "$f" in *.so) PROV_REASON="unexpected $f beside llama-server: a backend library the manifest does not list"; return 1 ;; esac
    if [ -L "$f" ]; then
      r="$f"; hops=0
      while [ -L "$r" ] && [ "$hops" -lt 8 ]; do
        t=$(readlink "$r")
        case "$t" in ""|*/*|*[!A-Za-z0-9._-]*) PROV_REASON="$r is a symlink to '$t', not a file name in $dir"; return 1 ;; esac
        case "$t" in *.dylib) ;; *) PROV_REASON="$r is a symlink to $t, which is not a dylib"; return 1 ;; esac
        r="$dir/$t"; hops=$((hops+1))
      done
      { [ -f "$r" ] && [ ! -L "$r" ]; } || { PROV_REASON="symlink $f does not resolve to a regular file in $dir"; return 1; }
      continue
    fi
    prov_check_file "$f" "$LLAMA_RUNTIME_ID" hash || return 1
    n=$((n+1))
  done
  [ "$n" -eq "$LLAMA_RT_DYLIB_COUNT" ] || { PROV_REASON="$n of $LLAMA_RT_DYLIB_COUNT manifested dylibs present in $dir"; return 1; }
}
# llama_prov_ok: sets LLAMA_EXE to the checked path on a pass and clears it on a refusal.
llama_prov_ok(){
  PROV_REASON=""; LLAMA_EXE=""
  llama_runtime_check || { LLAMA_EXE=""; return 1; }
}
# llama_exe_adopt_ok <port>: the server listening there is running LLAMA_EXE (the path llama_prov_ok just passed), and that
# file, and every dylib beside it, has not changed since the process started (inkling_stale_ok). Nothing listening passes: adopt_gate has nothing to judge.
llama_exe_adopt_ok(){
  local pid cmd argv0 f
  pid=$(lsof -tiTCP:"$1" -sTCP:LISTEN 2>/dev/null | head -1)
  [ -n "$pid" ] || return 0
  cmd=$(ps -o command= -p "$pid" 2>/dev/null)
  [ -n "$cmd" ] || { PROV_REASON="cannot read the command line of pid $pid"; return 1; }
  argv0=${cmd%% *}
  [ -n "$LLAMA_EXE" ] && [ "$(inkling_realpath "$argv0")" = "$(inkling_realpath "$LLAMA_EXE")" ] \
    || { PROV_REASON="pid $pid runs $argv0, not the gated $LLAMA_EXE"; return 1; }
  inkling_stale_ok "$pid" "$LLAMA_EXE" || return 1
  # the server maps its dylibs at start as it does the binary: one rewritten since then is not the image that was hashed
  for f in "$(dirname "$LLAMA_EXE")"/*.dylib; do
    [ -f "$f" ] && [ ! -L "$f" ] || continue
    inkling_stale_ok "$pid" "$f" || return 1
  done
}
embed_prov_ok(){
  GATED_GGUF=""
  llama_prov_ok && gguf_prov_ok EMBED_FILE bge-m3-Q8_0.gguf "$EMBED_MANIFEST_ID"
}
rerank_prov_ok(){
  GATED_GGUF=""
  llama_prov_ok && gguf_prov_ok RERANK_FILE bge-reranker-v2-m3-Q8_0.gguf "$RERANK_MANIFEST_ID"
}
# the gates of a server that is already running: the launch gate, and the server must be running the gated llama-server
embed_adopt_ok(){
  embed_prov_ok && llama_exe_adopt_ok 8081
}
rerank_adopt_ok(){
  rerank_prov_ok && llama_exe_adopt_ok 8082
}
# launch_gate <label> <gate fn> <refused-flag var>: 0 = go ahead (the gate passed, or QWEN_PROVENANCE_ENFORCE=0 bypassed it,
# logged); 1 = refused, one REFUSING line per streak. The same forms and behaviour as start_coder's gate. A refusal is
# remembered for GATE_REFUSAL_CACHE_S: within that time the gate is not run again (it runs bounded python per file, up to
# 20 s each under a TCC hang, and an unfixed manifest or file stays unfixed for minutes). The bypass is never cached.
launch_gate(){
  local label="$1" gate="$2" refvar="$3" retryvar="${3}_RETRY_AT"
  if [ "$PROVENANCE_ENFORCE" != 0 ] && [ "${!refvar:-0}" -eq 1 ] && [ "$SECONDS" -lt "${!retryvar:-0}" ]; then return 1; fi
  if "$gate"; then printf -v "$refvar" '%s' 0; return 0; fi
  if [ "$PROVENANCE_ENFORCE" = 0 ]; then
    log "PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): $PROV_REASON — launching $label anyway"
    printf -v "$refvar" '%s' 0; GATED_GGUF=""; LLAMA_EXE=""; return 0
  fi
  [ "${!refvar:-0}" -eq 0 ] && log "REFUSING to launch $label — $PROV_REASON (fix the manifest: /qwen-stack:provenance; or QWEN_PROVENANCE_ENFORCE=0 to bypass, logged)"
  printf -v "$refvar" '%s' 1; printf -v "$retryvar" '%s' $((SECONDS + GATE_REFUSAL_CACHE_S))
  return 1
}
# adopt_gate <label> <port> <gate fn>: the gate for a server that is already running (adopted at keepalive start, or
# started by something else, or by an earlier launch). A refusal NEVER stops the server: it logs
# `ALERT <label> adopt gate: ...` once per cause (again after ADOPT_REGATE_EVERY), retries after ADOPT_RETRY_FIRST s and
# then every ADOPT_RETRY_EVERY s. A pass is reused for its listener pid for ADOPT_REGATE_EVERY, a new pid is gated at once.
# QWEN_PROVENANCE_ENFORCE=0 logs the bypass once and goes on. The same policy as the box keepalive's adopt-time gate.
adopt_gate(){
  local label="$1" port="$2" gate="$3" pid v key delay
  v=${label//[^A-Za-z0-9]/_}
  pid=$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null | head -1)
  if [ -z "$pid" ]; then printf -v "AG_PID_$v" '%s' 0; printf -v "AG_STATE_$v" '%s' ""; printf -v "AG_STREAK_$v" '%s' 0; return 0; fi
  local pidv="AG_PID_$v" statev="AG_STATE_$v" atv="AG_AT_$v" retryv="AG_RETRY_$v" streakv="AG_STREAK_$v" alertv="AG_ALERT_$v" alertatv="AG_ALERT_AT_$v"
  if [ "${!pidv:-0}" = "$pid" ]; then
    case "${!statev:-}" in
      pass) [ $((SECONDS - ${!atv:-0})) -lt "$ADOPT_REGATE_EVERY" ] && return 0 ;;
      refused) [ "$SECONDS" -lt "${!retryv:-0}" ] && return 1 ;;
    esac
  else
    printf -v "$streakv" '%s' 0
  fi
  if "$gate"; then
    [ -n "${!alertv:-}" ] && log "$label adopt gate now passes (pid $pid)"
    printf -v "$pidv" '%s' "$pid"; printf -v "$statev" '%s' pass; printf -v "$atv" '%s' "$SECONDS"; printf -v "$alertv" '%s' ""
    return 0
  fi
  key=$(printf '%s' "$PROV_REASON" | sed -E 's/[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:,]+ //g')
  printf -v "$pidv" '%s' "$pid"
  if [ "$PROVENANCE_ENFORCE" = 0 ]; then
    [ "${!alertv:-}" = "$key" ] || log "PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): adopted $label not verified — $PROV_REASON"
    printf -v "$statev" '%s' pass; printf -v "$atv" '%s' "$SECONDS"; printf -v "$alertv" '%s' "$key"
    return 0
  fi
  printf -v "$streakv" '%s' $(( ${!streakv:-0} + 1 ))
  if [ "${!streakv}" -le 1 ]; then delay=$ADOPT_RETRY_FIRST; else delay=$ADOPT_RETRY_EVERY; fi
  printf -v "$statev" '%s' refused; printf -v "$retryv" '%s' $((SECONDS + delay))
  if [ "${!alertv:-}" != "$key" ] || [ $((SECONDS - ${!alertatv:-0})) -ge "$ADOPT_REGATE_EVERY" ]; then
    log "ALERT $label adopt gate: $PROV_REASON — server pid $pid left running, not stopped; retry in ${delay}s"
    printf -v "$alertatv" '%s' "$SECONDS"
  fi
  printf -v "$alertv" '%s' "$key"
  return 1
}
# vision_model_watch: mlx_vlm.server loads whatever model a request names and /health reports it as loaded_model. A request
# that names the repo id (the backend's `model` in config.json) replaces the pinned snapshot with refs/main, past the gate.
# WARN once per model, never stops the server; the line clears when the snapshot is loaded again.
vision_model_watch(){
  local m
  m=$(curl -s --max-time 5 "http://localhost:8083/health" 2>/dev/null | sed -n 's/.*"loaded_model": *"\([^"]*\)".*/\1/p')
  if [ -z "$m" ] || [ "$m" = "$VISION_SNAPSHOT" ]; then VISION_MODEL_WARNED=""; return 0; fi
  [ "$VISION_MODEL_WARNED" = "$m" ] || log "WARN vision-mac is serving $m, not the pinned snapshot $VISION_SNAPSHOT: a request named another model (the vision-mac backend's \`model\` in config.json must be the snapshot path); the server is left running"
  VISION_MODEL_WARNED="$m"
}
# coder-mac readiness. mlx_lm.server answers /v1/models within seconds of spawn, while its
# generation thread is still loading 42 GB; if that load raises, the thread dies and the HTTP
# side keeps answering forever. So until the first success after a spawn the probe also
# needs a one-token completion. After that the per-tick probe is /v1/models only, which costs the server nothing every 20 s.
# A generation thread that dies after readiness is caught by coder_live_watch instead, on a slow cadence with a generous
# bound. (mlx_lm 0.31.3 batches requests for the same model, so a completion is normally served beside an in-flight one; the
# bound and the CPU test still cover a server that is busy enough, or old enough, to queue it.)
# coder_completion_ok <max seconds>: a one-token completion succeeds. The model name is the one the backend uses.
coder_completion_ok(){
  curl -sf --max-time "$1" "$CODER_API_URL/v1/chat/completions" -H 'Content-Type: application/json' \
    -d "{\"model\":\"$CODER_MODEL_NAME\",\"messages\":[{\"role\":\"user\",\"content\":\"ok\"}],\"max_tokens\":1}" 2>/dev/null \
    | grep -q '"choices"'
}
# live_num <value> <default> <minimum>: the value when it is a whole number >= minimum, else the default.
live_num(){
  case "$1" in ''|*[!0-9]*) echo "$2" ;; *) if [ "$1" -ge "$3" ]; then echo "$1"; else echo "$2"; fi ;; esac
}
# coder_cpu_s: whole seconds of CPU time the server listening on :8085 has used (ps cputime, [h:]mm:ss.cc), or nothing
# when there is no listener or the value does not parse.
coder_cpu_s(){
  local pid t
  pid=$(lsof -tiTCP:8085 -sTCP:LISTEN 2>/dev/null | head -1)
  [ -n "$pid" ] || return 0
  t=$(ps -o cputime= -p "$pid" 2>/dev/null | tr -d ' ')
  printf '%s' "$t" | grep -Eq '^[0-9]+(:[0-9]+){1,2}(\.[0-9]+)?$' || return 0
  printf '%s' "$t" | awk -F: '{ s = 0; for (i = 1; i <= NF; i++) s = s * 60 + $i; printf "%d", s }'
}
# coder_cpu_busy <cpu before> <cpu after>: 0 when both readings exist and the server used CODER_LIVE_BUSY_CPU_S s or more
# between them (it is generating, so a probe that timed out was queued, not answered by a dead thread). No reading: not busy.
coder_cpu_busy(){
  local busy
  busy=$(live_num "$CODER_LIVE_BUSY_CPU_S" 5 1)
  [ -n "$1" ] && [ -n "$2" ] && [ $(($2 - $1)) -ge "$busy" ]
}
# coder_live_watch: one tick of the liveness check; 0 = nothing to act on, 1 = coder-mac is declared dead and (only with
# CODER_LIVE_RESTART=1) handed back to the readiness check. At most one completion per CODER_LIVE_EVERY s. A timeout that
# coincides with CPU use by the server is not counted and ends the streak; with no CPU reading it is counted (the bound and
# the threshold are the guard). Past CODER_LIVE_FAILS_MAX failures in a row the alert is logged once and Sam is notified;
# with CODER_LIVE_RESTART=1 CODER_READY also goes back to 0: coder_up then needs the readiness completion on every tick, a
# recovered server passes it, and one that stays silent is restarted by ensure_mlx's probe-failure streak. Without it
# the server is left alone and the probe goes on at its cadence.
coder_live_watch(){
  local every timeout max c0 c1
  every=$(live_num "$CODER_LIVE_EVERY" 300 0)
  [ "$every" -gt 0 ] || return 0
  [ "$SECONDS" -ge "$CODER_LIVE_NEXT" ] || return 0
  timeout=$(live_num "$CODER_LIVE_TIMEOUT" 120 1)
  max=$(live_num "$CODER_LIVE_FAILS_MAX" 3 3)
  CODER_LIVE_NEXT=$((SECONDS + every))
  c0=$(coder_cpu_s)
  if coder_completion_ok "$timeout"; then
    [ "$CODER_LIVE_FAILS" -eq 0 ] || log "coder-mac liveness probe answers again after $CODER_LIVE_FAILS failed"
    CODER_LIVE_FAILS=0
    return 0
  fi
  c1=$(coder_cpu_s)
  if coder_cpu_busy "$c0" "$c1"; then
    log "coder-mac liveness probe got no answer in ${timeout}s, but the server used $((c1 - c0))s of CPU meanwhile: busy, not counted"
    CODER_LIVE_FAILS=0
    return 0
  fi
  CODER_LIVE_FAILS=$((CODER_LIVE_FAILS + 1))
  log "coder-mac liveness probe failed ($CODER_LIVE_FAILS/$max): no completion in ${timeout}s while /v1/models answers"
  [ "$CODER_LIVE_FAILS" -ge "$max" ] || return 0
  if [ "$CODER_LIVE_RESTART" = 1 ]; then
    log "ALERT coder-mac: the generation thread looks dead ($CODER_LIVE_FAILS probes in a row); checking readiness each tick, restarting if it stays silent (CODER_LIVE_RESTART=1)"
    notify_sam coder_dead "coder-mac stopped answering completions (its /v1/models still answers); the keepalive restarts it unless it answers again"
    CODER_READY=0; CODER_LIVE_FAILS=0; CODER_LIVE_DEAD=1
    return 1
  fi
  [ "$CODER_LIVE_FAILS" -eq "$max" ] || return 0   # the alert once per streak; the failure lines go on
  log "ALERT coder-mac: the generation thread looks dead ($CODER_LIVE_FAILS probes in a row); the server is left running, not restarted (CODER_LIVE_RESTART=1 would restart it)"
  notify_sam coder_dead "coder-mac stopped answering completions (its /v1/models still answers); it is NOT being restarted, see the keepalive log"
  return 0
}
# coder_declared_dead: coder_live_watch declared the generation thread dead (CODER_LIVE_RESTART=1) and no readiness completion has passed since.
coder_declared_dead(){
  [ "${CODER_LIVE_DEAD:-0}" = 1 ]
}
coder_up(){
  local c0 c1
  up 8085 || return 1
  if [ "$CODER_READY" = 1 ]; then coder_live_watch; return; fi
  c0=$(coder_cpu_s)
  if ! coder_completion_ok "$CODER_READY_TIMEOUT"; then
    # After coder_live_watch declared the server dead, the readiness completions are what ensure_mlx counts toward the reap, so
    # the same busy test applies: a server that used CPU during the probe is generating, and is not failed. A fresh spawn
    # (CODER_LIVE_DEAD=0) is loading, which uses CPU too, and the load deadline protects it instead.
    c1=$(coder_cpu_s)
    if [ "${CODER_LIVE_DEAD:-0}" = 1 ] && coder_cpu_busy "$c0" "$c1"; then
      log "coder-mac readiness probe got no answer in ${CODER_READY_TIMEOUT}s, but the server used $((c1 - c0))s of CPU meanwhile: busy, not counted"
      return 0
    fi
    return 1
  fi
  CODER_READY=1; CODER_STARTS=0; CODER_NEXT_START=0; CODER_LIVE_FAILS=0; CODER_LIVE_DEAD=0
  CODER_LIVE_NEXT=$((SECONDS + $(live_num "$CODER_LIVE_EVERY" 300 0)))
}
# ensure_mlx <port> <label> <pidvar> <deadlinevar> <startfn> [min_free_gb] [probefn] [declared-dead fn]
# Non-blocking health gate (qwen-coprocessor-stack-hxp). Each MLX server loads its weights
# off the slow external disk; the old design blocked the loop in a synchronous 600s `waitup`
# inside start_vision, so reason-mac (and embed/rerank) could not start until vision finished
# or timed out. Here the start fns spawn-and-return, recording a load deadline; the loop polls
# `up` each tick without blocking, so vision and reason load concurrently. The deadline gate is
# what now prevents the respawn-while-loading leak the old synchronous waitup prevented for free:
#   - up -> healthy: clear the deadline (log the UP transition once).
#   - down + process alive + within deadline -> still loading: do NOT respawn.
#   - down + process dead (crashed) OR past deadline (stuck) -> (re)spawn, subject to mem_ok.
# NOTE: this gate is the steady-state protection. guard_single (loop top) may legitimately
# SIGKILL an in-flight load when duplicates exist with no listener — that leaves <pidvar> on a
# dead pid, so the next tick respawns immediately (correct: no live instance to protect). Single
# instance is still guaranteed by reap_pat inside startfn. <pidvar>/<dlvar> must name globals
# (VISION_*/REASON_*); pid/dl/now below are tick-scoped snapshots, and startfn updates the
# globals for the next tick.
ensure_mlx() {
  local port="$1" label="$2" pidvar="$3" dlvar="$4" startfn="$5" minfree="${6:-$MIN_FREE_GB}" probe="${7:-up}" dead="${8:-}" pid dl now
  local failvar="${pidvar%_PID}_PROBE_FAILS" fails deferflag own
  if "$probe" "$port"; then
    if [ "${!dlvar:-0}" -ne 0 ]; then log "$label UP (:$port)"; printf -v "$dlvar" '%s' 0; fi
    printf -v "$failvar" '%s' 0
    printf -v "DEFER_LOGGED_${label//[^A-Za-z0-9]/_}" '%s' 0
    return 0
  fi
  pid="${!pidvar:-0}"; dl="${!dlvar:-0}"; now=$(date +%s)
  if [ "$pid" -gt 0 ] 2>/dev/null && kill -0 "$pid" 2>/dev/null && [ "$now" -lt "$dl" ]; then
    return 0   # in-flight load within budget — leave it alone (no respawn = no leak/thrash)
  fi
  # A server that still holds its port gets PROBE_FAILS_MAX failed probes in a row before it
  # is reaped. One missed 5 s probe (wake from sleep, a memory stall) used to fall straight
  # through to the start fn, which kills the server and whatever sessions it was serving.
  own=0
  if lsof -tiTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
    # A held port alone is not a reason to skip the memory floor: a busy, healthy server misses its 5 s probe too, and its
    # reap then needs the floor to hold. Only a slot that has declared its server dead (its optional 8th argument: coder-mac
    # in CODER_LIVE_RESTART mode) skips it.
    if [ -n "$dead" ] && "$dead"; then own=1; fi
    fails=$(( ${!failvar:-0} + 1 )); printf -v "$failvar" '%s' "$fails"
    if [ "$fails" -lt "$PROBE_FAILS_MAX" ]; then
      log "$label probe failed ($fails/$PROBE_FAILS_MAX) with :$port still held — not respawning yet"
      return 0
    fi
  fi
  # A recorded pid that is still alive with a load deadline that has run out (a load stuck past its budget; the deadline is
  # cleared once the server is up, so a healthy server never matches) is the server the start fn is about to reap, too.
  { [ "$pid" -gt 0 ] 2>/dev/null && [ "$dl" -gt 0 ] 2>/dev/null && kill -0 "$pid" 2>/dev/null; } && own=1
  printf -v "$failvar" '%s' 0
  # The deferral line is logged once per streak of deferrals (it used to repeat every tick for as long as memory
  # stayed short, which buried the exclusion refusals of bead mnz4); a respawn or the server coming up re-arms it.
  deferflag="DEFER_LOGGED_${label//[^A-Za-z0-9]/_}"
  # The memory floor is for a respawn that adds a model. When the slot has declared its server dead, or a load is stuck past
  # its budget, the start fn reaps that server first and gives its memory back, so the floor must not count it against its own
  # replacement: a hung coder keeps ~45 GB resident, and with the floor at 50 GB it would defer its restart forever.
  if [ "$own" = 1 ] || mem_ok "$minfree"; then printf -v "$deferflag" '%s' 0; "$startfn"; else
    [ "${!deferflag:-0}" = 1 ] || log "$label down; reclaimable RAM < ${minfree}G — deferring respawn (memory backstop)"
    printf -v "$deferflag" '%s' 1
  fi
}
start_vision() {
  # The gate comes before the reap: a refusal leaves whatever is running alone. A refusal arms no load deadline, so the
  # next tick asks again.
  launch_gate vision-mac vision_prov_ok VISION_REFUSED || return 0
  log "starting vision-mac (:8083, $VISION_MANIFEST_ID)"
  reap_pat "$VISION_PAT" vision-mac   # SIGKILL-escalating; SIGTERM alone is ignored mid-load
  # Serve the pinned snapshot, offline. mlx_vlm.server loads whatever model a request names (it has no default_model):
  # online, a repo id follows refs/main and may download; offline, a name that is not cached is an error. A request that
  # names the repo id still loads the cached refs/main snapshot in place of this one, so the vision-mac backend's `model`
  # in config.json should be the snapshot path.
  HF_HUB_OFFLINE=1 "$VENV/bin/mlx_vlm.server" --model "$VISION_SNAPSHOT" --host "$MAC_BIND_HOST" --port 8083 \
    > "$LOGDIR/vision-mac.log" 2>&1 & VISION_PID=$!
  VISION_DEADLINE=$(( $(date +%s) + LOAD_BUDGET ))   # non-blocking: loop polls `up` instead of waiting here
  log "vision-mac spawned (pid $VISION_PID); load budget ${LOAD_BUDGET}s"
}
start_reason() {
  # --max-tokens guardrail: cap generation length so a runaway on this verbose
  # thinking model can't balloon unified memory and pressure vision-mac (the
  # co-residency we engineered away). mlx_lm.server has no --max-kv-size; capping
  # generation bounds KV growth because operator prompts are small. 64K is far
  # above any real answer; the model's native window is 256K (we don't need it).
  # Gated before the reap, as vision-mac: a refusal leaves whatever is running alone. Serves the pinned snapshot, offline.
  launch_gate reason-mac reason_prov_ok REASON_REFUSED || return 0
  log "starting reason-mac (:8084, $REASON_MANIFEST_ID, max-tokens $REASON_MAX_TOKENS)"
  reap_pat "$REASON_PAT" reason-mac   # same SIGKILL-escalating reap (SIGTERM ignored mid-load)
  HF_HUB_OFFLINE=1 "$VENV/bin/mlx_lm.server" --model "$REASON_SNAPSHOT" --host "$MAC_BIND_HOST" --port 8084 \
    --max-tokens "$REASON_MAX_TOKENS" \
    > "$LOGDIR/reason-mac.log" 2>&1 & REASON_PID=$!
  REASON_DEADLINE=$(( $(date +%s) + LOAD_BUDGET ))   # non-blocking: not gated behind vision's load (hxp)
  log "reason-mac spawned (pid $REASON_PID); load budget ${LOAD_BUDGET}s"
}
# Mutual exclusion of coder-mac and inkling-mac (bead mnz4, RDR-017 G2f). With coder-mac loaded beside inkling
# the machine read free_gb 49 while swap was 24.3 of 25.6 GB, so the free-memory backstop (mem_ok) cannot be what
# defers the second model. Hard rules instead, with one REFUSING line per state change; neither slot ever stops the
# other's server:
#   - coder-mac's server is up: inkling-mac is refused (spawn, adopt; the tick leaves both alone), always.
#   - inkling-mac's server is up: coder-mac is refused (start_coder), always.
#   - neither is up: inkling-mac is refused while coder-mac's slot is enabled and coder-mac.off is absent (the coder
#     starts on its tick and takes the memory); it may start when the slot is disabled or held off.
#   - an inkling server that is already running stays managed even when the coder slot is enabled and its server is
#     down: if it wedges it is restarted in place. If it crashes instead, nothing of it is left to protect, the slot
#     clause refuses a new one, and coder-mac starts on the next tick.
# "Up" is a process matching the slot's own pattern (loading counts) or a listener on its port; a remembered pid is
# not used, since a dead server's pid can be reused. With inkling-mac disabled (the default) none of this runs.
coder_server_up(){
  pgrep -f "$CODER_PAT" >/dev/null 2>&1 && return 0
  lsof -tiTCP:8085 -sTCP:LISTEN >/dev/null 2>&1
}
inkling_server_up(){
  [ "$INKLING_ENABLED" = 1 ] || return 1
  pgrep -f "$INKLING_PAT" >/dev/null 2>&1 && return 0
  lsof -tiTCP:8086 -sTCP:LISTEN >/dev/null 2>&1
}
start_coder() {
  if inkling_server_up; then
    [ "$CODER_EXCL_REFUSED" -eq 0 ] && log "REFUSING to launch coder-mac — inkling-mac is serving (a server on :8086); the two do not fit in memory together (RDR-017 G2f). inkling-mac is not stopped: touch $INKLING_OFF_FILE to give the memory back"
    CODER_EXCL_REFUSED=1; return 0
  fi
  CODER_EXCL_REFUSED=0
  # The gate comes before the reap: a refusal leaves whatever is running alone. launch_gate logs one REFUSING line per streak,
  # remembers a refusal for GATE_REFUSAL_CACHE_S, and logs the QWEN_PROVENANCE_ENFORCE=0 bypass (bead 8f2i).
  launch_gate coder-mac coder_prov_ok CODER_REFUSED || return 0
  # Spawn backoff, 20 s doubling to 10 min: a coder that dies at load must not reread 42 GB
  # every tick. coder_up clears it on the first good completion.
  [ "$(date +%s)" -lt "$CODER_NEXT_START" ] && return 0
  CODER_STARTS=$((CODER_STARTS + 1))
  CODER_NEXT_START=$(( $(date +%s) + 20 * (2 ** (CODER_STARTS > 6 ? 5 : CODER_STARTS - 1)) ))
  CODER_READY=0; CODER_LIVE_DEAD=0
  log "starting coder-mac (:8085, $CODER_MANIFEST_ID, max-tokens $CODER_MAX_TOKENS)"
  reap_pat "$CODER_PAT" coder-mac
  # HF_HUB_OFFLINE: mlx_lm.server loads whatever model a request names. Offline, a name that
  # is not already in the cache is a 404 instead of an unmanifested download (RDR-016). A
  # name that IS in the cache still loads and replaces the coder; the gate does not cover that.
  # Sampling is the model's intended one; temperature 0 loops agentic runs (CLAUDE.md eval rule 3).
  HF_HUB_OFFLINE=1 "$VENV/bin/mlx_lm.server" --model "$CODER_SNAPSHOT" --host "$MAC_BIND_HOST" --port 8085 \
    --temp 0.7 --top-p 0.8 --max-tokens "$CODER_MAX_TOKENS" \
    >> "$LOGDIR/coder-mac.log" 2>&1 & CODER_PID=$!   # append: a load crash's traceback must survive the respawn
  CODER_DEADLINE=$(( $(date +%s) + LOAD_BUDGET ))
  log "coder-mac spawned (pid $CODER_PID); load budget ${LOAD_BUDGET}s"
}
# inkling-mac. Same shape as coder-mac, plus: a hash check on the binary, one engine at a time, and a
# wall-clock bound on every interpreter call (bead b1y: a TCC-blocked python otherwise hangs the whole loop).
# /usr/bin/perl's alarm survives the exec; `timeout` is Homebrew coreutils and is not on launchd's PATH.
# inkling_py_timeout: the effective bound in seconds. A QWEN_PROV_PY_TIMEOUT of 0 or a non-number would
# make perl's alarm 0 (no bound at all), so it falls back to the default.
inkling_py_timeout(){
  case "$PROV_PY_TIMEOUT" in
    ''|*[!0-9]*) echo "$PROV_PY_TIMEOUT_DEFAULT" ;;
    *) if [ "$PROV_PY_TIMEOUT" -gt 0 ]; then echo "$PROV_PY_TIMEOUT"; else echo "$PROV_PY_TIMEOUT_DEFAULT"; fi ;;
  esac
}
# py_bounded: "$PYTHON" "$@" bounded by inkling_py_timeout s; python's own status, or 124.
py_bounded(){
  local rc
  /usr/bin/perl -e 'alarm shift; exec @ARGV; exit 127' "$(inkling_py_timeout)" "$PYTHON" "$@"
  rc=$?
  [ "$rc" -eq 142 ] && rc=124
  return "$rc"
}
# inkling_prov_timeout: $1 = step name; sets PROV_REASON.
inkling_prov_timeout(){
  PROV_REASON="$1 timed out after $(inkling_py_timeout)s — $PYTHON is probably blocked by macOS TCC (grant Full Disk Access to Homebrew's Python.app; see CLAUDE.md Mac/MLX TCC note)"
}
# Sets INKLING_EXE: INKLING_BIN, or the install path of INKLING_MANIFEST_ID, which is
# runtimes/phlegethon-<first 12 hex of the binary's sha256>/phlegethon. The formula lives in provenance.py only
# (install-path, which uses self_built_install_dir_name); this asks it, under the same bound as the gate (bead zteb).
inkling_resolve_bin(){
  local out rc
  INKLING_EXE="$INKLING_BIN"
  [ -n "$INKLING_EXE" ] && return 0
  out=$(py_bounded "$PROV" install-path --manifest "$PROV_MANIFEST" --id "$INKLING_MANIFEST_ID" --runtimes-dir "$INKLING_RUNTIMES_DIR" \
    2>"$LOGDIR/inkling-mac-prov.err")
  rc=$?
  if [ "$rc" -eq 124 ]; then inkling_prov_timeout "install-path lookup"; return 1; fi
  if [ "$rc" -ne 0 ] || [ -z "$out" ]; then
    PROV_REASON="no install path for $INKLING_MANIFEST_ID: $(tail -n 1 "$LOGDIR/inkling-mac-prov.err" 2>/dev/null)"
    return 1
  fi
  INKLING_EXE="$out"
}
# The install path must be $INKLING_RUNTIMES_DIR/phlegethon-<hex>/phlegethon, the shape INKLING_PAT keys on: a server
# started from anywhere else could be neither seen nor reaped by this script.
inkling_exe_shape_ok(){
  printf '%s' "$INKLING_EXE" | grep -Eq "^${INKLING_RUNTIMES_RE}/phlegethon-[0-9a-f]+/phlegethon\$"
}
# RDR-016 gate for inkling-mac: the binary is a file of INKLING_MANIFEST_ID and hashes to its manifested
# sha256 (small, so it is hashed at every spawn); the GGUF is a file of INKLING_GGUF_ID at its manifested
# size (never hashed here: 17 GB). The count of 2 is the non-vacuity assert, as in coder_prov_ok.
inkling_prov_ok(){
  local n=0 sz rc
  PROV_REASON=""
  inkling_resolve_bin || return 1
  inkling_exe_shape_ok \
    || { PROV_REASON="$INKLING_EXE is not under a phlegethon-<hex>/ install directory in $INKLING_RUNTIMES_DIR (INKLING_PAT could not see the server)"; return 1; }
  [ -f "$INKLING_EXE" ] || { PROV_REASON="missing $INKLING_EXE"; return 1; }
  py_bounded "$PROV" check-path "$INKLING_EXE" --manifest "$PROV_MANIFEST" --host mac --id "$INKLING_MANIFEST_ID" --verify-sha256 \
    >/dev/null 2>"$LOGDIR/inkling-mac-prov.err"
  rc=$?
  [ "$rc" -eq 124 ] && { inkling_prov_timeout "binary check"; return 1; }
  [ "$rc" -eq 0 ] || { PROV_REASON="$(basename "$INKLING_EXE"): $(tail -n 1 "$LOGDIR/inkling-mac-prov.err" 2>/dev/null)"; return 1; }
  n=$((n+1))
  [ -f "$INKLING_GGUF" ] || { PROV_REASON="missing $INKLING_GGUF"; return 1; }
  sz=$(wc -c < "$INKLING_GGUF" | tr -d ' ')
  py_bounded "$PROV" check-path "$INKLING_GGUF" --manifest "$PROV_MANIFEST" --host mac --id "$INKLING_GGUF_ID" --size "$sz" \
    >/dev/null 2>"$LOGDIR/inkling-mac-prov.err"
  rc=$?
  [ "$rc" -eq 124 ] && { inkling_prov_timeout "GGUF check"; return 1; }
  [ "$rc" -eq 0 ] || { PROV_REASON="$(basename "$INKLING_GGUF"): $(tail -n 1 "$LOGDIR/inkling-mac-prov.err" 2>/dev/null)"; return 1; }
  n=$((n+1))
  [ "$n" -eq 2 ] || { PROV_REASON="$n of 2 inkling-mac files checked"; return 1; }
}
# One engine at a time: the pid of the first `phlegethon` engine process that is not this slot's server,
# or nothing. Matches the executable (the first word of the command line ends in /phlegethon), so it spares
# this script, an editor with the path open and the phlegethon checkout; a CLI run or a bench does match.
inkling_other_engine(){
  local all ours p
  all=$(pgrep -f "$INKLING_ENGINE_PAT" 2>/dev/null) || return 0
  ours=" $(pgrep -f "$INKLING_PAT" 2>/dev/null | tr '\n' ' ') "
  for p in $all; do
    case "$ours" in *" $p "*) ;; *) echo "$p"; return 0 ;; esac
  done
}
# inkling_refuse <kind> <reason>: logs a refusal once per streak of the same cause. The cause is the kind and
# the reason with the provenance tool's timestamp stripped (a gate reason carries one and would never dedupe),
# so a different cause logs a new line even with no good state in between.
inkling_refuse(){
  local key
  key=$(printf '%s %s' "$1" "$2" | sed -E 's/[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:,]+ //g')
  [ "$INKLING_REFUSED" = "$key" ] || log "REFUSING to launch inkling-mac — $2"
  INKLING_REFUSED="$key"
}
# coder_blocks_inkling: is coder-mac up, or would the next tick start it? Yes when its server is running, or when its
# slot is enabled, its off file is absent and no inkling server is running (a running inkling is restarted in place,
# not refused: refusing it would leave a wedged server unreaped, and coder-mac blocked by it). Sets CODER_BLOCK_WHY.
# inkling-mac can start fresh only while coder-mac is held down (touch the off file, or CODER_MAC_ENABLED=0 in the
# plist's environment).
coder_blocks_inkling(){
  if coder_server_up; then CODER_BLOCK_WHY="its server is running on :8085"; return 0; fi
  if [ "$CODER_ENABLED" = 1 ] && [ ! -e "$CODER_OFF_FILE" ] && ! inkling_server_up; then
    CODER_BLOCK_WHY="its slot is enabled and $CODER_OFF_FILE is absent: touch it to give the memory to inkling-mac"; return 0
  fi
  return 1
}
# inkling_refuse_coder <launch|adopt|run>: one REFUSING line per cause. INKLING_REFUSED is cleared by a start_inkling
# that passes and by a tick with no block, so a later exclusion logs again. Neither server is signalled.
inkling_refuse_coder(){
  local key="coder-$1 $CODER_BLOCK_WHY"
  [ "$INKLING_REFUSED" = "$key" ] || log "REFUSING to $1 inkling-mac — coder-mac is up ($CODER_BLOCK_WHY); the two do not fit in memory together (RDR-017 G2f). Neither server is stopped"
  INKLING_REFUSED="$key"
}
# inkling-mac readiness, the coder_up pattern: /health answers 503 until the model has loaded, and until
# the first success after a spawn the probe also needs a one-token completion. After that /health alone,
# since a completion queues behind a long prefill and would read as a dead server.
inkling_up(){
  uph 8086 || return 1
  [ "$INKLING_READY" = 1 ] && return 0
  curl -sf --max-time 30 http://localhost:8086/v1/chat/completions -H 'Content-Type: application/json' \
    -d '{"model":"inkling","messages":[{"role":"user","content":"ok"}],"max_tokens":1}' 2>/dev/null \
    | grep -q '"choices"' || return 1
  INKLING_READY=1; INKLING_STARTS=0; INKLING_NEXT_START=0
}
start_inkling(){
  local other
  if coder_blocks_inkling; then inkling_refuse_coder launch; return 0; fi
  if ! inkling_prov_ok; then
    if [ "$PROVENANCE_ENFORCE" = 0 ]; then
      if [ -x "$INKLING_EXE" ] && [ -f "$INKLING_GGUF" ] && inkling_exe_shape_ok; then
        log "PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): $PROV_REASON — launching inkling-mac anyway"
      else
        inkling_refuse gate "$PROV_REASON (QWEN_PROVENANCE_ENFORCE=0 cannot launch what is not there, or a server INKLING_PAT could not see or reap; with an unreadable manifest it also needs INKLING_BIN set to a $INKLING_RUNTIMES_DIR/phlegethon-<hex>/phlegethon path)"; return 0
      fi
    else
      inkling_refuse gate "$PROV_REASON (fix the manifest: /qwen-stack:provenance; or QWEN_PROVENANCE_ENFORCE=0 to bypass, logged)"; return 0
    fi
  fi
  other=$(inkling_other_engine)
  if [ -n "$other" ]; then
    inkling_refuse engine "another phlegethon engine is running (pid $other)"; return 0
  fi
  # A binary path that was killed as TCC-blocked is not spawned again until an hour has passed or the path changes
  # (a new phlegethon-<hex> install dir): respawning it would hang the same way and stall vision-mac behind it.
  if [ "$INKLING_TCC_EXE" = "$INKLING_EXE" ] && [ $((SECONDS - INKLING_TCC_T)) -lt "$INKLING_TCC_BACKOFF_S" ]; then
    inkling_refuse tcc "$INKLING_EXE was killed for not opening the GGUF within ${INKLING_FIRST_OPEN_S}s (a macOS TCC block): grant Full Disk Access to that binary; it is tried again after $((INKLING_TCC_BACKOFF_S / 60)) min, or at once under a new install path"; return 0
  fi
  INKLING_REFUSED=""
  # Spawn backoff, 20 s doubling to 10 min, as for coder-mac: a server that dies at load must not
  # reread 17 GB every tick. inkling_up clears it on the first good completion.
  [ "$(date +%s)" -lt "$INKLING_NEXT_START" ] && return 0
  INKLING_STARTS=$((INKLING_STARTS + 1))
  INKLING_NEXT_START=$(( $(date +%s) + 20 * (2 ** (INKLING_STARTS > 6 ? 5 : INKLING_STARTS - 1)) ))
  INKLING_READY=0
  log "starting inkling-mac (:8086, $INKLING_MANIFEST_ID, effort $INKLING_EFFORT)"
  reap_pat "$INKLING_PAT" inkling-mac
  "$INKLING_EXE" serve-openai -m "$INKLING_GGUF" -c "$INKLING_CTX" --effort "$INKLING_EFFORT" --port 8086 --host 127.0.0.1 \
    >> "$LOGDIR/inkling-mac.log" 2>&1 & INKLING_PID=$!   # append: a load crash's output must survive the respawn
  INKLING_DEADLINE=$(( $(date +%s) + LOAD_BUDGET ))
  log "inkling-mac spawned (pid $INKLING_PID); load budget ${LOAD_BUDGET}s"
  INKLING_SPAWN_EXE="$INKLING_EXE"; INKLING_FIRST_OPEN_BY=0
  case "$INKLING_FIRST_OPEN_S" in ''|*[!0-9]*) INKLING_FIRST_OPEN_S=90 ;; esac
  [ "$INKLING_FIRST_OPEN_S" -gt 0 ] && INKLING_FIRST_OPEN_BY=$(( $(date +%s) + INKLING_FIRST_OPEN_S ))
  return 0
}
# --- TCC fail-fast (RDR-017 close-critique S6) -------------------------------------------------------------------------
# A new unsigned phlegethon binary path needs macOS Full Disk Access before its first launchd spawn. Without it the
# engine hangs silently before it reads the GGUF on /Volumes/SanHell (47 min on 2026-11-29, ~20 min on
# runtimes/erisinky-aacedf738229/inkling, before the rename to phlegethon), and vision-mac, which reads the same volume, stalls behind it. The load
# budget (900 s) cannot tell that from a slow load; the first-open window can: an engine that is reading the model has
# the GGUF open (an fd, or the mapping gguf.rs keeps after it closes the fd) within seconds of the spawn.
# inkling_has_gguf_open <pid>: 0 = open, 1 = not open, 2 = unknown (lsof gave nothing for the pid, or timed out).
# lsof is bounded and called by path, so a process stuck in the kernel cannot hang the loop.
inkling_has_gguf_open(){
  local out real
  out=$(/usr/bin/perl -e 'alarm shift; exec @ARGV; exit 127' 15 lsof -nP -p "$1" -Fn 2>/dev/null)
  [ -n "$out" ] || return 2
  real=$(inkling_realpath "$INKLING_GGUF")
  printf '%s\n' "$out" | grep -qxF -e "n$INKLING_GGUF" -e "n$real" && return 0
  return 1
}
# inkling_is_engine <pid> <exe>: is the pid alive and still the process spawned from <exe> (its command line contains it)? A pid
# is recycled between a check and a signal, so every signal below is preceded by this read.
inkling_is_engine(){
  local pid="$1" exe="$2" cmd
  [ "${pid:-0}" -gt 0 ] 2>/dev/null && [ -n "$exe" ] && kill -0 "$pid" 2>/dev/null || return 1
  cmd=$(ps -o command= -p "$pid" 2>/dev/null | head -n 1)
  case "$cmd" in *"$exe"*) return 0 ;; esac
  return 1
}
# inkling_kill_engine <pid> <exe>: TERM, then KILL after 5 s, that one pid only, and only while it is still <exe>'s process (checked
# again immediately before the TERM and before the KILL; the caller's earlier check does not cover the lsof that preceded it).
# Returns 0 when it signalled the engine and it is gone, 1 when the pid is no longer the engine (not signalled), 2 when the pid was already gone (it exited on its own).
inkling_kill_engine(){
  local pid="$1" exe="$2" i
  [ "${pid:-0}" -gt 0 ] 2>/dev/null || return 0   # never kill 0 / kill -0 0: that addresses the whole process group
  kill -0 "$pid" 2>/dev/null || return 2
  inkling_is_engine "$pid" "$exe" || return 1
  kpid "$pid"
  for i in $(seq 1 25); do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 0.2
  done
  inkling_is_engine "$pid" "$exe" || return 1
  kill -9 "$pid" 2>/dev/null
  return 0
}
# inkling_tcc_watch: one tick of the first-open check, armed by start_inkling. It disarms when the engine has the GGUF
# open, is listening, or is gone. Past the deadline with none of those it kills the pid (only that one), logs an ALERT
# naming the binary and the fix, posts the notification, and start_inkling then refuses that path for an hour.
inkling_tcc_watch(){
  local pid="$INKLING_PID" rc
  [ "$INKLING_FIRST_OPEN_BY" -gt 0 ] 2>/dev/null || return 0
  if ! { [ "$pid" -gt 0 ] 2>/dev/null && kill -0 "$pid" 2>/dev/null; }; then INKLING_FIRST_OPEN_BY=0; return 0; fi
  # the recorded pid must still be the engine this slot spawned (a reused pid is a stranger)
  inkling_is_engine "$pid" "$INKLING_SPAWN_EXE" || { INKLING_FIRST_OPEN_BY=0; return 0; }
  if [ "$(lsof -tiTCP:8086 -sTCP:LISTEN 2>/dev/null | head -1)" = "$pid" ]; then INKLING_FIRST_OPEN_BY=0; return 0; fi
  inkling_has_gguf_open "$pid"; rc=$?
  if [ "$rc" -eq 0 ]; then
    INKLING_FIRST_OPEN_BY=0
    [ "$INKLING_TCC_EXE" = "$INKLING_SPAWN_EXE" ] && INKLING_TCC_EXE=""   # this path reads the model: the block is lifted
    return 0
  fi
  [ "$rc" -eq 1 ] || return 0   # unknown is never counted as blocked
  [ "$(date +%s)" -ge "$INKLING_FIRST_OPEN_BY" ] || return 0
  inkling_kill_engine "$pid" "$INKLING_SPAWN_EXE"; rc=$?
  case "$rc" in
    0) ;;
    2) log "inkling-mac: pid $pid ($INKLING_SPAWN_EXE) exited on its own during the first-open check — not a TCC kill, no block recorded, watch disarmed"
       INKLING_PID=0; INKLING_DEADLINE=0; INKLING_FIRST_OPEN_BY=0; return 0 ;;
    *) log "inkling-mac: pid $pid is no longer $INKLING_SPAWN_EXE (recycled during the check) — not signalled, watch disarmed"
       INKLING_PID=0; INKLING_DEADLINE=0; INKLING_FIRST_OPEN_BY=0; return 0 ;;
  esac
  log "ALERT inkling-mac: pid $pid ($INKLING_SPAWN_EXE) has not opened $INKLING_GGUF ${INKLING_FIRST_OPEN_S}s after the spawn and is not listening — a macOS TCC block. Killed that pid. Grant Full Disk Access to $INKLING_SPAWN_EXE (System Settings > Privacy & Security > Full Disk Access); it is tried again after $((INKLING_TCC_BACKOFF_S / 60)) min or under a new path. vision-mac reads the same volume and stalls while this hangs"
  notify_sam inkling_tcc "inkling-mac was killed: grant Full Disk Access to the new phlegethon binary (see the keepalive log)"
  INKLING_TCC_EXE="$INKLING_SPAWN_EXE"; INKLING_TCC_T=$SECONDS
  INKLING_PID=0; INKLING_DEADLINE=0; INKLING_FIRST_OPEN_BY=0
}
# inkling_health_code: the HTTP status of /health (200 serving, 503 loading), 000 when nothing answers.
inkling_health_code(){
  curl -s -o /dev/null --max-time 5 -w '%{http_code}' http://localhost:8086/health 2>/dev/null
}
# mac_bind_check: MAC_BIND_HOST must be 127.0.0.1, localhost or 0.0.0.0; anything else is one warning at start and 127.0.0.1.
mac_bind_check(){
  case "$MAC_BIND_HOST" in
    127.0.0.1|localhost|0.0.0.0) ;;
    *) log "WARN MAC_BIND_HOST=$MAC_BIND_HOST is not 127.0.0.1, localhost or 0.0.0.0 (the keepalive probes localhost, so another address would read as a dead server): using 127.0.0.1"
       MAC_BIND_HOST=127.0.0.1 ;;
  esac
}
# inkling_log_overrides: PROV_MANIFEST, INKLING_MANIFEST_ID and INKLING_BIN taken from the environment
# replace the gate's inputs (every slot's gate reads PROV_MANIFEST), so each one that differs from the shipped default is named at start.
inkling_log_overrides(){
  [ "$PROV_MANIFEST" = "$REPO_ROOT/models/MANIFEST.json" ] || log "override: PROV_MANIFEST=$PROV_MANIFEST (the gates read this manifest, not the repo's)"
  [ "$INKLING_MANIFEST_ID" = "phlegethon@unset" ] || log "override: INKLING_MANIFEST_ID=$INKLING_MANIFEST_ID"
  [ -z "$INKLING_BIN" ] || log "override: INKLING_BIN=$INKLING_BIN (not derived from the manifest)"
}
# inkling_realpath: the directory part resolved with pwd -P, the file name kept (the gate refuses a symlinked binary).
inkling_realpath(){
  local d
  d=$(cd "$(dirname "$1")" 2>/dev/null && pwd -P) || return 1
  printf '%s/%s' "$d" "$(basename "$1")"
}
# inkling_argv_ok <command line>: does the engine's own parser (phlegethon src/main.rs parse_from) read this
# command line as the manifested server? Sets PROV_REASON. The parser takes -m and --model as aliases, the last
# one wins, and a flag always takes the next word as its value, so the line is tokenised on spaces (a path with a
# space is refused) and accepted only if it holds nothing but this slot's own flags: exactly one model flag whose
# value is INKLING_GGUF, exactly one `--port 8086`, `--host` absent (the engine's default is 127.0.0.1) or exactly
# one `--host 127.0.0.1`, and -c/--ctx and --effort with a value. Any other spelling (-m=PATH, a positional
# argument, another flag, another subcommand) is refused.
inkling_argv_ok(){
  local models=0 model="" ports=0 port="" hosts=0 host="" a
  set -f; set -- $1; set +f
  shift   # argv0 is compared by the caller
  if [ "${1:-}" != serve-openai ]; then PROV_REASON="the subcommand is ${1:-none}, not serve-openai"; return 1; fi
  shift
  while [ $# -gt 0 ]; do
    a=$1; shift
    case "$a" in
      -m|--model|--port|--host|-c|--ctx|--effort)
        [ $# -gt 0 ] || { PROV_REASON="$a is missing a value"; return 1; }
        case "$a" in
          -m|--model) models=$((models + 1)); model=$1 ;;
          --port) ports=$((ports + 1)); port=$1 ;;
          --host) hosts=$((hosts + 1)); host=$1 ;;
        esac
        shift ;;
      *) PROV_REASON="unexpected argument $a (this slot launches only -m/--model, -c, --effort, --port and --host)"; return 1 ;;
    esac
  done
  [ "$models" -eq 1 ] || { PROV_REASON="exactly one -m/--model is required, found $models (the engine takes the last)"; return 1; }
  [ "$model" = "$INKLING_GGUF" ] || { PROV_REASON="serves $model, not $INKLING_GGUF"; return 1; }
  [ "$ports" -eq 1 ] && [ "$port" = 8086 ] || { PROV_REASON="--port must be given once as 8086 (found $ports, last ${port:-none}; the engine default is 8765)"; return 1; }
  [ "$hosts" -le 1 ] && { [ "$hosts" -eq 0 ] || [ "$host" = 127.0.0.1 ]; } \
    || { PROV_REASON="--host must be absent or given once as 127.0.0.1 (found $hosts, last ${host:-none})"; return 1; }
}
# inkling_stale_ok <pid> [exe, default INKLING_EXE]: the binary on disk must not have changed after the process started, or the hash
# vouches for a file the process never loaded. The file's change time (ctime, `stat -f %c`) is used, not its
# mtime: cp -p and rsync -t restore the mtime of the build, while the ctime is when the inode last changed and
# cannot be set. The start time is `ps -o lstart=` parsed with date -j -f; a start time or ctime that cannot be
# read fails closed. Sets PROV_REASON.
inkling_stale_ok(){
  local pid="$1" exe="${2:-$INKLING_EXE}" lstart started ctime
  # the real column is padded with blanks (and may be followed by a blank line), so: first line, trimmed
  lstart=$(ps -o lstart= -p "$pid" 2>/dev/null | head -n 1 | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
  # date -j -f accepts trailing text, so the shape is checked first: ps -o lstart= is `Sat Nov  9 12:34:56 2026`
  started=""
  if printf '%s' "$lstart" | grep -Eq '^[A-Z][a-z]{2} [A-Z][a-z]{2} +[0-9]{1,2} [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}$'; then
    started=$(date -j -f "%a %b %e %T %Y" "$lstart" +%s 2>/dev/null)
  fi
  case "$started" in ''|*[!0-9]*) PROV_REASON="cannot parse the start time of pid $pid ($lstart)"; return 1 ;; esac
  ctime=$(stat -f %c "$exe" 2>/dev/null)
  case "$ctime" in ''|*[!0-9]*) PROV_REASON="cannot read the change time of $exe"; return 1 ;; esac
  [ "$ctime" -le "$started" ] || { PROV_REASON="$exe is newer than pid $pid (binary changed $ctime, process started $started): the process runs an older image"; return 1; }
}
# inkling_adopt_gate <pid>: may this running server be tracked? Its command line must be INKLING_EXE
# (realpath) serving exactly the manifested GGUF on 127.0.0.1:8086 (inkling_argv_ok), the on-disk binary and
# GGUF must pass inkling_prov_ok, and the binary must not be newer than the process (inkling_stale_ok). Sets
# PROV_REASON. Paths with spaces fail closed.
inkling_adopt_gate(){
  local pid="$1" cmd argv0
  PROV_REASON=""
  cmd=$(ps -o command= -p "$pid" 2>/dev/null)
  [ -n "$cmd" ] || { PROV_REASON="cannot read the command line of pid $pid"; return 1; }
  inkling_resolve_bin || return 1
  argv0=${cmd%% *}
  [ -n "$INKLING_EXE" ] && [ "$(inkling_realpath "$argv0")" = "$(inkling_realpath "$INKLING_EXE")" ] \
    || { PROV_REASON="pid $pid runs $argv0, not $INKLING_EXE"; return 1; }
  inkling_argv_ok "$cmd" || { PROV_REASON="pid $pid: $PROV_REASON"; return 1; }
  inkling_prov_ok || return 1
  inkling_stale_ok "$pid"
}
# inkling_alert_foreign <pid>: a listener on :8086 that INKLING_PAT does not match (a hand-run build-tree engine,
# another server) is out of this slot's reach: it is not gated, not reported UP, not signalled, and nothing is
# started beside it. It is alerted about, once per pid and then hourly, so it cannot sit there unnoticed.
inkling_alert_foreign(){
  local pid="$1" argv0
  if [ "$INKLING_FOREIGN_PID" = "$pid" ] && [ $((SECONDS - INKLING_FOREIGN_T)) -lt "$INKLING_REGATE_EVERY" ]; then return 0; fi
  argv0=$(ps -o command= -p "$pid" 2>/dev/null | head -n 1 | sed -e 's/^[[:space:]]*//')
  argv0=${argv0%% *}
  log "ALERT inkling-mac: foreign listener on :8086 (pid $pid, ${argv0:-unknown}) is not gated — not adopted, not signalled, and no engine is started beside it"
  INKLING_FOREIGN_PID=$pid; INKLING_FOREIGN_T=$SECONDS
}
# inkling_gate_listener <pid>: the adopt gate with the box keepalive's cadence (bead 5il). Returns 0 when the
# listener may be managed, 1 when the gate refused it. A refusal never signals the server: it logs
# `ALERT inkling-mac adopt gate: <reason>`, records the pid, retries after 60 s and then every 300 s, and alerts
# again for the same cause only after an hour. A pass is reused for its pid for an hour, a new pid is gated at
# once. QWEN_PROVENANCE_ENFORCE=0 logs the bypass and manages the server.
inkling_gate_listener(){
  local pid="$1" key delay
  if [ "$INKLING_GATE_PID" = "$pid" ]; then
    case "$INKLING_GATE_STATE" in
      pass) [ $((SECONDS - INKLING_GATE_T)) -lt "$INKLING_REGATE_EVERY" ] && return 0 ;;
      refused) [ "$SECONDS" -lt "$INKLING_GATE_RETRY_AT" ] && return 1 ;;
    esac
  else
    INKLING_GATE_STREAK=0
  fi
  # the reason minus the provenance tool's timestamp, so the same cause dedupes
  if inkling_adopt_gate "$pid"; then
    [ -n "$INKLING_GATE_ALERT" ] && log "inkling-mac adopt gate now passes (pid $pid)"
    INKLING_GATE_PID=$pid; INKLING_GATE_STATE=pass; INKLING_GATE_T=$SECONDS; INKLING_GATE_STREAK=0; INKLING_GATE_ALERT=""
    return 0
  fi
  key=$(printf '%s' "$PROV_REASON" | sed -E 's/[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:,]+ //g')
  if [ "$PROVENANCE_ENFORCE" = 0 ]; then
    [ "$INKLING_GATE_ALERT" = "$key" ] || log "PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): adopted server not verified — $PROV_REASON"
    INKLING_GATE_PID=$pid; INKLING_GATE_STATE=pass; INKLING_GATE_T=$SECONDS; INKLING_GATE_ALERT="$key"
    return 0
  fi
  INKLING_GATE_STREAK=$((INKLING_GATE_STREAK + 1))
  if [ "$INKLING_GATE_STREAK" -le 1 ]; then delay=$INKLING_RETRY_FIRST; else delay=$INKLING_RETRY_EVERY; fi
  INKLING_GATE_PID=$pid; INKLING_GATE_STATE=refused; INKLING_GATE_RETRY_AT=$((SECONDS + delay))
  if [ "$INKLING_GATE_ALERT" != "$key" ] || [ $((SECONDS - INKLING_GATE_ALERT_T)) -ge "$INKLING_REGATE_EVERY" ]; then
    log "ALERT inkling-mac adopt gate: $PROV_REASON — server pid $pid left running, not adopted; retry in ${delay}s"
    INKLING_GATE_ALERT_T=$SECONDS
  fi
  INKLING_GATE_ALERT="$key"
  return 1
}
# One loop tick for inkling-mac. With INKLING_ENABLED=0 nothing here runs: no probe, no pgrep, no reap.
# A server on :8086 that INKLING_PAT recognises is gated first. When the gate refuses it the tick does
# nothing else: no guard_single (it SIGKILLs duplicates), no ensure_mlx (its probe-failure streak reaps, and
# its respawn would reap and start a second engine). It leaves the server alone and the gate keeps alerting,
# until the server exits or is fixed.
inkling_tick(){
  local listener
  [ "$INKLING_ENABLED" = 1 ] || return 0
  if [ -e "$INKLING_OFF_FILE" ]; then
    INKLING_OFF_SEEN=1
    if pgrep -f "$INKLING_PAT" >/dev/null 2>&1; then
      log "inkling-mac switched off ($INKLING_OFF_FILE present) — stopping"
      reap_pat "$INKLING_PAT" inkling-mac; INKLING_PID=0; INKLING_DEADLINE=0; INKLING_FIRST_OPEN_BY=0
    fi
  else
    # inkling-mac.off created and then removed is the operator's "retry now": it lifts a TCC block (once Full Disk Access is granted)
    if [ "$INKLING_OFF_SEEN" = 1 ]; then
      INKLING_OFF_SEEN=0
      if [ -n "$INKLING_TCC_EXE" ]; then log "inkling-mac: $INKLING_OFF_FILE removed — the TCC block on $INKLING_TCC_EXE is lifted, it may be spawned again"; INKLING_TCC_EXE=""; INKLING_TCC_T=0; INKLING_REFUSED=""; fi
    fi
    listener=$(lsof -tiTCP:8086 -sTCP:LISTEN 2>/dev/null | head -1)
    if [ -z "$listener" ]; then
      INKLING_GATE_PID=0; INKLING_GATE_STATE=""; INKLING_FOREIGN_PID=0
    else
      case " $(pgrep -f "$INKLING_PAT" 2>/dev/null | tr '\n' ' ') " in
        *" $listener "*)
          INKLING_FOREIGN_PID=0
          # both servers up (G2f): refuse, and leave both alone: no gate, no guard_single, no ensure_mlx (its probe streak reaps)
          if coder_server_up; then CODER_BLOCK_WHY="its server is running on :8085"; inkling_refuse_coder run; return 0; fi
          case "$INKLING_REFUSED" in coder-*) INKLING_REFUSED="" ;; esac   # the exclusion no longer holds: a later one logs again
          inkling_gate_listener "$listener" || return 0 ;;
        *) inkling_alert_foreign "$listener"; return 0 ;;
      esac
    fi
    guard_single "$INKLING_PAT" 8086 inkling-mac
    inkling_tcc_watch
    ensure_mlx 8086 inkling-mac INKLING_PID INKLING_DEADLINE start_inkling "$INKLING_MIN_FREE_GB" inkling_up
  fi
}
# A server that outlived the previous keepalive may be mid-request, where the readiness completion
# cannot answer, or still loading (/health answers 503 until the model is in): a restart mid-load must
# not leave it untracked, because the probe-failure streak would then reap it. Adopt it with a fresh load
# budget, as coder-mac does through /v1/models. Only when the process listening on :8086 is one INKLING_PAT
# recognises and the adopt gate passes: some other server on that port is not ours to track, and a server
# that fails the gate is alerted about and left running, not adopted.
inkling_adopt(){
  local listener code
  [ "$INKLING_ENABLED" = 1 ] || return 0
  listener=$(lsof -tiTCP:8086 -sTCP:LISTEN 2>/dev/null | head -1)
  [ -n "$listener" ] || return 0
  case " $(pgrep -f "$INKLING_PAT" 2>/dev/null | tr '\n' ' ') " in
    *" $listener "*) ;;
    *) inkling_alert_foreign "$listener"; return 0 ;;
  esac
  # Adopting is refused only when coder-mac's server is up too. An inkling server already running beside a coder slot
  # that is merely enabled stays tracked: untracked, a loading one would be reaped by the probe-failure streak. The
  # coder side is held down by start_coder's own refusal.
  if coder_server_up; then CODER_BLOCK_WHY="its server is running on :8085"; inkling_refuse_coder adopt; return 0; fi
  inkling_gate_listener "$listener" || return 0
  code=$(inkling_health_code)
  case "$code" in
    200) log "inkling-mac already serving (pid $listener) — adopting; readiness budget ${LOAD_BUDGET}s" ;;
    503) log "inkling-mac already loading (pid $listener, /health 503) — adopting; load budget ${LOAD_BUDGET}s" ;;
    *)   log "inkling-mac listener $listener answers /health with ${code:-nothing} — not adopting"; return 0 ;;
  esac
  INKLING_PID=$listener
  INKLING_DEADLINE=$(( $(date +%s) + LOAD_BUDGET ))
}
# A server the adopt gate refused is not ours to reap, at shutdown as at any other time.
inkling_shutdown(){
  if [ "$INKLING_ENABLED" = 1 ] && [ "$INKLING_GATE_STATE" != refused ]; then reap_pat "$INKLING_PAT" inkling-mac; fi
}
# embed-local / rerank-local are llama.cpp servers driven by their own start scripts,
# which self-background, write a pidfile under $REPO_ROOT/logs, wait for /health, and are
# idempotent (a running instance is detected by probing the port — NOT by the pidfile, whose
# pid gets recycled and then lies; jh3). We call them when the port is down and re-check the
# port afterward; their own llama-server child reparents away, so we track shutdown via their
# pidfiles rather than a PID var, validating ownership before signalling.
# A zero exit from the start script is NOT evidence the port is serving — verify before
# claiming UP. Without that check the loop logged a cheerful "rerank-local UP" every 20s for
# six days while nothing listened on :8082 (24540 cycles, 16.5 MB of log, jh3). <failvar> and
# <duevar> must name globals; ensure_http gates the retry cadence on them. <gatefn>, when given, is an RDR-016 launch gate
# (launch_gate): a refusal skips the start script.
ensure_http() {
  local port="$1" label="$2" script="$3" logf="$4" failvar="$5" duevar="$6" gate="${7:-}" fails backoff
  uph "$port" && { if [ "${!failvar:-0}" -ne 0 ]; then log "$label UP (:$port)"; fi
                       printf -v "$failvar" '%s' 0; printf -v "$duevar" '%s' 0; return 0; }
  [ "$(date +%s)" -lt "${!duevar:-0}" ] && return 0   # backing off — no attempt this tick
  # RDR-016 launch gate (bead tz3z). A refusal is not a failed start: no attempt count, no backoff, asked again next tick.
  GATED_GGUF=""; LLAMA_EXE=""
  [ -z "$gate" ] || launch_gate "$label" "$gate" "REFUSED_${label//[^A-Za-z0-9]/_}" || return 0
  log "starting $label (:$port) via $(basename "$script")"
  # The start script resolves its model file and llama-server itself (after sourcing .env); handing it the paths the gate checked
  # lets it refuse any other. Empty when there was no gate, or the bypass is in force. MAC_BIND_HOST goes in explicitly: the
  # script refuses any value but the three mac_bind_check accepts, and gets the checked one even when the plist's was coerced.
  MAC_BIND_HOST="$MAC_BIND_HOST" QWEN_GATED_GGUF="$GATED_GGUF" QWEN_GATED_LLAMA_BIN="$LLAMA_EXE" bash "$script" >> "$LOGDIR/$logf" 2>&1 || true
  if uph "$port"; then
    log "$label UP (:$port)"
    printf -v "$failvar" '%s' 0; printf -v "$duevar" '%s' 0
  else
    fails=$(( ${!failvar:-0} + 1 ))
    # 20s doubling to a 10-minute ceiling: a service that will not start must not respawn
    # every 20s forever, filling the disk with identical failures nobody reads.
    backoff=$(( 20 * (2 ** $(( fails > 5 ? 5 : fails - 1 )) ) ))
    [ "$backoff" -gt 600 ] && backoff=600
    printf -v "$failvar" '%s' "$fails"
    printf -v "$duevar" '%s' "$(( $(date +%s) + backoff ))"
    log "$label FAILED to come up on :$port (attempt $fails; retry in ${backoff}s; see $logf)"
  fi
}
trap 'log "shutdown; killing servers"; reap_pat "$VISION_PAT" vision-mac; reap_pat "$REASON_PAT" reason-mac; reap_pat "$CODER_PAT" coder-mac; inkling_shutdown; kpidfile "$REPO_ROOT/logs/llama-embed.pid"; kpidfile "$REPO_ROOT/logs/llama-rerank.pid"; exit 0' TERM INT
log "mac keepalive started (pid $$) — vision-mac + embed-local + rerank-local (reason-mac enabled=$REASON_ENABLED, coder-mac enabled=$CODER_ENABLED, inkling-mac enabled=$INKLING_ENABLED)"
# A coder that outlived the previous keepalive (it was killed, not TERMed) may be mid-request,
# where the readiness completion cannot answer. Adopt it with a fresh load budget.
if [ "$CODER_ENABLED" = 1 ] && up 8085; then
  CODER_PID=$(lsof -tiTCP:8085 -sTCP:LISTEN 2>/dev/null | head -1); CODER_PID=${CODER_PID:-0}
  CODER_DEADLINE=$(( $(date +%s) + LOAD_BUDGET ))
  log "coder-mac already serving (pid $CODER_PID) — adopting; readiness budget ${LOAD_BUDGET}s"
fi
mac_bind_check
inkling_log_overrides
inkling_adopt
while true; do
  # Backstop: prune duplicate MLX servers (keep the one serving its port) before the health
  # checks, so a stuck/orphaned instance can't keep failing `up` and stacking respawns.
  guard_single "$VISION_PAT" 8083 vision-mac
  [ "$REASON_ENABLED" = 1 ] && guard_single "$REASON_PAT" 8084 reason-mac
  # Non-blocking ensures: neither MLX load gates the other (hxp) — both proceed concurrently,
  # and the deadline gate inside ensure_mlx prevents respawn-while-loading (the leak/thrash).
  # The memory backstop lives inside ensure_mlx (mem_ok before any spawn).
  # Adopt-time gates (bead tz3z): a server that is already up is gated too, and alerted about, never stopped.
  adopt_gate vision-mac 8083 vision_prov_ok
  [ "$REASON_ENABLED" = 1 ] && adopt_gate reason-mac 8084 reason_prov_ok
  ensure_mlx 8083 vision-mac VISION_PID VISION_DEADLINE start_vision
  vision_model_watch
  [ "$REASON_ENABLED" = 1 ] && ensure_mlx 8084 reason-mac REASON_PID REASON_DEADLINE start_reason
  if [ "$CODER_ENABLED" = 1 ]; then
    if [ -e "$CODER_OFF_FILE" ]; then
      if pgrep -f "$CODER_PAT" >/dev/null 2>&1; then
        log "coder-mac switched off ($CODER_OFF_FILE present) — stopping"
        reap_pat "$CODER_PAT" coder-mac; CODER_PID=0; CODER_DEADLINE=0
      fi
    else
      guard_single "$CODER_PAT" 8085 coder-mac
      adopt_gate coder-mac 8085 coder_prov_ok
      ensure_mlx 8085 coder-mac CODER_PID CODER_DEADLINE start_coder "$CODER_MIN_FREE_GB" coder_up coder_declared_dead
    fi
  fi
  inkling_tick
  adopt_gate embed-local 8081 embed_adopt_ok
  adopt_gate rerank-local 8082 rerank_adopt_ok
  ensure_http 8081 embed-local "$REPO_ROOT/scripts/start-embed-server.sh"  embed-mac.log  EMBED_FAILS  EMBED_DUE embed_prov_ok
  ensure_http 8082 rerank-local "$REPO_ROOT/scripts/start-rerank-server.sh" rerank-mac.log RERANK_FAILS RERANK_DUE rerank_prov_ok
  sleep 20
done
