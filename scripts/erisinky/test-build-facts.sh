#!/bin/bash
# Offline test for build-facts.sh (bead gj36.3.3, RDR-017 P2): a throwaway git repo
# with a fake Cargo.lock and a fake binary, stub rustc/cargo (no cargo build, no
# engine run), real git/shasum/xcrun/ld/pkgutil. The script runs under /bin/bash
# (3.2 on macOS), which is what its shebang gets.
# Usage: bash scripts/erisinky/test-build-facts.sh   (~10 s). BUILD_FACTS=<path>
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
# refused NAME RC OUT ERR PATTERN: non-zero exit, nothing on stdout, message matches PATTERN
refused() {
  if [ "$2" -ne 0 ] && [ ! -s "$3" ] && grep -q -- "$5" "$4"; then ok "$1"
  else fail "$1: rc=$2 stdout=[$(head -c 100 "$3")] stderr=[$(head -c 200 "$4")] (want /$5/)"; fi
}

[ -f "$bf" ] || { echo "FAIL build-facts.sh not found at $bf"; exit 1; }
[ -f "$schema" ] || { echo "FAIL schema not found at $schema"; exit 1; }

# stub toolchain: deterministic, multi-line rustc -vV, each tool reports its cwd so a
# run outside the worktree shows (rust-toolchain.toml is picked by cwd)
stubs="$tmp/stubs"; mkdir "$stubs"
cat > "$stubs/rustc" <<'EOF'
#!/bin/sh
printf 'rustc 1.95.0 (stub 2026-01-01)\nbinary: rustc\nhost: aarch64-apple-darwin\npwd: %s\n' "$PWD"
EOF
cat > "$stubs/cargo" <<'EOF'
#!/bin/sh
echo "cargo 1.95.0 (stub 2026-01-01) pwd: $PWD"
EOF
# a stat that is wrong for BSD use, ahead of the real one: only an absolute /usr/bin/stat passes
cat > "$stubs/stat" <<'EOF'
#!/bin/sh
echo "stub stat: GNU-style, -f means --file-system" >&2
exit 1
EOF
chmod +x "$stubs/rustc" "$stubs/cargo" "$stubs/stat"

# throwaway repo with a committed Cargo.lock, a tracked source file; the fake binary
# sits under the target dir, where a real build puts it
repo="$tmp/repo"; mkdir "$repo"
git="git -C $repo -c user.name=t -c user.email=t@t -c commit.gpgsign=false"
$git init -q . || { echo "FAIL git init"; exit 1; }
printf '# fake lock\nversion = 3\n' > "$repo/Cargo.lock"
printf 'fn main() {}\n' > "$repo/main.rs"
$git add Cargo.lock main.rs && $git commit -q -m init || { echo "FAIL git commit"; exit 1; }
tgt="$tmp/tgt"; mkdir -p "$tgt/release"
bin="$tgt/release/inkling"
printf 'not a real mach-o\0\1\2 padding padding\n' > "$bin"
repo_phys=$(cd "$repo" && pwd -P)

export RUSTFLAGS='-C link-arg=-Wl,-S --remap-path-prefix=/x=/y'
export ERISINKY_COMMIT=0123456789abcdef0123456789abcdef01234567
export CARGO_TARGET_DIR="$tgt"
unset CARGO_ENCODED_RUSTFLAGS CARGO_BUILD_RUSTFLAGS
run() { PATH="$stubs:$PATH" /bin/bash "$bf" "$@"; }

# 1. a run on the clean tree
run --worktree "$repo" --binary "$bin" > "$tmp/o1" 2> "$tmp/e1"; rc=$?
expect "clean run exits 0" 0 "$rc"
j="$tmp/o1"
if python3 -I -c 'import json,sys; assert isinstance(json.load(open(sys.argv[1])), dict)' "$j" 2>/dev/null; then
  ok "stdout is one valid JSON object"
else fail "stdout is not a JSON object: $(head -c 300 "$j")"; fi
expect "exact key set" \
  "binary,cargo_V,cargo_lock_sha256,clean,clt_pkg_version,commit,erisinky_commit,host,ld_v,macos_sdk,rustc_vV,rustflags,target_dir,worktree" \
  "$(jget "$j" "','.join(sorted(j))")"
expect "binary.sha256 matches shasum" "$(shasum -a 256 "$bin" | cut -d' ' -f1)" "$(jget "$j" "j['binary']['sha256']")"
expect "binary.size matches byte count (integer), with a GNU-style stat first on PATH" "$(wc -c < "$bin" | tr -d ' ')|int" "$(jget "$j" "str(j['binary']['size'])+'|'+type(j['binary']['size']).__name__")"
expect "binary.path is the path given" "$bin" "$(jget "$j" "j['binary']['path']")"
expect "binary keys" "path,sha256,size" "$(jget "$j" "','.join(sorted(j['binary']))")"
expect "commit equals git rev-parse HEAD" "$($git rev-parse HEAD)" "$(jget "$j" "j['commit']")"
expect "worktree is the physical path of --worktree" "$repo_phys" "$(jget "$j" "j['worktree']")"
expect "clean is true on a clean tree" True "$(jget "$j" "j['clean']")"
expect "cargo_lock_sha256 matches shasum" "$(shasum -a 256 "$repo/Cargo.lock" | cut -d' ' -f1)" "$(jget "$j" "j['cargo_lock_sha256']")"
expect "rustc_vV is the full multi-line output" 4 "$(jget "$j" "len(j['rustc_vV'].split(chr(10)))")"
expect "rustc_vV first line" "rustc 1.95.0 (stub 2026-01-01)" "$(jget "$j" "j['rustc_vV'].split(chr(10))[0]")"
expect "rustc runs inside the worktree" "pwd: $repo_phys" "$(jget "$j" "j['rustc_vV'].split(chr(10))[3]")"
expect "cargo runs inside the worktree" "cargo 1.95.0 (stub 2026-01-01) pwd: $repo_phys" "$(jget "$j" "j['cargo_V']")"
expect "rustflags recorded as given" "$RUSTFLAGS" "$(jget "$j" "j['rustflags']")"
expect "target_dir from CARGO_TARGET_DIR" "$CARGO_TARGET_DIR" "$(jget "$j" "j['target_dir']")"
expect "erisinky_commit from env" "$ERISINKY_COMMIT" "$(jget "$j" "j['erisinky_commit']")"
expect "host is the LocalHostName" "$(scutil --get LocalHostName 2>/dev/null || hostname -s)" "$(jget "$j" "j['host']")"
expect "macos_sdk is xcrun --show-sdk-version" "$(xcrun --show-sdk-version)" "$(jget "$j" "j['macos_sdk']")"
expect "ld_v is the full ld -v output" "$(ld -v 2>&1)" "$(jget "$j" "j['ld_v']")"
expect "clt_pkg_version is pkgutil's version line" \
  "$(pkgutil --pkg-info=com.apple.pkg.CLTools_Executables | sed -n 's/^version: //p')" "$(jget "$j" "j['clt_pkg_version']")"

# 2. every field that has a counterpart in the manifest schema's build object uses its name and format
python3 -I - "$schema" "$j" > "$tmp/schemacheck" 2>&1 <<'PY'
import json, re, sys
schema = json.load(open(sys.argv[1]))["definitions"]["build"]["properties"]
j = json.load(open(sys.argv[2]))
not_in_build = {"host", "clean", "rustflags", "erisinky_commit", "binary", "worktree"}  # inputs add-source-build maps
bad = []
for k, v in j.items():
    if k in not_in_build:
        continue
    if k not in schema:
        bad.append(f"{k}: not a build property")
        continue
    p = schema[k]
    if "pattern" in p and not re.fullmatch(p["pattern"], v):
        bad.append(f"{k}: does not match {p['pattern']}")
    if p.get("minLength") and len(v) < p["minLength"]:
        bad.append(f"{k}: shorter than minLength")
print("; ".join(bad) if bad else "conformant")
PY
expect "build-object fields match the schema's names and patterns" conformant "$(cat "$tmp/schemacheck")"

# 3. host: scutil's LocalHostName wins, hostname -s is the fallback
hs="$tmp/hoststubs"; mkdir "$hs"
printf '#!/bin/sh\necho stub-local-host\n' > "$hs/scutil"; chmod +x "$hs/scutil"
PATH="$hs:$stubs:$PATH" /bin/bash "$bf" --worktree "$repo" --binary "$bin" > "$tmp/o12" 2>/dev/null
expect "host is scutil --get LocalHostName when it answers" stub-local-host "$(jget "$tmp/o12" "j['host']")"
printf '#!/bin/sh\nexit 1\n' > "$hs/scutil"
PATH="$hs:$stubs:$PATH" /bin/bash "$bf" --worktree "$repo" --binary "$bin" > "$tmp/o13" 2>/dev/null
expect "host falls back to hostname -s when scutil fails" "$(hostname -s)" "$(jget "$tmp/o13" "j['host']")"

# 4. a modified tracked file makes the tree dirty
echo '// edit' >> "$repo/main.rs"
run --worktree "$repo" --binary "$bin" > "$tmp/o2" 2> "$tmp/e2"; rc=$?
expect "dirty run exits 0" 0 "$rc"
expect "clean is false after a tracked file is modified" False "$(jget "$tmp/o2" "j['clean']")"
$git checkout -q -- main.rs
echo stray > "$repo/untracked.txt"
run --worktree "$repo" --binary "$bin" > "$tmp/o3" 2>/dev/null
expect "clean is false with an untracked file" False "$(jget "$tmp/o3" "j['clean']")"
# a user's status.showUntrackedFiles=no must not hide it (the config reaches git through the environment)
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=status.showUntrackedFiles GIT_CONFIG_VALUE_0=no \
  run --worktree "$repo" --binary "$bin" > "$tmp/o14" 2>/dev/null
expect "clean is false with an untracked file although status.showUntrackedFiles=no" False "$(jget "$tmp/o14" "j['clean']")"
rm "$repo/untracked.txt"

# 5. a missing binary is an error, with nothing on stdout
run --worktree "$repo" --binary "$tgt/release/does-not-exist" > "$tmp/o4" 2> "$tmp/e4"; rc=$?
refused "missing binary: non-zero, no stdout, 'binary not found: <path>'" "$rc" "$tmp/o4" "$tmp/e4" 'binary not found: .*does-not-exist'
# a symlink would give the link's own size next to the target's hash: refuse it
ln -s "$bin" "$tgt/release/linkbin"
run --worktree "$repo" --binary "$tgt/release/linkbin" > "$tmp/o15" 2> "$tmp/e15"; rc=$?
refused "symlinked binary: non-zero, no stdout, says symlink" "$rc" "$tmp/o15" "$tmp/e15" 'symlink'
rm "$tgt/release/linkbin"
run --worktree "$repo" --binary "$tgt/release" > "$tmp/o16" 2> "$tmp/e16"; rc=$?
refused "directory as binary: non-zero, no stdout, 'not a regular file'" "$rc" "$tmp/o16" "$tmp/e16" 'not a regular file'

# 6. a missing tool is an error that names the tool; no empty field is written
nr="$tmp/norustc"; mkdir "$nr"
for t in git shasum xcrun ld pkgutil python3 hostname cargo bash sed cut tr head grep dirname basename; do
  p=$(PATH="$stubs:$PATH" command -v "$t") && ln -s "$p" "$nr/$t"
done
PATH="$nr" /bin/bash "$bf" --worktree "$repo" --binary "$bin" > "$tmp/o5" 2> "$tmp/e5"; rc=$?
refused "missing rustc: non-zero, no stdout, 'required tool not found on PATH: rustc'" "$rc" "$tmp/o5" "$tmp/e5" 'required tool not found on PATH: rustc'

# 7. not a worktree: a plain directory, a subdirectory of a repo, no Cargo.lock, a SHA-256 repo
mkdir "$tmp/plain"; cp "$repo/Cargo.lock" "$tmp/plain/Cargo.lock"
run --worktree "$tmp/plain" --binary "$bin" > "$tmp/o6" 2>"$tmp/e6"; rc=$?
refused "non-git directory: non-zero, no stdout, 'not a git worktree'" "$rc" "$tmp/o6" "$tmp/e6" 'not a git worktree'
mkdir "$repo/sub"; cp "$repo/Cargo.lock" "$repo/sub/Cargo.lock"
run --worktree "$repo/sub" --binary "$bin" > "$tmp/o17" 2>"$tmp/e17"; rc=$?
refused "subdirectory of a repo: non-zero, no stdout, 'not the top level'" "$rc" "$tmp/o17" "$tmp/e17" 'not the top level'
rm -r "$repo/sub"
$git rm -q --cached Cargo.lock && mv "$repo/Cargo.lock" "$tmp/Cargo.lock.bak"
run --worktree "$repo" --binary "$bin" > "$tmp/o7" 2>"$tmp/e7"; rc=$?
refused "missing Cargo.lock: non-zero, no stdout, 'Cargo.lock not found'" "$rc" "$tmp/o7" "$tmp/e7" 'Cargo.lock not found'
mv "$tmp/Cargo.lock.bak" "$repo/Cargo.lock"; $git add Cargo.lock
sha2="$tmp/sha2"; mkdir "$sha2"
if git -C "$sha2" init -q --object-format=sha256 2>/dev/null; then
  printf '# fake lock\nversion = 3\n' > "$sha2/Cargo.lock"
  git -C "$sha2" add Cargo.lock
  git -C "$sha2" -c user.name=t -c user.email=t@t -c commit.gpgsign=false commit -q -m init
  run --worktree "$sha2" --binary "$bin" > "$tmp/o11" 2>"$tmp/e11"; rc=$?
  refused "64-hex HEAD: non-zero, no stdout, '40-hex'" "$rc" "$tmp/o11" "$tmp/e11" '40-hex'
else
  fail "this git cannot make a sha256 repo; the 40-hex check is untested"
fi

# 8. RUSTFLAGS must be the whole truth: any other source of rustflags is refused
CARGO_ENCODED_RUSTFLAGS='-Cfoo' run --worktree "$repo" --binary "$bin" > "$tmp/o18" 2>"$tmp/e18"; rc=$?
refused "CARGO_ENCODED_RUSTFLAGS set: non-zero, no stdout, names it" "$rc" "$tmp/o18" "$tmp/e18" 'CARGO_ENCODED_RUSTFLAGS'
CARGO_BUILD_RUSTFLAGS='-Cfoo' run --worktree "$repo" --binary "$bin" > "$tmp/o19" 2>"$tmp/e19"; rc=$?
refused "CARGO_BUILD_RUSTFLAGS set: non-zero, no stdout, names it" "$rc" "$tmp/o19" "$tmp/e19" 'CARGO_BUILD_RUSTFLAGS'
mkdir "$repo/.cargo"
printf '[build]\nrustflags = ["-C", "link-arg=-x"]\n' > "$repo/.cargo/config.toml"
run --worktree "$repo" --binary "$bin" > "$tmp/o20" 2>"$tmp/e20"; rc=$?
refused ".cargo/config.toml with rustflags: non-zero, no stdout, names the file" "$rc" "$tmp/o20" "$tmp/e20" '\.cargo/config\.toml'
rm "$repo/.cargo/config.toml"
printf '[target.aarch64-apple-darwin]\nrustflags = ["-C", "link-arg=-x"]\n' > "$repo/.cargo/config"
run --worktree "$repo" --binary "$bin" > "$tmp/o21" 2>"$tmp/e21"; rc=$?
refused ".cargo/config (legacy name) with rustflags: non-zero, no stdout, names the file" "$rc" "$tmp/o21" "$tmp/e21" '\.cargo/config$'
rm "$repo/.cargo/config"
printf '# rustflags = ["-C", "x"]\n[net]\nretry = 2\n' > "$repo/.cargo/config.toml"
run --worktree "$repo" --binary "$bin" > "$tmp/o22" 2>"$tmp/e22"; rc=$?
expect ".cargo/config.toml without a rustflags key (only a comment) is accepted" 0 "$rc"
rm -r "$repo/.cargo"

# 9. target_dir: absolute, existing, and the binary lies under it
CARGO_TARGET_DIR=rel/target run --worktree "$repo" --binary "$bin" > "$tmp/o23" 2>"$tmp/e23"; rc=$?
refused "relative CARGO_TARGET_DIR: non-zero, no stdout, says relative" "$rc" "$tmp/o23" "$tmp/e23" 'relative'
mkdir "$tmp/other"
run --worktree "$repo" --binary "$bin" --target-dir "$tmp/other" > "$tmp/o24" 2>"$tmp/e24"; rc=$?
refused "binary outside target_dir: non-zero, no stdout, 'not under'" "$rc" "$tmp/o24" "$tmp/e24" 'not under'
mkdir -p "$tmp/tgt-evil/release"; cp "$bin" "$tmp/tgt-evil/release/inkling"
run --worktree "$repo" --binary "$tmp/tgt-evil/release/inkling" > "$tmp/o25" 2>"$tmp/e25"; rc=$?
refused "binary in a sibling dir sharing the target_dir prefix: refused" "$rc" "$tmp/o25" "$tmp/e25" 'not under'
run --worktree "$repo" --binary "$bin" --target-dir "$tgt/release/.." > "$tmp/o26" 2>"$tmp/e26"; rc=$?
expect "target_dir spelled with .. still contains the binary (physical compare)" 0 "$rc"
ln -s "$tgt" "$tmp/tgt-link"
run --worktree "$repo" --binary "$bin" --target-dir "$tmp/tgt-link" > "$tmp/o29" 2>"$tmp/e29"; rc=$?
expect "target_dir that is a symlink to the real target dir contains the binary" 0 "$rc"
run --worktree "$repo" --binary "$bin" --target-dir "$tmp/nodir" > "$tmp/o27" 2>"$tmp/e27"; rc=$?
refused "target_dir that does not exist: non-zero, no stdout" "$rc" "$tmp/o27" "$tmp/e27" 'target dir not found'

# 9b. worktree is the physical path: a symlinked or ..-spelled --worktree reports the same realpath
ln -s "$repo" "$tmp/repo-link"
run --worktree "$tmp/repo-link" --binary "$bin" > "$tmp/o30" 2>"$tmp/e30"; rc=$?
expect "symlinked --worktree: exit 0 and worktree is the physical path" "0|$repo_phys" "$rc|$(jget "$tmp/o30" "j['worktree']")"

# 10. paths that begin with a dash, and a relative binary path
cwd="$tmp/cwd"; mkdir "$cwd"; cp "$bin" "$cwd/-dashbin"; cp -R "$repo" "$cwd/-wt"
( cd "$cwd" && unset CARGO_TARGET_DIR && run --worktree -wt --binary -dashbin > "$tmp/o28" 2>"$tmp/e28" ); rc=$?
expect "leading-dash worktree and binary: exit 0" 0 "$rc"
expect "leading-dash binary: sha256 and absolute path" "$(shasum -a 256 "$bin" | cut -d' ' -f1)|$cwd/-dashbin" "$(jget "$tmp/o28" "j['binary']['sha256']+'|'+j['binary']['path']")"

# 11. defaults and overrides
run --worktree "$repo" > "$tmp/o8" 2>/dev/null; rc=$?
expect "default binary is target_dir/release/inkling" "0|$bin" "$rc|$(jget "$tmp/o8" "j['binary']['path']")"
run --worktree "$repo" --target-dir "$tmp/tgt-evil" > "$tmp/o9" 2>/dev/null
expect "--target-dir overrides CARGO_TARGET_DIR" "$tmp/tgt-evil" "$(jget "$tmp/o9" "j['target_dir']")"
( unset RUSTFLAGS ERISINKY_COMMIT CARGO_TARGET_DIR; run --worktree "$repo" --binary "$bin" > "$tmp/o10" 2>/dev/null )
expect "unset RUSTFLAGS, ERISINKY_COMMIT and target dir are null" "None|None|None" "$(jget "$tmp/o10" "str(j['rustflags'])+'|'+str(j['erisinky_commit'])+'|'+str(j['target_dir'])")"

[ "$fails" -eq 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
