#!/bin/bash
# build-facts.sh: print one JSON object with the facts of a phlegethon build
# (RDR-017 Item 2, bead gj36.3.3). Run it in the build worktree after the pinned
# build; `provenance.py add-source-build` reads the object. Facts only: it makes no
# pass/fail call on the RUSTFLAGS value or on which target_dir was pinned.
#
# Usage: build-facts.sh [--worktree DIR] [--binary PATH] [--target-dir DIR]
#   --worktree    the build worktree, which must be the top level of its repo (default: .)
#   --binary      the built binary: a regular file, not a symlink (default: <target-dir>/release/phlegethon)
#   --target-dir  cargo target dir, absolute (default: $CARGO_TARGET_DIR); when known,
#                 the binary must lie under it (compared with pwd -P)
# Reads RUSTFLAGS and PHLEGETHON_COMMIT from the environment; each is null when unset.
#
# Field names follow the `build` object of models/manifest.schema.json where one
# exists: macos_sdk (xcrun --show-sdk-version), clt_pkg_version (the `version:` line
# of pkgutil --pkg-info=com.apple.pkg.CLTools_Executables), rustc_vV, cargo_V,
# cargo_lock_sha256, ld_v, commit, target_dir. host, clean, rustflags,
# phlegethon_commit, worktree and binary{path,sha256,size} are inputs add-source-build maps to
# reproduced_on, link_args/remap_targets, build_env, builds[].worktree and files[0].
# worktree is the physical path (pwd -P) of --worktree: add-source-build and
# record-reproduction refuse facts whose worktree is not the --worktree they are given.
# build_command is not emitted: add-source-build owns it (decided on gj36.3.4).
#
# `rustflags` is the whole truth: cargo takes CARGO_ENCODED_RUSTFLAGS first, then
# RUSTFLAGS, then the target-specific and build rustflags from config and environment,
# so this script refuses to run when CARGO_ENCODED_RUSTFLAGS, CARGO_BUILD_RUSTFLAGS or
# any CARGO_TARGET_<TRIPLE>_RUSTFLAGS is set (even empty), or when the worktree's
# .cargo/config.toml or .cargo/config, or ${CARGO_HOME:-$HOME/.cargo}/config.toml or
# config, mentions rustflags. The check is a word match, not a TOML parse: a file that
# only contains the word (a comment-free [env] value, say) is refused too. That fails
# closed. Config files in directories above the worktree are not read; the pinned build
# uses none.
# host is `scutil --get LocalHostName`, with `hostname -s` as the fallback.
#
# Stock macOS tools only. A missing tool, a missing file or a failed probe exits
# non-zero with a message and prints nothing on stdout.
set -euo pipefail

die() { echo "build-facts: $*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || die "required tool not found on PATH: $1"; }

worktree=.
binary=
target_dir=${CARGO_TARGET_DIR:-}
while [ $# -gt 0 ]; do
  case "$1" in
    --worktree)   [ $# -ge 2 ] || die "--worktree needs a value"; worktree=$2; shift 2 ;;
    --binary)     [ $# -ge 2 ] || die "--binary needs a value"; binary=$2; shift 2 ;;
    --target-dir) [ $# -ge 2 ] || die "--target-dir needs a value"; target_dir=$2; shift 2 ;;
    -h|--help)    sed -n '2,/^set -euo/p' "$0" | sed '$d'; exit 0 ;;
    *)            die "unknown argument: $1 (see --help)" ;;
  esac
done

for t in git shasum xcrun ld pkgutil python3 hostname rustc cargo grep dirname basename; do need "$t"; done
stat_bin=/usr/bin/stat   # BSD stat: a GNU stat ahead of it on PATH takes -f as --file-system
[ -x "$stat_bin" ] || die "required tool not found: $stat_bin"

# rustflags must come from RUSTFLAGS alone
[ -z "${CARGO_ENCODED_RUSTFLAGS+x}" ] || die "CARGO_ENCODED_RUSTFLAGS is set; it overrides RUSTFLAGS, so rustflags would not be the whole truth"
[ -z "${CARGO_BUILD_RUSTFLAGS+x}" ] || die "CARGO_BUILD_RUSTFLAGS is set; rustflags would not be the whole truth"
for v in $(compgen -v | grep -E '^CARGO_TARGET_.*_RUSTFLAGS$' || true); do
  die "$v is set; the per-target rustflags override build.rustflags, so rustflags would not be the whole truth"
done

# worktree: absolute and physical from here on, so a leading dash or a symlink cannot confuse later steps
[ -d "$worktree" ] || die "worktree is not a directory: $worktree"
worktree=$(cd -- "$worktree" && pwd -P)
top=$(git -C "$worktree" rev-parse --show-toplevel) || die "not a git worktree: $worktree"
top=$(cd -- "$top" && pwd -P)
[ "$top" = "$worktree" ] || die "worktree is not the top level of its repository ($top): $worktree"
[ -f "$worktree/Cargo.lock" ] || die "Cargo.lock not found in $worktree"
cargo_home=${CARGO_HOME:-${HOME:-}/.cargo}
for f in "$worktree/.cargo/config.toml" "$worktree/.cargo/config" "$cargo_home/config.toml" "$cargo_home/config"; do
  if [ -f "$f" ] && grep -Eq '^[^#]*rustflags' "$f"; then
    die "rustflags set in cargo config, so RUSTFLAGS would not be the whole truth: $f"
  fi
done

# target dir and binary
case "$target_dir" in
  ""|/*) ;;
  *) die "target dir is relative (it must be absolute): $target_dir" ;;
esac
if [ -z "$binary" ]; then
  [ -n "$target_dir" ] || die "no --binary given and no --target-dir or CARGO_TARGET_DIR to derive it from"
  binary="$target_dir/release/phlegethon"
fi
case "$binary" in
  /*) ;;
  *) binary="$PWD/$binary" ;;
esac
[ ! -L "$binary" ] || die "binary is a symlink, so its size and hash would describe different files: $binary"
[ -e "$binary" ] || die "binary not found: $binary"
[ -f "$binary" ] || die "binary is not a regular file: $binary"
if [ -n "$target_dir" ]; then
  target_phys=$(cd -- "$target_dir" 2>/dev/null && pwd -P) || die "target dir not found: $target_dir"
  bin_dir_phys=$(cd -- "$(dirname -- "$binary")" && pwd -P)
  case "$bin_dir_phys/$(basename -- "$binary")" in
    "$target_phys"/*) ;;
    *) die "binary is not under target dir ($target_phys): $binary" ;;
  esac
fi

# git: HEAD and cleanliness. --untracked-files=all and --ignore-submodules=none keep the
# user's status.showUntrackedFiles and submodule-ignore settings from hiding changes.
g() { git --no-optional-locks -C "$worktree" "$@"; }
commit=$(g rev-parse HEAD) || die "git rev-parse HEAD failed in $worktree"
case "$commit" in
  *[!0-9a-f]*|"") die "HEAD is not a hex commit id: $commit" ;;
esac
[ "${#commit}" -eq 40 ] || die "HEAD is not a 40-hex commit id: $commit"
porcelain=$(g status --porcelain --untracked-files=all --ignore-submodules=none) || die "git status failed in $worktree"
if [ -z "$porcelain" ]; then clean=true; else clean=false; fi

# toolchain: run inside the worktree, where rust-toolchain.toml selects the version
rustc_vV=$(cd -- "$worktree" && rustc -vV) || die "rustc -vV failed"
cargo_V=$(cd -- "$worktree" && cargo -V) || die "cargo -V failed"
macos_sdk=$(xcrun --show-sdk-version) || die "xcrun --show-sdk-version failed"
ld_v=$(ld -v 2>&1) || die "ld -v failed"
clt_info=$(pkgutil --pkg-info=com.apple.pkg.CLTools_Executables 2>&1) \
  || die "Command Line Tools package com.apple.pkg.CLTools_Executables not found: $clt_info"
clt_pkg_version=$(printf '%s\n' "$clt_info" | sed -n 's/^version: //p' | head -n 1)

host=$(scutil --get LocalHostName 2>/dev/null) || host=
[ -n "$host" ] || host=$(hostname -s) || die "hostname -s failed"
cargo_lock_sha256=$(shasum -a 256 "$worktree/Cargo.lock" | cut -d' ' -f1)
bin_sha256=$(shasum -a 256 "$binary" | cut -d' ' -f1)
bin_size=$("$stat_bin" -f %z "$binary") || die "stat failed on $binary"

for v in rustc_vV cargo_V macos_sdk ld_v clt_pkg_version host cargo_lock_sha256 bin_sha256 bin_size; do
  [ -n "${!v}" ] || die "empty value for $v"
done

# JSON built by python's json module so multi-line values are escaped; unset env stays null
BF_WORKTREE=$worktree BF_HOST=$host BF_COMMIT=$commit BF_CLEAN=$clean BF_RUSTC=$rustc_vV BF_CARGO=$cargo_V \
BF_LOCK=$cargo_lock_sha256 BF_TARGET=$target_dir BF_SDK=$macos_sdk BF_LD=$ld_v \
BF_CLT=$clt_pkg_version BF_BIN=$binary BF_BINSHA=$bin_sha256 BF_BINSIZE=$bin_size \
BF_HAS_RUSTFLAGS=${RUSTFLAGS+set} BF_RUSTFLAGS=${RUSTFLAGS-} \
BF_HAS_PC=${PHLEGETHON_COMMIT+set} BF_PC=${PHLEGETHON_COMMIT-} \
python3 -I -c '
import json, os
e = os.environ
print(json.dumps({
    "host": e["BF_HOST"],
    "worktree": e["BF_WORKTREE"],
    "commit": e["BF_COMMIT"],
    "clean": e["BF_CLEAN"] == "true",
    "rustc_vV": e["BF_RUSTC"],
    "cargo_V": e["BF_CARGO"],
    "cargo_lock_sha256": e["BF_LOCK"],
    "rustflags": e["BF_RUSTFLAGS"] if e["BF_HAS_RUSTFLAGS"] else None,
    "target_dir": e["BF_TARGET"] or None,
    "phlegethon_commit": e["BF_PC"] if e["BF_HAS_PC"] else None,
    "macos_sdk": e["BF_SDK"],
    "ld_v": e["BF_LD"],
    "clt_pkg_version": e["BF_CLT"],
    "binary": {"path": e["BF_BIN"], "sha256": e["BF_BINSHA"], "size": int(e["BF_BINSIZE"])},
}, indent=2))
'
