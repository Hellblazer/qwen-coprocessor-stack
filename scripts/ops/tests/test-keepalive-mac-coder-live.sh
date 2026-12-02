#!/bin/bash
# Offline test for coder-mac's liveness probe in keepalive-mac.sh (bead 3emk item 1): a generation thread that dies after readiness
# leaves /v1/models answering while every completion hangs, so once ready coder_up also sends a one-token completion on a slow
# cadence. coder_up, coder_live_watch, coder_completion_ok, live_num and coder_cpu_s are extracted from the script and run against
# a stub HTTP server (python3, port 0) that answers or hangs on /v1/chat/completions as a control file says, with `up` stubbed,
# so the real mlx_lm.server is never touched. The default is alert-only; CODER_LIVE_RESTART=1 is the restart mode. The last blocks
# drive ensure_mlx to show how long the whole path takes to restart, and that the memory floor does not count the old server.
# KEEPALIVE_MAC=<file> points it at a mutated copy of the script.
# Usage: bash scripts/ops/tests/test-keepalive-mac-coder-live.sh   (~25 s). Exits non-zero if any case fails.
set -u
here=$(cd "$(dirname "$0")" && pwd)
ka="${KEEPALIVE_MAC:-$here/../keepalive-mac.sh}"
tmp=$(mktemp -d)
finished=0
SRV=0; DEADPID=0
trap 'rc=$?; [ "$SRV" -gt 0 ] && kill "$SRV" 2>/dev/null; [ "$DEADPID" -gt 0 ] && kill "$DEADPID" 2>/dev/null; rm -rf "$tmp"; if [ "$finished" != 1 ]; then [ "$rc" -ne 0 ] || rc=1; echo "FAIL: the test ended before its last line (status $rc)"; fi; exit $rc' EXIT
fails=0
expect() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: want [$2] got [$3]"; fails=$((fails+1)); fi; }
has()    { if grep -qF -- "$2" "$3" 2>/dev/null; then echo "ok   $1"; else echo "FAIL $1: [$2] not in $3"; fails=$((fails+1)); fi; }
hasnt()  { if grep -qF -- "$2" "$3" 2>/dev/null; then echo "FAIL $1: [$2] found in $3"; fails=$((fails+1)); else echo "ok   $1"; fi; }

# --- extract -------------------------------------------------------------------------------------
: > "$tmp/fns.sh"
for f in coder_completion_ok live_num coder_cpu_s coder_cpu_busy coder_live_watch coder_declared_dead coder_up; do
  sed -n "/^$f(){\$/,/^}\$/p" "$ka" >> "$tmp/fns.sh"
  grep -q "^$f(){\$" "$tmp/fns.sh" || { echo "FAIL: $f not found in $ka"; exit 1; }
done
sed -n '/^ensure_mlx() {$/,/^}$/p' "$ka" > "$tmp/ens.sh"
grep -q 'PROBE_FAILS_MAX' "$tmp/ens.sh" || { echo "FAIL: ensure_mlx block not found in $ka"; exit 1; }
grep '^log()' "$ka" >> "$tmp/fns.sh"
grep -E '^(CODER_MODEL_NAME|CODER_LIVE_[A-Z_]+|CODER_READY_TIMEOUT|CODER_API_URL)=' "$ka" | sed 's/[[:space:]]*#.*$//' > "$tmp/cfg.sh"
for v in CODER_MODEL_NAME CODER_LIVE_EVERY CODER_LIVE_TIMEOUT CODER_LIVE_FAILS_MAX CODER_LIVE_BUSY_CPU_S CODER_LIVE_RESTART CODER_READY_TIMEOUT CODER_API_URL; do
  grep -q "^$v=" "$tmp/cfg.sh" || { echo "FAIL: $v not found in $ka"; exit 1; }
done

# --- defaults, in a clean environment ----------------------------------------------------------------
cfg() { ( unset CODER_LIVE_EVERY CODER_LIVE_TIMEOUT CODER_LIVE_FAILS_MAX CODER_LIVE_BUSY_CPU_S CODER_LIVE_RESTART; . "$tmp/cfg.sh"; eval "echo \"\$$1\"" ); }
expect "the probe model is default_model, as the backend sends it" default_model "$(cfg CODER_MODEL_NAME)"
expect "the cadence defaults to 300 s" 300 "$(cfg CODER_LIVE_EVERY)"
expect "the bound defaults to 120 s" 120 "$(cfg CODER_LIVE_TIMEOUT)"
expect "the threshold defaults to 3" 3 "$(cfg CODER_LIVE_FAILS_MAX)"
expect "the probe only alerts by default (CODER_LIVE_RESTART=0)" 0 "$(cfg CODER_LIVE_RESTART)"
expect "the probe talks to :8085" "http://localhost:8085" "$(cfg CODER_API_URL)"
. "$tmp/cfg.sh"
. "$tmp/fns.sh"
. "$tmp/ens.sh"

# live_num: a whole number at or above the minimum, else the default
expect "live_num: a number is kept"            45  "$(live_num 45 300 0)"
expect "live_num: zero is allowed where the minimum is 0" 0 "$(live_num 0 300 0)"
expect "live_num: below the minimum falls back" 3  "$(live_num 1 3 3)"
expect "live_num: a non-number falls back"     120 "$(live_num abc 120 1)"
expect "live_num: empty falls back"            120 "$(live_num '' 120 1)"
expect "live_num: a negative falls back"       120 "$(live_num -5 120 1)"

# coder_cpu_s: the real function, with lsof and ps stubbed (kept as real_cpu for the cases that follow, which switch it)
lsof() { [ "${LS_PID:-}" = none ] && return 0; echo "${LS_PID:-4242}"; }
ps() { printf '  %s\n' "$FAKE_CPUTIME"; }
FAKE_CPUTIME="466:35.73"; expect "coder_cpu_s: mm:ss.cc"       27995 "$(coder_cpu_s)"
FAKE_CPUTIME="1:02:03.45"; expect "coder_cpu_s: h:mm:ss.cc"    3723 "$(coder_cpu_s)"
FAKE_CPUTIME="0:00.00";    expect "coder_cpu_s: zero"          0    "$(coder_cpu_s)"
FAKE_CPUTIME="garbage";    expect "coder_cpu_s: unparseable is nothing" "" "$(coder_cpu_s)"
FAKE_CPUTIME="";           expect "coder_cpu_s: empty is nothing"       "" "$(coder_cpu_s)"
FAKE_CPUTIME="0:12.00"; LS_PID=none; expect "coder_cpu_s: no listener is nothing" "" "$(coder_cpu_s)"
unset -f lsof ps; unset LS_PID

# --- the stub server ---------------------------------------------------------------------------------
cat > "$tmp/stub.py" <<'EOF'
import http.server, json, sys, time
ctl, count, bodies, portfile = sys.argv[1:5]
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        b = self.rfile.read(n)
        with open(bodies, "ab") as f: f.write(b + b"\n")
        with open(count, "a") as f: f.write("x\n")
        if open(ctl).read().strip() == "hang": time.sleep(60)
        out = json.dumps({"choices": [{"message": {"content": "o"}}]}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(out)))
        self.end_headers(); self.wfile.write(out)
    def log_message(self, *a): pass
class S(http.server.ThreadingHTTPServer): daemon_threads = True
s = S(("127.0.0.1", 0), H)
open(portfile, "w").write(str(s.server_address[1]))
s.serve_forever()
EOF
echo ok > "$tmp/ctl"; : > "$tmp/count"; : > "$tmp/bodies"
python3 "$tmp/stub.py" "$tmp/ctl" "$tmp/count" "$tmp/bodies" "$tmp/port" & SRV=$!; disown "$SRV"
for _ in $(seq 1 50); do [ -s "$tmp/port" ] && break; sleep 0.1; done
[ -s "$tmp/port" ] || { echo "FAIL: the stub server did not start"; exit 1; }
LIVE_URL="http://127.0.0.1:$(cat "$tmp/port")"; DEAD_URL="http://127.0.0.1:1"
requests() { wc -l < "$tmp/count" | tr -d ' '; }

# --- coder_up with the stubs ------------------------------------------------------------------------
LOGF="$tmp/log.txt"; log() { echo "$*" >> "$LOGF"; }
NOTIFIES=0; notify_sam() { NOTIFIES=$((NOTIFIES+1)); NOTE="$2"; }
up() { return 0; }   # /v1/models answers, as it does with a dead generation thread
# the CPU the server used before and after one probe; the call count is a file because coder_cpu_s runs in a subshell
CPU_A=100; CPU_B=100
coder_cpu_s() { local n; n=$(cat "$tmp/cpu.n" 2>/dev/null || echo 0); echo $((n+1)) > "$tmp/cpu.n"; if [ $((n % 2)) -eq 0 ]; then echo "$CPU_A"; else echo "$CPU_B"; fi; }
tick() { rm -f "$tmp/cpu.n"; coder_up; }
# the cadence was armed at some second between t0 (before the tick) and t1 (after it): the probe itself
# takes up to CODER_LIVE_TIMEOUT, so compare against the bracket, not against SECONDS now
cadence_ok() { [ "$CODER_LIVE_NEXT" -ge $((t0 + $1)) ] && [ "$CODER_LIVE_NEXT" -le $((t1 + $1)) ] && echo 1 || echo 0; }
reset() {
  : > "$LOGF"; : > "$tmp/count"; : > "$tmp/bodies"; NOTIFIES=0; echo ok > "$tmp/ctl"
  CODER_API_URL=$LIVE_URL; CODER_LIVE_EVERY=300; CODER_LIVE_TIMEOUT=1; CODER_LIVE_FAILS_MAX=3; CODER_LIVE_BUSY_CPU_S=5
  CODER_LIVE_RESTART=0; CODER_READY_TIMEOUT=1; CODER_LIVE_DEAD=0; NOTE=""
  CODER_READY=1; CODER_STARTS=2; CODER_NEXT_START=0; CODER_LIVE_NEXT=0; CODER_LIVE_FAILS=0; CPU_A=100; CPU_B=100
}

# readiness: the first success after a spawn needs a completion, and arms the cadence
reset; CODER_READY=0; t0=$SECONDS; tick; rc=$?; t1=$SECONDS
expect "readiness: a completion answers, coder_up is up" "0/1/1" "$rc/$CODER_READY/$(requests)"
expect "readiness: the spawn backoff is cleared" "0/0" "$CODER_STARTS/$CODER_NEXT_START"
expect "readiness: the first liveness probe is a cadence away" 1 "$(cadence_ok 300)"
has "the probe sends model default_model" '"model":"default_model"' "$tmp/bodies"
has "the probe asks for one token" '"max_tokens":1' "$tmp/bodies"
reset; CODER_READY=0; CODER_API_URL=$DEAD_URL; tick; expect "readiness: no answer, coder_up is down" "1/0/0" "$?/$CODER_READY/$(requests)"

# once ready: not due = no request; due = one request
reset; CODER_LIVE_NEXT=$((SECONDS + 100)); tick; expect "ready, probe not due: up, and no completion sent" "0/0" "$?/$(requests)"
reset; t0=$SECONDS; tick; rc=$?; t1=$SECONDS; expect "ready, probe due: up, one completion sent" "0/1" "$rc/$(requests)"
expect "the next probe is a cadence away" 1 "$(cadence_ok 300)"
tick; expect "and not due again at once" "0/1" "$?/$(requests)"
hasnt "a healthy probe logs nothing" "liveness" "$LOGF"

# a dead generation thread, restart mode: /v1/models up, completions hang. Two failures are counted, the third declares it dead.
reset; CODER_LIVE_RESTART=1; echo hang > "$tmp/ctl"
CODER_LIVE_NEXT=0; tick; expect "failure 1 of 3: still up" "0/1/1" "$?/$CODER_LIVE_FAILS/$CODER_READY"
CODER_LIVE_NEXT=0; tick; expect "failure 2 of 3: still up" "0/2/1" "$?/$CODER_LIVE_FAILS/$CODER_READY"
has "failures are logged with their count" "coder-mac liveness probe failed (2/3)" "$LOGF"
expect "no alert before the threshold" 0 "$(grep -c 'ALERT coder-mac' "$LOGF")"
CODER_LIVE_NEXT=0; tick; expect "failure 3 of 3: coder_up is down" "1/0/0/1" "$?/$CODER_LIVE_FAILS/$CODER_READY/$CODER_LIVE_DEAD"
has "the alert says the generation thread looks dead and that it will restart" "ALERT coder-mac: the generation thread looks dead (3 probes in a row); checking readiness each tick, restarting if it stays silent (CODER_LIVE_RESTART=1)" "$LOGF"
expect "and Sam is notified once" 1 "$NOTIFIES"
case "$NOTE" in *"restarts it unless it answers again"*) expect "the notification says it restarts" ok ok ;; *) expect "the notification says it restarts" ok "$NOTE" ;; esac
# declared dead: readiness is needed again, so the next ticks are plain failed probes until the server answers or is restarted
CODER_API_URL=$DEAD_URL; tick; expect "dead: the readiness completion fails, coder_up stays down" "1/0" "$?/$CODER_READY"
CODER_API_URL=$LIVE_URL; echo ok > "$tmp/ctl"; tick; expect "dead then answering again: the readiness completion passes, up" "0/1/0" "$?/$CODER_READY/$CODER_LIVE_DEAD"

# the default, alert only: the same three failures log and notify, and leave the server alone
reset; echo hang > "$tmp/ctl"
for _ in 1 2 3; do CODER_LIVE_NEXT=0; tick; rc=$?; done
expect "alert-only: the third failure leaves coder_up up and the server ready" "0/1/3" "$rc/$CODER_READY/$CODER_LIVE_FAILS"
has "alert-only: the alert says it is not restarted" "ALERT coder-mac: the generation thread looks dead (3 probes in a row); the server is left running, not restarted (CODER_LIVE_RESTART=1 would restart it)" "$LOGF"
case "$NOTE" in *"NOT being restarted"*) expect "alert-only: the notification says it is NOT restarted" ok ok ;; *) expect "alert-only: the notification says it is NOT restarted" ok "$NOTE" ;; esac
expect "alert-only: Sam is notified once" 1 "$NOTIFIES"
for _ in 4 5; do CODER_LIVE_NEXT=0; tick; rc=$?; done
expect "alert-only: later failures keep counting and keep the server up" "0/1/5" "$rc/$CODER_READY/$CODER_LIVE_FAILS"
expect "alert-only: and the alert is not repeated" "1/1" "$(grep -c 'ALERT coder-mac' "$LOGF")/$NOTIFIES"
echo ok > "$tmp/ctl"; CODER_LIVE_NEXT=0; tick
expect "alert-only: an answer ends the streak, and a later one alerts afresh" "0" "$CODER_LIVE_FAILS"
echo hang > "$tmp/ctl"; for _ in 1 2 3; do CODER_LIVE_NEXT=0; tick; done
expect "alert-only: the next streak alerts again" "2/2" "$(grep -c 'ALERT coder-mac' "$LOGF")/$NOTIFIES"
# the process never goes back to the readiness check without CODER_LIVE_RESTART=1
expect "alert-only: never sets CODER_LIVE_DEAD" 0 "$CODER_LIVE_DEAD"

# a probe that fails twice and then answers resets the count
reset; echo hang > "$tmp/ctl"; CODER_LIVE_NEXT=0; tick; CODER_LIVE_NEXT=0; tick
echo ok > "$tmp/ctl"; CODER_LIVE_NEXT=0; tick; expect "an answer after two failures resets the count" "0/0" "$?/$CODER_LIVE_FAILS"
has "and says so" "answers again after 2 failed" "$LOGF"
echo hang > "$tmp/ctl"; CODER_LIVE_NEXT=0; tick; CODER_LIVE_NEXT=0; tick
expect "two more failures after the reset do not declare it dead" "2/1" "$CODER_LIVE_FAILS/$CODER_READY"

# a busy server: the probe timed out while the process was using CPU, so it is generating, not dead
reset; CODER_LIVE_RESTART=1; echo hang > "$tmp/ctl"; CPU_A=100; CPU_B=130
for _ in 1 2 3 4; do CODER_LIVE_NEXT=0; tick; done
expect "a timeout with CPU use is never counted" "0/1" "$CODER_LIVE_FAILS/$CODER_READY"
has "and is logged as busy" "used 30s of CPU meanwhile: busy, not counted" "$LOGF"
# failures must be in a row: a busy probe between two failures ends the streak
for mode in 0 1; do
  reset; CODER_LIVE_RESTART=$mode; echo hang > "$tmp/ctl"
  for step in flat busy flat busy flat; do
    if [ "$step" = busy ]; then CPU_A=100; CPU_B=130; else CPU_A=100; CPU_B=100; fi
    CODER_LIVE_NEXT=0; tick
  done
  expect "fail, busy, fail, busy, fail does not trip (restart=$mode)" "1/1/0" "$CODER_LIVE_FAILS/$CODER_READY/$(grep -c 'ALERT coder-mac' "$LOGF")"
done
# a little CPU (below the busy threshold) does not excuse it
reset; echo hang > "$tmp/ctl"; CPU_A=100; CPU_B=102; CODER_LIVE_NEXT=0; tick
expect "a timeout with only 2 s of CPU is counted" 1 "$CODER_LIVE_FAILS"
# no CPU reading: the bound and the threshold are the guard, so it counts
reset; echo hang > "$tmp/ctl"; CPU_A=""; CPU_B=""; CODER_LIVE_NEXT=0; tick
expect "a timeout with no CPU reading is counted" 1 "$CODER_LIVE_FAILS"

# the knobs
reset; echo hang > "$tmp/ctl"; CODER_LIVE_EVERY=0; CODER_LIVE_NEXT=0; tick; expect "CODER_LIVE_EVERY=0 turns the probe off" "0/0" "$?/$(requests)"
reset; echo hang > "$tmp/ctl"; CODER_LIVE_FAILS_MAX=1; for _ in 1 2; do CODER_LIVE_NEXT=0; tick; done
expect "a threshold below 3 is raised to 3 (two failures do not declare it dead)" "2/1" "$CODER_LIVE_FAILS/$CODER_READY"
reset; echo hang > "$tmp/ctl"; CODER_LIVE_EVERY=abc; CODER_LIVE_NEXT=0; t0=$SECONDS; tick; t1=$SECONDS; expect "a non-number cadence falls back to 300 s" 1 "$(cadence_ok 300)"
reset; CODER_LIVE_TIMEOUT=2; echo hang > "$tmp/ctl"; CODER_LIVE_NEXT=0; t0=$SECONDS; tick; el=$((SECONDS - t0))
expect "the probe is bounded by CODER_LIVE_TIMEOUT (2 s here), not by the stub's 60 s hang" 1 "$([ "$el" -ge 2 ] && [ "$el" -lt 30 ] && echo 1 || echo 0)"

# restart mode, after the server is declared dead: the readiness completions are what ensure_mlx counts toward the reap, so the
# same busy test applies to them; a fresh spawn is loading (it uses CPU too) and is protected by the load deadline, not by it
reset; CODER_LIVE_RESTART=1; CODER_READY=0; CODER_LIVE_DEAD=1; echo hang > "$tmp/ctl"; CPU_A=100; CPU_B=140
tick; expect "dead, readiness probe times out while the server uses CPU: not failed" "0/0" "$?/$CODER_READY"
has "dead, busy readiness: logged" "coder-mac readiness probe got no answer in 1s, but the server used 40s of CPU meanwhile: busy, not counted" "$LOGF"
CPU_B=100; tick; expect "dead, readiness probe times out with the CPU flat: failed" "1/0" "$?/$CODER_READY"
reset; CODER_LIVE_RESTART=1; CODER_READY=0; CODER_LIVE_DEAD=0; echo hang > "$tmp/ctl"; CPU_A=100; CPU_B=140
tick; expect "a fresh spawn that is loading (CPU busy, no answer yet) is not excused: failed" "1/0" "$?/$CODER_READY"

# --- the whole path through ensure_mlx: how many ticks from the first failed probe to the restart ----------
# Three liveness failures (a cadence apart in production, forced due here), then the readiness completion fails each tick and
# ensure_mlx's probe-failure streak (PROBE_FAILS_MAX) restarts the server on the third.
MIN_FREE_GB=6; PROBE_FAILS_MAX=3
lsof() { return 0; }          # the port is held
mem_ok() { return 0; }
STARTED=0; startfn() { STARTED=$((STARTED+1)); }
etick() { CODER_LIVE_NEXT=0; ensure_mlx 8085 coder-mac T_PID T_DL startfn 50 coder_up coder_declared_dead; }
reset; CODER_LIVE_RESTART=1; T_PID=0; T_DL=0; T_PROBE_FAILS=0; echo hang > "$tmp/ctl"
etick; etick
expect "ensure_mlx: two failed liveness probes: no restart" "0/0" "$STARTED/$T_PROBE_FAILS"
etick
expect "ensure_mlx: the third declares it dead: the first failed probe of the streak, no restart yet" "0/1" "$STARTED/$T_PROBE_FAILS"
CODER_API_URL=$DEAD_URL; etick
expect "ensure_mlx: second failed readiness probe: no restart" "0/2" "$STARTED/$T_PROBE_FAILS"
etick
expect "ensure_mlx: third failed probe in a row restarts coder-mac" "1/0" "$STARTED/$T_PROBE_FAILS"
# a healthy server never reaches startfn however many probes pass
reset; T_PID=0; T_DL=0; T_PROBE_FAILS=0; STARTED=0; CODER_API_URL=$LIVE_URL; echo ok > "$tmp/ctl"
for _ in 1 2 3 4 5; do etick; done
expect "ensure_mlx: a healthy server is never restarted" "0/5" "$STARTED/$(requests)"
# the memory floor must not count the old server against its replacement. mem_ok here is not a pass-through: it fails while
# the stand-in for the hung server (a sleep, ~45 GB in real life) is alive, and the start fn frees it as the real reap does.
sleep 300 >/dev/null 2>&1 & DEADPID=$!
mem_ok() { kill -0 "$DEADPID" 2>/dev/null && return 1; return 0; }
startfn() { STARTED=$((STARTED+1)); kill "$DEADPID" 2>/dev/null; wait "$DEADPID" 2>/dev/null; }
hold() { lsof() { return 0; }; }; free_port() { lsof() { return 1; }; }
reset; CODER_READY=0; CODER_LIVE_DEAD=1; CODER_API_URL=$DEAD_URL; T_PID=0; T_DL=0; T_PROBE_FAILS=0; STARTED=0; hold
etick; etick
expect "memory floor: a server declared dead, port held: no restart before the third failed probe" "0/2" "$STARTED/$T_PROBE_FAILS"
etick
expect "memory floor: the third failed probe restarts the declared-dead server although mem_ok fails while the old server lives" "1/0" "$STARTED/$T_PROBE_FAILS"
expect "memory floor: and the old server is the one that was reaped" 1 "$(kill -0 "$DEADPID" 2>/dev/null && echo 0 || echo 1)"
# the floor still guards a respawn when nothing of this slot is running (the stand-in for memory still held is the live sleep)
sleep 300 >/dev/null 2>&1 & DEADPID=$!
reset; CODER_READY=0; CODER_API_URL=$DEAD_URL; T_PID=0; T_DL=0; T_PROBE_FAILS=0; STARTED=0; free_port
etick
expect "memory floor: port free and no live pid: memory short still defers the respawn" "0" "$STARTED"
has "memory floor: and says so" "coder-mac down; reclaimable RAM < 50G" "$LOGF"
# a recorded pid still alive past its load budget is the server about to be reaped: the floor does not count it either
reset; CODER_READY=0; CODER_API_URL=$DEAD_URL; T_PID=$DEADPID; T_DL=1; T_PROBE_FAILS=0; STARTED=0; free_port
etick
expect "memory floor: a live pid past its budget (port not held) is restarted though mem_ok fails" "1" "$STARTED"

# a busy, healthy server misses its 5 s /v1/models probe: the port is held, but nothing declared it dead, so the floor holds
sleep 300 >/dev/null 2>&1 & DEADPID=$!
up() { return 1; }
reset; T_PID=0; T_DL=0; T_PROBE_FAILS=0; STARTED=0; hold
etick; etick; etick
expect "floor holds for a healthy server that misses probes (default config, port held, mem_ok fails): not restarted" "0/0" "$STARTED/$T_PROBE_FAILS"
has "and the deferral is logged" "coder-mac down; reclaimable RAM < 50G — deferring respawn (memory backstop)" "$LOGF"
expect "and the server it would have reaped is still alive" 1 "$(kill -0 "$DEADPID" 2>/dev/null && echo 1 || echo 0)"
# the recorded pid is alive, but its load deadline was cleared when it came up: that is not a stuck load either
reset; T_PID=$DEADPID; T_DL=0; T_PROBE_FAILS=0; STARTED=0; hold
etick; etick; etick
expect "floor holds when the recorded pid is alive with no load deadline (a served-then-busy server)" 0 "$STARTED"
# declared dead (restart mode): the same three misses do restart it
reset; CODER_LIVE_DEAD=1; T_PID=0; T_DL=0; T_PROBE_FAILS=0; STARTED=0; hold
etick; etick; etick
expect "declared dead: the floor is skipped and the third miss restarts it" 1 "$STARTED"
# vision-mac and reason-mac declare nothing: a held port never skips their floor
sleep 300 >/dev/null 2>&1 & DEADPID=$!
vprobe() { return 1; }
reset; V_PID=0; V_DL=0; V_PROBE_FAILS=0; STARTED=0; hold; LOGF2=$LOGF
for _ in 1 2 3; do ensure_mlx 8083 vision-mac V_PID V_DL startfn 6 vprobe; done
expect "vision-mac: port held, floor failing, three misses: deferred" 0 "$STARTED"
has "vision-mac: the deferral is logged" "vision-mac down; reclaimable RAM < 6G — deferring respawn (memory backstop)" "$LOGF"
kill "$DEADPID" 2>/dev/null; wait "$DEADPID" 2>/dev/null
for _ in 1 2 3; do ensure_mlx 8083 vision-mac V_PID V_DL startfn 6 vprobe; done
expect "vision-mac: with the floor met the same misses do restart it" 1 "$STARTED"

finished=1
[ "$fails" -eq 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
