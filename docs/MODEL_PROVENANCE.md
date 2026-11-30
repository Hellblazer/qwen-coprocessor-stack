# Model and runtime provenance

Design of record: [RDR-016](rdr/RDR-016-model-binary-provenance.md). Skill:
`/qwen-stack:provenance`. Tool: `scripts/ops/provenance/provenance.py`.
Manifest: `models/MANIFEST.json` (schema `models/manifest.schema.json`).

**Bright line:** a model or runtime file that is not in the manifest with a
verified upstream hash does not get served.

## Threat model (what this does and does not buy)

| Threat | Closed by | Notes |
|---|---|---|
| Pickle-based weights (`.bin/.pt/.pth/.pkl/.ckpt`) executing code on load | tool refuses the whole fetch; hook denies loading them | the actual malware vector for model files |
| A GGUF published under Unsloth's `.gguf_file` suffix (Inkling-2-Mini-GGUF `Mainline_Support/`) | `fetch` admits the suffix only when the stored file starts with the GGUF magic, on fresh, resumed and reused files; `adopt`/`register` rely on the sha256 alone | four bytes catch a mislabelled file, not a hostile one; the upstream hash stays the trust anchor |
| `trust_remote_code` repos running arbitrary code at import | tool refuses unless `--allow-remote-code`, then records every `.py` | Qwen3.8 needs none; treat "needs remote code" as a reason to wait for native support |
| Third-party re-upload / hijacked packager account | origin allowlist (two tiers) + prefer self-quantize from origin safetensors | **the allowlist is the trust anchor** — verifying against HF's LFS sha256 proves the bytes are what *that repo at that commit* published, not that the repo is honest |
| Packager re-quantizing in place under the same filename | pinned 40-hex commit sha in the manifest; `drift` re-checks | unsloth rewrote `mmproj-BF16.gguf` between 2026-04-16 and 04-20 |
| Corrupt or substituted LAN copy | verify on the Mac at download AND on the box after `scp` (`verified_on: [mac, box]`) | box side is pure PowerShell (`Get-FileHash`) |
| Runtime binaries not what GitHub published | `add-runtime` hashes the zip and every member against a fresh GitHub download | b9596/b10078 verified 2026-08-15 |
| Serving something we cannot account for | keepalive refuses unmanifested paths; `write_state()` records the manifest ids | membership check per respawn (cheap), full re-hash on demand |
| An agent reaching for `hf download` / `curl` / `ollama pull` / `scp *.gguf` | PreToolUse hook denies with the sanctioned command in the message | **guidance-grade, not a security boundary** — it stops habit, not intent |
| Compromised upstream (HF/GitHub themselves), malicious tensors in a passive container, loader parser bugs | not addressed | out of scope; residual risk accepted |

## Trust tiers

- `origin` — model authors: `Qwen`, `openai`, `zai-org`, `moonshotai`,
  `deepseek-ai`, `google`, `meta-llama`, `mistralai`, `nvidia`.
- `packager` — re-encoders we accept with lineage: `unsloth`, `ggml-org`,
  `bartowski`, `mlx-community`. Requires `--allow-packager` and
  `--derived-from <origin repo@sha | manifest id>`.
- `self-quantized` — built by us from an `origin` entry; the entry records the
  tool, version, and exact command (`quantized_by`) and points at the origin
  entry (`derived_from`).

- `self-built` — a runtime we compiled from source in an allowlisted repo
  (`source_repos`, currently `Hellblazer/phlegethon`, and `Hellblazer/erisinky` for the entries published before the rename). Only for `kind: runtime`,
  `format: binary`, `source.host: local`, and only with a `build` object. See
  "Self-built runtimes" below.

Everything else is refused. Adding an owner is a PR to
`scripts/ops/provenance/allowlist.json` with a reason in the commit.

## Runbook

### New model, the whole way

```bash
P="python3 scripts/ops/provenance/provenance.py"
# 1. plan — sha, per-file verdicts, HF scan status, byte count
$P fetch Qwen/Qwen3.8-27B --dry-run
# 2. fetch to the external disk; verifies every file; appends the manifest entry.
#    Re-running after an interruption is cheap: a weight file already in --dest that
#    hashes to upstream's sha256 is kept, and a .part is continued with a Range
#    request (--no-resume discards it). Every finished file is still hashed in full.
$P fetch Qwen/Qwen3.8-27B
# 3. (recommended) self-quantize on the Mac, then register the output
python3 <llama.cpp>/convert_hf_to_gguf.py <safetensors dir> --outfile Qwen3.8-27B-BF16.gguf
<llama.cpp>/build/bin/llama-quantize Qwen3.8-27B-BF16.gguf Qwen3.8-27B-Q8_0.gguf Q8_0
$P register --id qwen3.8-27b-q8_0 --kind model --format gguf --trust-tier self-quantized \
   --derived-from qwen3.8-27b-safetensors@1d4bf0f2 \
   --quantized-by-tool llama-quantize --quantized-by-version b10078 \
   --quantized-by-command "llama-quantize ... Q8_0" --root <dir> --include 'Qwen3.8-27B-Q8_0.gguf'
# 4. ship to the box (marker lets the hook through), verify there, import
PROVENANCE_TRANSFER=1 scp Qwen3.8-27B-Q8_0.gguf qwentescence:D:/models/qwen3.8-27b/
ssh qwentescence powershell -NoProfile -ExecutionPolicy Bypass \
   -File C:\claude-coordination\Get-ProvenanceListing.ps1 -Root D:\models\qwen3.8-27b -Out C:\Users\sam\qwen3.8.listing
scp qwentescence:C:/Users/sam/qwen3.8.listing ./
$P verify --id qwen3.8-27b-q8_0 --listing qwen3.8.listing --host box
# 5. wire: keepalive CODER/VISION line → arch probe (load + real generation) → shakeout → backend config
```

### First run under the protocol (Qwen3.8-27B, 2026-08-15)

The recipe above was executed end-to-end for `Qwen/Qwen3.8-27B@1d4bf0f2` (bead
`qwen-coprocessor-stack-r28`, T2 `qwen3.8-27b-first-acquisition-r28-2026-08-15`).
Manifest ids: `qwen3.8-27b-safetensors@1d4bf0f2` (origin, mac),
`qwen3.8-27b-q8_0`, `qwen3.8-27b-q6_k`, `qwen3.8-27b-mmproj-f16` (self-quantized,
llama.cpp b10078, mac+box), `qwen3.8-27b-mlx-4bit` (mlx-lm 0.31.3, mac). Arch
`qwen3_5` is known to both b9596 and b10078; the b9596 probe on the box loaded with
`--mmproj`, generated (7.7 tps decode / 112 tps prompt, Q8_0 at 32K ctx, 30.5 GB GPU
dedicated) and passed `scripts/shakeout.py` 9/9. The RDR's second acceptance leg
("served through the enforced keepalive") was met by pointing `CODER_MODEL` /
`CODER_MANIFEST_ID` at `qwen3.8-27b-q8_0` in a second window: the ARMED gate itself
approved and launched it (`model=qwen3.8-27b-q8_0 runtime=llama.cpp@b9596`, UP in
59 s, state json carried the ids), then the line was reverted to Coder-Next. It is
not pooled — a manifested candidate.

Practicalities worth knowing before the next one:

- Budget ~4 h wall-clock for a 27B dense model on the external disk: fetch ~35 min,
  BF16 convert ~36 min (write-bound), each `llama-quantize` ~25 min, scp to the box
  ~14–20 MB/s (51 GB ≈ 1 h). Run the disk-heavy steps sequentially.
- The llama.cpp source checkout for `convert_hf_to_gguf.py` / `llama-quantize` is a
  plain git clone of the GitHub repo at the pinned tag
  (`/Volumes/Transcend Hell/git/llama.cpp` @ b10078); the hook only denies HF clones
  and raw release-asset downloads.
- `mlx_lm.convert` on the Metal device fails at save time for this model
  (`kIOGPUCommandBufferCallbackErrorSubmissionsIgnored`, with or without the resident
  MLX servers). Run it on the CPU device (`mx.set_default_device(mx.cpu)` before
  `convert(...)`); ~20 min for 27B, output identical in shape.
- Windows reports a stale `Length` (0) for a file `sftp-server` still holds open —
  it is not a truncated transfer; wait for the scp exit code.
- Announce the ship (sustained write) and the probe (service window) separately in
  `QWEN_SERVER_NEGOTIATION.md`; hash only the new directory on the box.
- The keepalive's first ARMED-gate launch after the window recorded
  `model=qwen3-coder-next-unsloth-gguf@ce09c67b runtime=llama.cpp@b9596`; the
  bootstrap (empty-manifest) sentinel is `unarmed:empty-manifest`, so a state file
  showing that plus `enforce=1` means "nothing to enforce yet", not a bypass.

### New llama.cpp build on the box

```bash
$P add-runtime --tag b10078            # downloads llama-b10078-bin-win-vulkan-x64.zip, hashes zip + members
PROVENANCE_TRANSFER=1 scp <zip> qwentescence:D:/
# unzip on the box to D:\llama-b10078, then:
ssh qwentescence powershell ... Get-ProvenanceListing.ps1 -Root D:\llama-b10078 -Out C:\Users\sam\b10078.listing
$P verify --id llama.cpp@b10078 --listing b10078.listing --host box
```

### Overlay runtimes (a patched DLL on an official release)

`add-runtime --overlay-dir <dir> --overlay-repo <repo> --overlay-run <run id>
--patch <patch file>` records an official GitHub release zip with exactly one
member replaced by a binary we built ourselves from a patch against that
release's source, e.g. `ggml-vulkan.dll` built by
`.github/workflows/llama-vulkan-patched.yml` from
`scripts/ops/patches/vulkan-uma-honor-disable-host-visible-vidmem.patch`. The
official zip is still hashed and its members recorded exactly as in a plain
`add-runtime` (same `--repo`/`runtime_repos` allowlist gate); the one replaced
member's `sha256`/`size` are overwritten with the overlay file's real hash, so
`verify`/`check-path` need no code path of their own — the patched file
verifies, the un-patched official file at that path does not. The entry
carries an `overlay` object (`repo`, `run_id`, `artifact`, `file`, `sha256`,
`bytes`, `base_tag`, `base_sha`, `patch_path`, `patch_sha256`, `verification`,
and `head_sha` when verified online) and its `trust_tier` is `self-quantized`,
not `origin` — one file in it is ours, not upstream-verbatim.

```bash
$P add-runtime --tag b10867 --from-zip llama-b10867-bin-win-vulkan-x64.zip \
   --overlay-dir <extracted ggml-vulkan-b10867-patched artifact> \
   --overlay-repo Hellblazer/qwen-coprocessor-stack \
   --overlay-run 34707921300 \
   --patch scripts/ops/patches/vulkan-uma-honor-disable-host-visible-vidmem.patch \
   --id llama.cpp@b10867-patched
```

Refuses, each naming the sanctioned next step: `--overlay-repo` not in
allowlist `overlay_repos`; `--overlay-dir`/`--overlay-repo`/`--overlay-run`/
`--patch` given only partially; no `PATCHED-BUILD.txt` in `--overlay-dir`, or
anything but exactly one other file alongside it; the overlay file's real
hash/size not matching `PATCHED-BUILD.txt`'s declared `dll_sha256`/
`dll_bytes`; `PATCHED-BUILD.txt`'s `base_tag` not equal to `--tag`, or its
`patch` not equal to `--patch`'s basename; the overlay file not a member of
the official zip; `--patch` not found on disk.

**Online verification (default, no `--offline`)** ties the local
`--overlay-dir` file to the named run's own output, not just to "some
successful run of the right repo/workflow": the run must have `conclusion:
success` on workflow path `.github/workflows/llama-vulkan-patched.yml`; its
`head_sha` must resolve as a real commit on `--overlay-repo` and be reachable
from a branch or tag of it (checked, not recorded: the entry stores `head_sha`
and not the ref that held it; GitHub also answers for a commit that exists only
in another fork of the network, so the lookup alone is not enough; the check has
the same bounds as the one in `add-source-build` step 15, and a 403, a 429 or a
5xx or a timeout there is a refusal that names the API error, never "not
reachable"); the run's artifact list must contain one named
`--overlay-artifact` (default `ggml-vulkan-<tag>-patched`) that is not
expired; and that artifact's zip, downloaded via the GitHub API, must contain
`ggml-vulkan.dll` and `PATCHED-BUILD.txt` matching the local `--overlay-dir`
copies byte-for-byte by sha256/size. Any mismatch refuses, naming which file
and why. `overlay.verification` records which mode produced the entry:
`online-artifact-hash` or `offline-unverified` — `--offline` stays allowed
(GitHub Actions artifacts expire, currently 2026-12-11 for the b10867 one, and
re-verifying an old entry must still work after that), but the entry says so
plainly rather than looking the same as an online-verified one.

The run-metadata read and the artifact-list read are small JSON documents and
are timed: each request gives up after 60 seconds, and each read has a wall-clock
deadline of 120 seconds from its start (retry waits included), which also ends a
response body that trickles and a name lookup that blocks, neither of which a
socket read timeout catches. A timeout, a reset, a body that is not JSON, a
malformed response or an exhausted deadline is a refusal, not a traceback. The
commit lookup of the head_sha has the same bound (30 seconds a request, 120 seconds in all). The artifact
zip (about 45 MB) is read with a 120-second socket timeout, so a stalled storage host is a refusal, and has a
wall-clock cap of about 30 minutes for the whole transfer (it can overrun by one 120-second socket read), which
also ends a body that trickles and a request whose name lookup or connect blocks; a reset, a bad response, a body
that ends before its Content-Length (`refusing: short read`), a 200 that is not a zip (an HTML error page), a
truncated or corrupt zip and an undecodable member are refusals too, and every refusal there starts with
`refusing:`.

**Auth**: the GitHub API calls (run metadata, commit lookup, artifact list,
artifact download) need a token. `GH_TOKEN` / `GITHUB_TOKEN` env win when set;
otherwise the tool shells out to `gh auth token` (best-effort — `gh` is
already a required tool in this repo's own git workflow, so this avoids
asking an operator to mint a separate PAT for a read-only Actions API call).
No token resolved just means the request goes out unauthenticated and GitHub
refuses it itself — fail closed, not silently degraded.

The keepalive derives its build-identity guard's expected `/props`
`build_info` from the base tag (a `-patched` suffix on the runtime directory
name is stripped before the comparison) while the provenance lookup still
uses the full directory tag — an overlay changes one DLL, not what the
upstream build reports about itself. When a served runtime's manifest entry
carries an `overlay`, the keepalive's launch gate also `check-path`s the
overlaid file itself (e.g. `ggml-vulkan.dll` next to `llama-server.exe` in the
same box directory) against that entry — like every other `check-path` call
in the gate, this is membership + size only, not a hash re-check; a full
byte-for-byte re-verification is `verify --root`/`--listing`, not the
per-respawn gate.

### Files that were already on a host before this protocol (`adopt`)

```bash
# 1. hash the tree on the box (service window!) → listing
# 2. find which revision published those hashes (packagers re-quantize in place):
$P match --repo unsloth/Qwen3-Coder-Next-GGUF --listing coder-next.listing
# 3. record, matched by sha256 not filename, no download:
$P adopt unsloth/Qwen3-Coder-Next-GGUF --revision <sha from match> --listing coder-next.listing \
   --host box --allow-packager --derived-from Qwen/Qwen3-Coder-Next@<origin sha> --id <id>
```

A member the host legitimately lacks (Defender quarantined a CPU-variant DLL
out of a verified llama.cpp tree) is tolerated with
`verify --allow-missing <glob>` and recorded on the entry as
`missing_on_host` — the gap is in the manifest, not in someone's head. It never
excuses a hash mismatch.

Retro results (2026-08-15) are in the manifest notes; the one file NOT
manifested is the box mmproj (`lmstudio-community`, not allowlisted — see
RDR-016 F7). Do not add lmstudio-community to the allowlist to make that go
away; re-acquire from an allowlisted packager if the box ever needs it.

### Re-verify after a disk event

`$P verify --id <id> --root <dir> --host mac` on the Mac; on the box
`Test-Provenance.ps1 -Manifest <MANIFEST.json> -Id <id> -Root D:\models\... -TargetHost box`
or a listing + `verify --listing`. **Do not bulk-hash `D:\models` while a
model is being served with mmap** — the box's D: NVMe (OWC Aura Ultra IV) has
surprise-removed under sustained read three times (2026-08-01/07/15) and takes
`llama-server` with it (`0xc0000006`). Announce a service window in
`C:\claude-coordination\QWEN_SERVER_NEGOTIATION.md`, or hash one file at a
time with the served model on `--no-mmap`.

### Self-built runtimes (RDR-017)

A runtime built from source in a repo listed under `source_repos` in
`scripts/ops/provenance/allowlist.json` (distinct from `runtime_repos`, which
are release assets, and `overlay_repos`). Today that is `Hellblazer/phlegethon` (the engine, renamed from `Hellblazer/erisinky`; the
published `erisinky@` entries stay valid under the erisinky profile until they are retired);
the cartridge tool, `Hellblazer/lethe` (was `Hellblazer/inkling-ikv`), enters at P4. This step defines the schema and its
checks, and `add-source-build` (below) is the one command that writes such an
entry, through the same check. `register` and `add-runtime` cannot produce one.

An entry has `kind: runtime`, `trust_tier: self-built`, `format: binary`,
`source: {host: local, repo, revision}` and a `build` object. `build` records
`repo`, `commit` (40-hex), `commit12`, `rustc_vV`, `cargo_V`,
`cargo_lock_sha256`, `remap_targets`, `link_args`, `target_dir`,
`build_command`, `build_env` (holds `PHLEGETHON_COMMIT`, 40-hex; `ERISINKY_COMMIT` for an erisinky-repo entry), `macos_sdk`,
`ld_v`, `clt_pkg_version`, `reproduced_on` (the distinct build hosts, at least
one) and `builds` (one `{host, worktree}` per build, the checkout's realpath,
plus an optional non-empty `note`; the list itself is optional, see
`record-reproduction`). No other `build` key is accepted, and `build`
is refused on every other tier.

Identity strings. The commit and the binary hash are separate and are never
used for each other:

| What | Value | Comes from |
|---|---|---|
| manifest `id` | `phlegethon@<commit12>` | `build.commit[:12]` |
| `/props` `build_info`, backend `expected_build` | `phlegethon-<commit12>` | the commit baked in through `PHLEGETHON_COMMIT` |
| `files[0].path` | `phlegethon-<binsha12>/phlegethon` | `files[0].sha256[:12]` |
| install path | `~/.qwen-coprocessor-stack/runtimes/phlegethon-<binsha12>/phlegethon` | same |

The profile is chosen by `build.repo`, not by the id. An entry built from `Hellblazer/erisinky` (the
published `erisinky@9792189fa312`) uses `erisinky@<commit12>`, `erisinky-<commit12>`,
`erisinky-<binsha12>/inkling`, `ERISINKY_COMMIT`, `/build/erisinky` and `/tmp/erisinky-build/target`.
That profile is one marked statement in `provenance.py` (`LEGACY-ERISINKY`) and goes when the erisinky
entries are retired ("Retiring the erisinky profile", below).

The `erisinky@` entries are frozen. `scripts/phlegethon/build-facts.sh` reads `PHLEGETHON_COMMIT` and
emits `phlegethon_commit` only, so it cannot produce facts that `add-source-build` or
`record-reproduction` accept for an erisinky-repo entry (they require `erisinky_commit`). The existing
entries keep validating, resolving their install path and serving through `check-path --verify-sha256`;
no new erisinky build can be recorded and no reproduction can be added to one, until the entries are
retired.

`files[]` holds exactly one entry: the binary's `sha256` and `size`.

`validate` refuses a self-built entry when: `build` is missing or `kind` is not
`runtime`; `format` is not `binary` or `source.host` is not `local`;
`build.repo` is not in `source_repos` (exact match against a list; a missing or
non-list `source_repos` allows nothing); `source.repo` is not `build.repo` or
`source.revision` is not `build.commit`; `commit` is not 40 lowercase hex,
`commit12` not 12, or the binary's `sha256` not 64 hex (the check repeats these
itself, since `add-source-build` calls it before it runs the schema);
`commit12` is not `commit[:12]`; `build_env` holds anything but
`PHLEGETHON_COMMIT` (`ERISINKY_COMMIT` for the erisinky repo), or it is not `build.commit`; the `id` is not
`phlegethon@<commit12>`; `files` does not hold exactly one entry, or its path is
not `phlegethon-<binsha12>/phlegethon`; `build.builds`, when present, is not a list of
`{host, worktree}` records (absolute worktree paths with no NUL character, two
records never sharing a path, compared lowercased; a `note`, when present, is
one to 500 characters with something other than whitespace in it and no
control, bidi, zero-width or line-break character, a newline included), or
`reproduced_on` is not the records' distinct hosts in the order they first
appear; `verified_on` holds anything but `mac` (the binary is a laptop one: a
`box` entry would let `check-path --host box` serve it; `verify --id <self-built id>
--host box` prints `REFUSED`, appends nothing and exits 2; `verify --all --host box` prints
`skipped: self-built, host mac only: <id>` for each such entry, appends nothing and does not count it toward
the exit code; it then prints `verified N, skipped M`, and when N is 0 also `nothing was verified on host
'box': all M selected entries were skipped`, still exit 0, so a run that checked nothing is visible). Only documented keys are allowed: on the
entry (`id kind status source format trust_tier build files verified_on
verified_at notes`), on `source` (`host repo revision`) and on `files[0]`
(`path sha256 size`). So `local_path`, `hf_security`, `source.url`,
`source.asset`, `derived_from*`, `quantized_by`, `remote_code_*`,
`missing_on_host` and `overlay` are refused.

Across the manifest, `validate` also refuses: an id shared by two entries when
at least one is self-built (duplicate ids with no self-built entry are left
as they were); two self-built entries sharing `commit12`, `files[0].path` or the
install dir; and any other entry whose `path` or `local_path` has a directory
segment starting `phlegethon-` or `erisinky-` (compared lowercased, since APFS is
case-insensitive): that namespace belongs to the self-built install dirs. A path
ending in a separator names the directory itself and is refused, and so is a final
segment spelled exactly like an install dir, `phlegethon-<12 hex>` or `erisinky-<12 hex>`; any other file
name may contain the word (`phlegethon-notes.txt`).

`check-path` and `verify` never read `local_path` on a self-built entry, so a
hand-edited manifest, which neither of them validates, cannot make the tier vouch
for another file's basename or hash.

`install-path` prints where a self-built entry's binary is installed, from the same
function that `validate` holds `files[0].path` to:

```bash
$P install-path --id phlegethon@<commit12> [--runtimes-dir ~/.qwen-coprocessor-stack/runtimes]
# phlegethon-<binsha12>/phlegethon, or <runtimes-dir>/phlegethon-<binsha12>/phlegethon
```

It refuses an id that is missing, an entry that is not self-built and a hash that is
not 64 hex (it becomes a directory name). It prints the path and checks nothing about
the file: `check-path --verify-sha256` does that. `keepalive-mac.sh` calls it:
`inkling_resolve_bin` asks `install-path` through `py_bounded` and refuses the launch
on a timeout or a failure, so the formula lives in `provenance.py` only (bead zteb,
PR #190, `cdcb3d3`).

The allowlist is read only when the manifest has a self-built entry, so every
other manifest validates as before.

`validate` and the shared check also hold the pinned recipe, so a hand-edited
entry cannot weaken it: `link_args` is exactly `["-Wl,-S"]`, `remap_targets` is
exactly `["/build/phlegethon", "/cargo"]` and `target_dir` is
`/tmp/phlegethon-build/target` (the erisinky profile pins `/build/erisinky` and `/tmp/erisinky-build/target`). `check-path`
does not run these checks and still gates on membership, status and size only,
by path or basename, unless `--verify-sha256` is passed (gj36.3.6): that hashes the
local file and compares it with the manifest, for files up to 512 MiB; the
cap is on size alone, so a GGUF under 512 MiB, such as a small mmproj, is hashed
too. This narrows the window and does not close it, and it is not a substitute for `verify`: hashing a descriptor and then exec'ing the path stays racy for a regular file renamed over or rewritten after the hash, and only the final path component is checked, so a symlinked directory is followed. `keepalive-mac.sh` runs it on the inkling
binary at every spawn (`inkling_prov_ok`, the keepalive's function for the slot); the coder-box keepalive does not use it.

#### `add-source-build`

```bash
PHLEGETHON_COMMIT=<40-hex> bash scripts/phlegethon/build-facts.sh --worktree <wt> --binary <bin> --target-dir /tmp/phlegethon-build/target > facts.json
$P add-source-build --repo Hellblazer/phlegethon --commit <40-hex> --worktree <wt> \
    --binary <bin> --facts facts.json --build-command "<the exact command the build ran>" --host mac
```

Takes `--manifest`, `--allowlist`, `--schema` and `--gh-api-base` like the other
commands, `--notes` (the entry's) and `--note TEXT` (stored on this build's
`builds` record, for what the record cannot show; see "What the record attests"). A
note is 1 to 500 characters and is refused if it holds a newline or any other
control, bidi, zero-width or line-break character; the schema and the shared check
hold a hand-written note to the same limits. There is no `--id`: the id is `phlegethon@<commit12>` and
the shared check refuses any other. `--host` is `mac` (the binary is a macOS one,
and `verified_on` allows only `mac` and `box`). `--build-command` is required:
`build-facts.sh` cannot know it. The command needs Python 3.11 or later (it
reads `rust-toolchain.toml` with `tomllib`) and refuses on the 3.9 system
python; no other command needs more than 3.9, and the 3.12 CI leg runs its
tests.

Facts file: the JSON `build-facts.sh` prints. Fields used: `host`, `commit`,
`clean`, `rustc_vV`, `cargo_V`, `cargo_lock_sha256`, `rustflags`, `target_dir`,
`phlegethon_commit`, `macos_sdk`, `ld_v`, `clt_pkg_version`, `worktree` (the
physical path `build-facts.sh` ran in) and `binary{path,sha256,size}`. Facts
without `worktree` come from an older script and are refused: re-run
`build-facts.sh`. Mapping into the entry: `repo` is `--repo`;
`commit12` is `commit[:12]`; `reproduced_on` is `[host]` (the facts' host name,
which is free text, not the `--host` value) and `builds` is `[{host, worktree}]`
with `--worktree`'s realpath, the first build; `build.build_env.PHLEGETHON_COMMIT` is
`phlegethon_commit`; `remap_targets` and `link_args` come from `rustflags`;
`files[0]` is the binary's sha256 and size, at `phlegethon-<binsha12>/phlegethon`;
`verified_on` is `[--host]`.

It refuses, writing nothing, unless all of these hold. They run in this order, so
a refusal that needs the network comes last:

1. `--build-command` is not empty, and `--commit` is 40 lowercase hex.
2. `--binary` is a regular file and not a symlink.
3. The facts file is a JSON object with every field above, `clean` is `true`,
   `worktree` has no NUL character, and `binary.sha256` is 64 hex. An older note named flat `sha256`, `size`,
   `sdk_version` and `ld_version` fields; those are not read.
4. The facts' `commit` is `--commit`, and the facts' `worktree` is `--worktree`
   (equal realpaths, or the same directory by `os.path.samefile`): the facts
   were taken in the checkout being vouched for.
5. `git -C <worktree> rev-parse HEAD` is `--commit`, and `--worktree` is its own
   `rev-parse --show-toplevel` (symlinks resolved), which `build-facts.sh`
   also requires.
6. `git status --porcelain --untracked-files=all` is empty (an untracked file
   counts).
7. `rust-toolchain.toml` at the commit (`git show <commit>:rust-toolchain.toml`)
   parses as TOML and has `[toolchain] channel = "1.95.0"`.
8. The facts' `rustc -vV` has both the `rustc 1.95.0 ` banner and the
   `release: 1.95.0` line (so a nightly of that number is refused).
9. `rustflags` has exactly these remap targets, `/build/phlegethon` and `/cargo`
   (each may repeat), and exactly this link arg, `-C link-arg=-Wl,-S`. A third
   remap target, another link arg, any other flag, or a token holding a quote, a
   backslash or any whitespace or control character but the space is refused:
   the entry has no field for them, and recording a build whose flags it cannot
   state would make the entry untrue.
10. `target_dir` is `/tmp/phlegethon-build/target`.
11. The facts' `phlegethon_commit` (what the build baked in) is `--commit`.
12. The facts' `binary.sha256` and `binary.size` are those of `--binary`.
13. `check_self_built_entry` passes on the new entry: this is where `--repo` is
    checked against `source_repos`, with the identity and allowed-key rules above.
14. No entry with that id exists yet (a rebuilt commit is not overwritten:
    remove the old entry on purpose, or record a second build with
    `record-reproduction`); the manifest with the new entry validates
    against the schema; and `check_self_built_manifest` returns no problem (a
    second commit that builds a byte-identical binary shares the install dir and
    is refused).
15. GitHub's `/repos/<repo>/commits/<commit>` answers with that sha, within 30
    seconds a request and 120 seconds in all (retry waits and a body that trickles
    included), and the commit is reachable from a branch or tag of `<repo>` itself.
    The lookup alone also resolves a commit that exists only in another fork of
    the repo's network, so the command then compares the commit against the
    default branch, the other branches and the tags (each listing read 100 refs a
    page, at most 5 pages; at most 200 compares, `compare/<ref>...<commit>` with
    status `identical` or `behind`). Only a 404 compare counts as "does not
    contain" (GitHub answers `ahead` or `diverged` for a commit that is not on the
    ref); any other HTTP error, a 403 rate limit or a 429 or 5xx after the
    retries included, is a refusal that names the status. The whole ref check has
    one wall-clock budget of 120 seconds (listings, compares and retry waits; each
    request is also capped at 30 seconds, and a retry wait that would pass the
    deadline is not slept; a response that trickles or a lookup that blocks is cut
    off at the budget too), so the step takes at most about 240 seconds with the
    commit lookup before it. A timeout, a reset, a 200 whose body is not JSON, a
    cut-short response, a failed ref listing, an exhausted budget and a commit on
    no ref are refusals, not tracebacks. A commit past the 200th ref is refused
    and the refusal says so. The overlay path makes the same two checks on a
    run's `head_sha`, with the same timeouts and budget.
16. The manifest read again just before the write is the one read at the start.
    The lookups in step 15 can take a while; if another writer changed the file
    meanwhile, nothing is written and the other change stays.

RUSTFLAGS are compared by meaning, never as a string. The string is split on
the ASCII space character only, the way cargo 1.95.0 splits it (measured: flags
joined by a tab reach rustc as one argument, so nothing is remapped or
stripped), and runs of spaces collapse. There is no quote or escape handling:
cargo passes `'-Wl,-S'` to the linker with its quotes. A token holding a tab,
newline or any other whitespace or control character, a no-break space, a quote
or a backslash is therefore not the flag it looks like and is refused by name.
`--remap-path-prefix=FROM=TO` and `--remap-path-prefix FROM=TO`
are both read, each split on the last `=`; `-C link-arg=X` and `-Clink-arg=X`
likewise. The FROM sides are host paths and are dropped, so two builds whose
checkouts are in different places have the same remap targets and compare equal.
Which host path each target replaced (the FROM side) is not compared. The
manifest stores the sorted, de-duplicated targets and link args.

The manifest is written to a temp file in its directory and renamed over the
original, keeping its permission bits. A failed write leaves the old file.

#### `record-reproduction`

G2a asks for two clean builds that give the same binary. On the laptop both
builds are on one host, so the host cannot tell them apart; the checkout can. An
entry therefore records every build as `build.builds[] = {host, worktree}`
(`worktree` is the checkout's realpath). `add-source-build` writes the first;
`record-reproduction` appends each later one. `build.reproduced_on` stays the
distinct hosts, in first-seen order, and `validate` refuses an entry where the
two disagree. An entry written before `builds` existed stays valid, and
`record-reproduction` refuses it by name: re-record it with `add-source-build`.

```bash
# in a fresh checkout of the commit at another path, with /tmp/phlegethon-build/target removed first
PHLEGETHON_COMMIT=<40-hex> bash scripts/phlegethon/build-facts.sh --worktree <wt2> --binary <bin2> --target-dir /tmp/phlegethon-build/target > facts2.json
$P record-reproduction --id phlegethon@<commit12> --worktree <wt2> --binary <bin2> --facts facts2.json --host mac
```

Takes `--manifest`, `--allowlist` and `--schema`, and `--note TEXT`, stored on
the new `builds` record (same limits as for `add-source-build`: 1 to 500
characters, no control, bidi, zero-width or line-break character). `--host` is `mac`, the only
choice, as for `add-source-build`; the host that is recorded is the facts'. No
network and no build. It refuses, writing nothing, in this order:

1. The id names exactly one self-built entry; the manifest validates against the
   schema (a hand-edited entry missing a `build` field is refused by name, not
   met as a `KeyError`); the entry passes `check_self_built_entry` and has a
   `builds` list; the facts file has the shape `add-source-build` needs
   (including `worktree`) and `clean` is `true`.
2. **Toolchain.** `clt_pkg_version`, `ld_v` and `macos_sdk` equal the entry's.
   If not: `setup error: toolchain differs`, naming each field with both values.
   This is not a reproduction result (G2a) and is checked before any file or git
   state.
3. The facts' `worktree` is `--worktree` (as for `add-source-build`). The worktree
   is its repository's top level, HEAD is the entry's commit, and
   the tree is clean (the same check as `add-source-build`); the binary is a
   regular file, not a symlink, and its sha256 and size are the facts'.
4. **Inputs.** `commit`, `phlegethon_commit`, `rustc_vV`, `cargo_V`,
   `cargo_lock_sha256`, the remap targets, the link args and `target_dir` equal
   the entry's, and `rustflags` carries nothing else. If not: `inputs differ`,
   naming each field. The remap sources are host paths and are not compared.
5. **Checkout.** The worktree's realpath (compared lowercased, and by
   `os.path.samefile` against each recorded path) is not already in
   `builds`. A backslash in a path is an ordinary character here, not a separator. If it is: `same checkout, not a reproduction`. A second identical
   call is refused here, so it appends nothing.
6. **Hash.** The binary's sha256 equals `files[0].sha256`. If not: `not
   reproduced`; the entry stays as it was and the mismatch goes to Sam.
7. The manifest as it would be written passes `check_self_built_entry`, the
   schema and `check_self_built_manifest`, and is unchanged on disk since it was
   read at the start.

On success it appends `{host, worktree}` (and the note, when given) to `builds`
and the facts' host to
`reproduced_on` if it is not there, then renames the new file into place.

##### What the record attests

Two `builds` records at distinct checkout paths, with equal toolchain and
inputs and a byte-equal binary, attest exactly that. They do not attest:

- that the pinned target dir was removed before the second build (nothing in
  the facts shows an empty target dir);
- that the binary is not a copy of build 1: the facts name the worktree they
  were taken in and the command checks it is `--worktree`, but a binary hashed
  in one place and moved into another checkout's target dir is not seen;
- that no ignored file was present in the checkout: `git status` does not list
  them (and `build-facts.sh` runs `git status --porcelain` without `--ignored`);
- that the facts are true. The facts file is unauthenticated JSON: nothing signs it
  and `build-facts.sh` is not run by the command. A hand-edited facts file, with the
  right `worktree`, `clean`, toolchain and binary hash, passes every check above, so
  the checks catch an honest mistake (the wrong checkout, a stale facts file, a dirty
  tree), not a person who means to deceive;
- that the build used the recorded `RUSTFLAGS` and `PHLEGETHON_COMMIT`. The facts'
  `rustflags` and `phlegethon_commit` are read from the shell environment that ran
  `build-facts.sh`, not from the build: a build made under other values, with the
  facts taken in a shell holding the pinned ones, is not seen. Run `build-facts.sh` in
  the shell that ran the build.

`--note` is how the person making the build says what the record cannot show,
for example `--note "pinned target dir removed before build"`. It is the
recorder's claim, stored beside the build it is about; nothing checks it.
The facts' `worktree` closes one gap only: the facts came from the checkout
passed as `--worktree`, not from some other tree.

A recorded `worktree` that no longer exists is compared by key only: its path,
lowercased and without a trailing `/`. The `os.path.samefile` comparison, which
sees a firmlink such as `/System/Volumes/Data<path>` as the same directory, needs
both directories to exist and answers "different" for a missing one. So a second
build in a checkout recreated at a deleted checkout's exact path is "same
checkout", and one at another spelling of that path is not recognised.

### Retiring the erisinky profile

Retiring the published `erisinky@` entries (Sam has approved it, after the first `phlegethon@` entry is
minted) is one commit that removes every site below. Every code and comment site carries the tag
`LEGACY-ERISINKY`: `grep -rn LEGACY-ERISINKY scripts docs models` lists them.

1. `scripts/ops/provenance/provenance.py`: the statement `SELF_BUILT_PROFILES["Hellblazer/erisinky"] = ...`;
   `"erisinky_commit"` in the key loop of `_load_build_facts`; the tagged docstrings, comments and help
   strings (the class docstring of `SelfBuiltProfile`, `self_built_build_info`, `_under_reserved_dir`,
   `check_self_built_manifest`, the facts comment above `_FACTS_STR_KEYS`, `_repro_input_differences`,
   `cmd_record_reproduction`'s hint, `_check_served_entry`, `cmd_install_path`, and the `--id` help of
   `add-source-build`/`record-reproduction`/`install-path`).
2. `scripts/ops/provenance/allowlist.json`: the `"Hellblazer/erisinky"` line in `source_repos`.
3. `models/manifest.schema.json`: in `build.build_env`, the `ERISINKY_COMMIT` property and the `allOf`
   if/else; require `PHLEGETHON_COMMIT`.
4. `models/MANIFEST.json`: the `erisinky@` entries, and the install copies
   `~/.qwen-coprocessor-stack/runtimes/erisinky-*` on the laptop. Move
   `~/.qwen-coprocessor-stack/logs/inkling-mac.log` aside to `inkling-mac.pre-rename.log`, so the
   first phlegethon run starts a log the battery reader accepts (it refuses `[inkling]` request
   lines). `test_install_path_of_the_shipped_manifest_entry_is_its_files_0_path` needs at least one
   self-built entry in the shipped manifest, so the `phlegethon@` entry must be in before this step.
5. Tests: delete `scripts/ops/provenance/tests/test_provenance_legacy_erisinky.py`; in `test_provenance.py`
   the expected `source_repos` list in `test_real_allowlist_source_repos`; in
   `scripts/ops/tests/test-keepalive-mac-inkling.sh` the `LEGACY-ERISINKY` lines (the real-manifest
   `erisinky@234938483af0` block and the two "pre-rename" no-match asserts).
6. Docs: the erisinky text in this file (the profile paragraph and "frozen" paragraph after the identity table,
   the `source_repos` and `Hellblazer/erisinky` mentions in "Trust tiers" and the start of "Self-built
   runtimes", the `ERISINKY_COMMIT` mention in the `build` fields paragraph, the reserved-namespace
   sentence, and this section); `docs/USER_GUIDE.md` (the inkling-mac "pre-rename" notes, the P3 build
   references and the `erisinky-9792189fa312` / `erisinky-aacedf738229` mentions); the pre-rename clause
   in the inkling-mac paragraph of `CLAUDE.md`.

Stays after retirement: historical statements of what the P3 build was, in `docs/rdr`, the recorded
battery results and `battery_metrics.py`'s docstring.

### Drift and CI

`$P drift --all` re-fetches HF metadata at each pinned sha and re-downloads
GitHub assets, comparing to the manifest. `.github/workflows/provenance.yml`
runs schema validation, the tool's tests, the hook tests, and `drift` on PRs
that touch `models/**` or the tool. No schedule (cost discipline).

## Enforcement points

- **Tool** — fail-closed at every step; refusals say what the sanctioned next
  step is. `validate` also checks self-built entries against the allowlist's
  `source_repos` and the identity rules above; `add-source-build` runs the same
  checks before it writes.
- **Hook** — `plugins/qwen-stack/hooks/provenance-guard.sh` (`PreToolUse` on
  `Bash`; wired in the plugin and in the repo's `.claude/settings.json` so it is
  live before the next plugin release). Denies raw acquisition, unmarked
  weight transfers, pickle loads, `trust_remote_code`; asks on
  `QWEN_PROVENANCE_ENFORCE=0`.
- **Keepalive** — `scripts/ops/keepalive-coprocessor.sh` calls
  `provenance.py check-path <model> --host box` before every launch and refuses
  unmanifested/unverified paths (and refuses if the manifest is malformed or
  `python3` is missing — only a well-formed empty manifest is "bootstrap");
  `write_state()` records the manifest ids. The keepalive log line starts
  with `REFUSING to launch coder-box —` and names the reason. The Mac keepalive,
  `scripts/ops/keepalive-mac.sh`, gates the same way with `--host mac`: the coder
  (`check-path --size`) and, for the self-built engine, the binary (`check-path --verify-sha256`,
  at every spawn) and the GGUF (`--size`), refusing a launch the manifest does not
  cover.
  **3 a.m. escape hatch:** the keepalive runs under launchd, so an env var in
  your shell does nothing — either `launchctl setenv QWEN_PROVENANCE_ENFORCE 0`
  then `launchctl kickstart -k gui/$(id -u)/com.qwen.coprocessor-keepalive`,
  or add `<key>EnvironmentVariables</key>` with `QWEN_PROVENANCE_ENFORCE=0` to
  `~/Library/LaunchAgents/com.qwen.coprocessor-keepalive.plist` and
  bootout/bootstrap it. Every bypassed launch logs
  `PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0)`; undo it when the manifest
  is fixed (`launchctl unsetenv QWEN_PROVENANCE_ENFORCE`).
- **CI** — see above.

## Files

| Path | Role |
|---|---|
| `models/MANIFEST.json` | the record; edited only by the tool |
| `models/manifest.schema.json` | schema (draft-07 subset) |
| `scripts/ops/provenance/provenance.py` | tool (Mac, stdlib) |
| `scripts/ops/provenance/allowlist.json` | trust tiers |
| `scripts/ops/provenance/tests/` | unit tests (fake HF/GitHub server on port 0) |
| `scripts/ops/win/Get-ProvenanceListing.ps1` | box: hash a tree → listing |
| `scripts/ops/win/Test-Provenance.ps1` | box: verify a manifest entry in place |
| `scripts/ops/win/Get-ProvenanceCheckPath.ps1` | box: cheap membership check |
| `plugins/qwen-stack/hooks/` | the guard hook + tests |
| `plugins/qwen-stack/skills/provenance/` | the skill |
| `.github/workflows/provenance.yml` | CI |
