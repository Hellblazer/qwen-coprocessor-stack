#!/bin/bash
# Offline test for build-facts.sh (bead gj36.3.3, RDR-017 P2): a throwaway git repo
# with a fake Cargo.lock and a fake binary, stub rustc/cargo (no cargo build, no
# engine run), real git/shasum/xcrun/ld/pkgutil.
# Usage: bash scripts/erisinky/test-build-facts.sh   (~5 s). BUILD_FACTS=<path>
# points it at another copy of the script (used to run mutations). Exits non-zero
# if any case is wrong.
set -u
here=$(cd "$(dirname "$0")" && pwd)
bf=${BUILD_FACTS:-$here/build-facts.sh}
schema="$here/../../models/manifest.schema.json"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
fails=0
ok()   { echo "ok   $1"; }
fail() { echo "FAIL $1"; fails=$((fails+1)); }
expect() { if [ "$2" = "$3" ]; then ok "$1"; else fail "$1: want [$2] got [$3]"; fi; }
# jget FILE EXPR: evaluate a python expression on the parsed JSON `j`; print its value
jget() { python3 -I -c 'import json,sys; j=json.load(open(sys.argv[1])); print(eval(sys.argv[2]))' "$1" "$2" 2>&1; }

[ -f "$bf" ] || { echo "FAIL build-facts.sh not found at $bf"; exit 1; }
[ -f "$schema" ] || { echo "FAIL schema not found at $schema"; exit 1; }

# stub toolchain: deterministic, multi-line rustc -vV so newline escaping is exercised
stubs="$tmp/stubs"; mkdir "$stubs"
cat > "$stubs/rustc" <<'EOF'
#!/bin/sh
printf 'rustc 1.95.0 (stub 2026-01-01)\nbinary: rustc\nhost: aarch64-apple-darwin\n'
EOF
cat > "$stubs/cargo" <<'EOF'
#!/bin/sh
echo 'cargo 1.95.0 (stub 2026-01-01)'
EOF
chmod +x "$stubs/rustc" "$stubs/cargo"

# throwaway repo with a committed Cargo.lock, a tracked source file and a fake binary
repo="$tmp/repo"; mkdir "$repo"
git="git -C $repo -c user.name=t -c user.email=t@t -c commit.gpgsign=false"
$git init -q . || { echo "FAIL git init"; exit 1; }
printf '# fake lock\nversion = 3\n' > "$repo/Cargo.lock"
printf 'fn main() {}\n' > "$repo/main.rs"
$git add Cargo.lock main.rs && $git commit -q -m init || { echo "FAIL git commit"; exit 1; }
bin="$tmp/fakebin/inkling"; mkdir "$tmp/fakebin"
printf 'not a real mach-o\0\1\2 padding padding\n' > "$bin"

export RUSTFLAGS='-C link-arg=-Wl,-S --remap-path-prefix=/x=/y'
export ERISINKY_COMMIT=0123456789abcdef0123456789abcdef01234567
export CARGO_TARGET_DIR=/tmp/erisinky-build/target
run() { PATH="$stubs:$PATH" bash "$bf" "$@"; }

# 1. a run on the clean tree
run --worktree "$repo" --binary "$bin" > "$tmp/o1" 2> "$tmp/e1"; rc=$?
expect "clean run exits 0" 0 "$rc"
j="$tmp/o1"
if python3 -I -c 'import json,sys; assert isinstance(json.load(open(sys.argv[1])), dict)' "$j" 2>/dev/null; then
  ok "stdout is one valid JSON object"
else fail "stdout is not a JSON object: $(head -c 300 "$j")"; fi
expect "exact key set" \
  "binary,cargo_V,cargo_lock_sha256,clean,clt_pkg_version,commit,erisinky_commit,host,ld_v,macos_sdk,rustc_vV,rustflags,target_dir" \
  "$(jget "$j" "','.join(sorted(j))")"
expect "binary.sha256 matches shasum" "$(shasum -a 256 "$bin" | cut -d' ' -f1)" "$(jget "$j" "j['binary']['sha256']")"
expect "binary.size matches byte count (integer)" "$(wc -c < "$bin" | tr -d ' ')|int" "$(jget "$j" "str(j['binary']['size'])+'|'+type(j['binary']['size']).__name__")"
expect "binary.path is the path given" "$bin" "$(jget "$j" "j['binary']['path']")"
expect "binary keys" "path,sha256,size" "$(jget "$j" "','.join(sorted(j['binary']))")"
expect "commit equals git rev-parse HEAD" "$($git rev-parse HEAD)" "$(jget "$j" "j['commit']")"
expect "clean is true on a clean tree" True "$(jget "$j" "j['clean']")"
expect "cargo_lock_sha256 matches shasum" "$(shasum -a 256 "$repo/Cargo.lock" | cut -d' ' -f1)" "$(jget "$j" "j['cargo_lock_sha256']")"
expect "rustc_vV is the full multi-line output" 3 "$(jget "$j" "len(j['rustc_vV'].split(chr(10)))")"
expect "rustc_vV first line" "rustc 1.95.0 (stub 2026-01-01)" "$(jget "$j" "j['rustc_vV'].split(chr(10))[0]")"
expect "cargo_V" "cargo 1.95.0 (stub 2026-01-01)" "$(jget "$j" "j['cargo_V']")"
expect "rustflags recorded as given" "$RUSTFLAGS" "$(jget "$j" "j['rustflags']")"
expect "target_dir from CARGO_TARGET_DIR" "$CARGO_TARGET_DIR" "$(jget "$j" "j['target_dir']")"
expect "erisinky_commit from env" "$ERISINKY_COMMIT" "$(jget "$j" "j['erisinky_commit']")"
expect "host is hostname -s" "$(hostname -s)" "$(jget "$j" "j['host']")"
expect "macos_sdk is xcrun --show-sdk-version" "$(xcrun --show-sdk-version)" "$(jget "$j" "j['macos_sdk']")"
expect "ld_v is the full ld -v output" "$(ld -v 2>&1)" "$(jget "$j" "j['ld_v']")"
expect "clt_pkg_version is pkgutil's version line" \
  "$(pkgutil --pkg-info=com.apple.pkg.CLTools_Executables | sed -n 's/^version: //p')" "$(jget "$j" "j['clt_pkg_version']")"

# 2. every field that has a counterpart in the manifest schema's build object uses its name and format
python3 -I - "$schema" "$j" > "$tmp/schemacheck" 2>&1 <<'PY'
import json, re, sys
schema = json.load(open(sys.argv[1]))["definitions"]["build"]["properties"]
j = json.load(open(sys.argv[2]))
not_in_build = {"host", "clean", "rustflags", "erisinky_commit", "binary"}  # inputs add-source-build maps
bad = []
for k, v in j.items():
    if k in not_in_build:
        continue
    if k not in schema:
        bad.append(f"{k}: not a build property")
        continue
    p = schema[k]
    if "pattern" in p and not re.match(p["pattern"], v):
        bad.append(f"{k}: does not match {p['pattern']}")
    if p.get("minLength") and len(v) < p["minLength"]:
        bad.append(f"{k}: shorter than minLength")
print("; ".join(bad) if bad else "conformant")
PY
expect "build-object fields match the schema's names and patterns" conformant "$(cat "$tmp/schemacheck")"

# 3. a modified tracked file makes the tree dirty
echo '// edit' >> "$repo/main.rs"
run --worktree "$repo" --binary "$bin" > "$tmp/o2" 2> "$tmp/e2"; rc=$?
expect "dirty run exits 0" 0 "$rc"
expect "clean is false after a tracked file is modified" False "$(jget "$tmp/o2" "j['clean']")"
$git checkout -q -- main.rs
echo stray > "$repo/untracked.txt"
run --worktree "$repo" --binary "$bin" > "$tmp/o3" 2>/dev/null
expect "clean is false with an untracked file" False "$(jget "$tmp/o3" "j['clean']")"
rm "$repo/untracked.txt"

# 4. a missing binary is an error, with nothing on stdout
run --worktree "$repo" --binary "$tmp/does-not-exist" > "$tmp/o4" 2> "$tmp/e4"; rc=$?
[ "$rc" -ne 0 ] && ok "missing binary exits non-zero (rc=$rc)" || fail "missing binary exited 0"
[ ! -s "$tmp/o4" ] && ok "missing binary prints nothing on stdout" || fail "missing binary printed: $(head -c 200 "$tmp/o4")"
grep -q 'binary not found: .*does-not-exist' "$tmp/e4" && ok "missing binary message says so and names the path" || fail "message is not 'binary not found: <path>': $(cat "$tmp/e4")"

# 5. a missing tool is an error that names the tool; no empty field is written
nr="$tmp/norustc"; mkdir "$nr"
for t in git shasum xcrun ld pkgutil python3 hostname cargo bash sed cut tr head; do
  p=$(PATH="$stubs:$PATH" command -v "$t") && ln -s "$p" "$nr/$t"
done
PATH="$nr" /bin/bash "$bf" --worktree "$repo" --binary "$bin" > "$tmp/o5" 2> "$tmp/e5"; rc=$?
[ "$rc" -ne 0 ] && ok "missing rustc exits non-zero (rc=$rc)" || fail "missing rustc exited 0"
[ ! -s "$tmp/o5" ] && ok "missing rustc prints nothing on stdout" || fail "missing rustc printed: $(head -c 200 "$tmp/o5")"
grep -q 'required tool not found on PATH: rustc' "$tmp/e5" && ok "missing-tool message names rustc" || fail "message is not 'required tool not found on PATH: rustc': $(cat "$tmp/e5")"

# 6. a directory that is not a git worktree, and a worktree without Cargo.lock
mkdir "$tmp/plain"; cp "$repo/Cargo.lock" "$tmp/plain/Cargo.lock"
run --worktree "$tmp/plain" --binary "$bin" > "$tmp/o6" 2>"$tmp/e6"; rc=$?
[ "$rc" -ne 0 ] && [ ! -s "$tmp/o6" ] && grep -q 'not a git worktree' "$tmp/e6" && ok "non-git directory fails with no stdout" || fail "non-git directory: rc=$rc out=$(head -c 100 "$tmp/o6")"
$git rm -q --cached Cargo.lock && mv "$repo/Cargo.lock" "$tmp/Cargo.lock.bak"
run --worktree "$repo" --binary "$bin" > "$tmp/o7" 2>"$tmp/e7"; rc=$?
[ "$rc" -ne 0 ] && [ ! -s "$tmp/o7" ] && grep -q 'Cargo.lock not found' "$tmp/e7" && ok "missing Cargo.lock fails with no stdout" || fail "missing Cargo.lock: rc=$rc"

# 6b. a SHA-256 object-format repo gives a 64-hex HEAD, which is not a build.commit
sha2="$tmp/sha2"; mkdir "$sha2"
if git -C "$sha2" init -q --object-format=sha256 2>/dev/null; then
  printf '# fake lock\nversion = 3\n' > "$sha2/Cargo.lock"
  git -C "$sha2" add Cargo.lock
  git -C "$sha2" -c user.name=t -c user.email=t@t -c commit.gpgsign=false commit -q -m init
  run --worktree "$sha2" --binary "$bin" > "$tmp/o11" 2>"$tmp/e11"; rc=$?
  [ "$rc" -ne 0 ] && [ ! -s "$tmp/o11" ] && grep -q '40-hex' "$tmp/e11" && ok "64-hex HEAD is refused" || fail "64-hex HEAD: rc=$rc $(cat "$tmp/e11")"
else
  fail "this git cannot make a sha256 repo; the 40-hex check is untested"
fi

# 7. default binary path is <target_dir>/release/inkling
mv "$tmp/Cargo.lock.bak" "$repo/Cargo.lock"; $git add Cargo.lock
mkdir -p "$tmp/tgt/release"; cp "$bin" "$tmp/tgt/release/inkling"
CARGO_TARGET_DIR="$tmp/tgt" run --worktree "$repo" > "$tmp/o8" 2>/dev/null; rc=$?
expect "default binary is target_dir/release/inkling" "0|$tmp/tgt/release/inkling" "$rc|$(jget "$tmp/o8" "j['binary']['path']")"
run --worktree "$repo" --target-dir "$tmp/tgt" > "$tmp/o9" 2>/dev/null
expect "--target-dir overrides CARGO_TARGET_DIR" "$tmp/tgt" "$(jget "$tmp/o9" "j['target_dir']")"
( unset RUSTFLAGS ERISINKY_COMMIT; run --worktree "$repo" --binary "$bin" > "$tmp/o10" 2>/dev/null )
expect "unset RUSTFLAGS and ERISINKY_COMMIT are null" "None|None" "$(jget "$tmp/o10" "str(j['rustflags'])+'|'+str(j['erisinky_commit'])")"

[ "$fails" -eq 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
