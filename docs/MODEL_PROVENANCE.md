# Model and runtime provenance

This page explains how model weights and inference runtimes get onto the
serving hosts, and how the stack checks them. It is the runbook for the
provenance rules in [RDR-016](rdr/RDR-016-model-binary-provenance.md).

| Item | Location |
|---|---|
| Design record | [RDR-016](rdr/RDR-016-model-binary-provenance.md) |
| Skill | `/qwen-stack:provenance` |
| Tool | `scripts/ops/provenance/provenance.py` (Python 3.9 or later, standard library only. The `add-source-build` command needs Python 3.11 or later to read `rust-toolchain.toml`.) |
| Manifest | `models/MANIFEST.json`, checked by `models/manifest.schema.json` |
| Trust lists | `scripts/ops/provenance/allowlist.json` |

**Rule.** A model or runtime file that is not in the manifest, with a
sha256 checked against its upstream, is not served. The keepalive scripts
enforce this before every launch.

## Flow

The diagram shows the path a model takes from the internet to a running server.

```mermaid
flowchart TD
    A["Plan with fetch --dry-run"] --> B{"Repo on the allowlist, pinned to a commit?"}
    B -- no --> R1["Refused. Fix the allowlist or the pin"]
    B -- yes --> C["fetch: download, check each file against upstream"]
    C --> D["Manifest entry written, verified on mac"]
    D --> E["Ship with PROVENANCE_TRANSFER=1 scp"]
    E --> F["Hash the copy on the box. verify --host box"]
    F --> G["Manifest entry shows verified_on mac and box"]
    G --> H{"Keepalive check-path: in manifest, right size, right hash where the gate hashes?"}
    H -- no --> R2["REFUSING to launch"]
    H -- yes --> I["Server starts"]
```

## Terms

- **Origin:** the author of a model, such as `Qwen` or `openai`.
- **Packager:** a group that re-encodes a model, such as `unsloth` or
  `mlx-community`. A packager entry needs a link to its origin.
- **Self-quantized:** a file we made from an origin entry, with the tool and
  command recorded.
- **Self-built:** a runtime we compiled from source. See
  [Self-built runtimes](#self-built-runtimes-rdr-017).
- **Overlay:** an official runtime zip with one file replaced by our own build.
- **Host:** `mac` or `box`. An entry records the hosts where its hash was checked
  (`verified_on`).

## Threat model

| Threat | How it is closed | Limit |
|---|---|---|
| Pickle weights (`.bin`, `.pt`, `.pth`, `.pkl`, `.ckpt`) that run code on load | The tool accepts only `.safetensors` and `.gguf`. The guard hook denies loading pickle files. | The guard hook checks a longer suffix list, including `.pickle` and `.h5`. |
| A weight file whose head is the wrong format (a mislabelled `.gguf`, `.mmproj` or `.safetensors`, or a GGUF published under a `.gguf_file` suffix as in Inkling-2-Mini-GGUF, `Mainline_Support/`) | `fetch` checks the head of every `.gguf`, `.mmproj`, `.gguf_file` and `.safetensors` file. A GGUF must start with the magic bytes `GGUF`. A safetensors file must start with an 8-byte little-endian header length N, where N is not 0, is at most 100 MB (the safetensors format's own limit) and fits inside the file, followed by N bytes that are UTF-8, start with `{` and parse as a JSON object. `fetch` reads that whole header. The check runs on fresh downloads, resumed `.part` files and files already on disk. A file `fetch` downloaded that fails is deleted. A file that was already on disk is refused but left in place, because `fetch` did not write it and may not be the one to remove it. Either way the refusal names the file and the problem and writes no manifest entry. A download is also stopped as soon as its first bytes are wrong, and a `.part` with a wrong head is deleted before it is read or any request is made. `adopt` and `register` rely on the sha256 alone. | It looks only at the head. A truncated file is caught by the short-read check and the sha256, not by this check. It does not stop a hostile file that has a correct head. The upstream hash is still the trust anchor. |
| Repos that run code at import (`trust_remote_code`) | The tool refuses them unless `--allow-remote-code` is given. Every `.py` file is then recorded. | Qwen3.8 needs no remote code. If a model needs it, wait for native support. |
| A third-party re-upload, or a hijacked packager account | Origin allowlist with two tiers. Prefer self-quantizing from origin safetensors. | A hash check proves that the repo published those bytes at that commit. It does not prove the repo is honest. The allowlist is the trust anchor. |
| A packager that re-quantizes a file under the same name | Each entry pins a 40-character commit sha. `drift` checks the pins. | Example: unsloth rewrote `mmproj-BF16.gguf` (the image projector file that a vision model loads with its main file) between 2026-04-16 and 04-20. |
| A damaged or swapped copy on the LAN | Verify on the Mac at download, and on the box after `scp`. The entry records both (`verified_on: [mac, box]`). The box check uses PowerShell `Get-FileHash`. | |
| A runtime binary that differs from the GitHub release | `add-runtime` hashes the zip and each member against a new GitHub download. | Dated: b9596 and b10078 were verified on 2026-08-15. |
| Serving a file we cannot account for | The keepalive refuses paths that are not in the manifest. `write_state()` records the manifest ids. | The per-launch check tests membership and size. A full re-hash runs only on demand. |
| An agent that reaches for `hf download`, `curl`, `ollama pull` or `scp *.gguf` | The guard hook denies the command and names the sanctioned tool in its message. | Guidance, not a security boundary. It stops habit, not intent. |
| Compromised upstream hosts, malicious tensors inside a passive container, bugs in a model loader | Not addressed. | Out of scope. The residual risk is accepted. |

## Allowlist

The allowlist lives in `scripts/ops/provenance/allowlist.json`. The contents
are:

| List | Entries | Meaning |
|---|---|---|
| `origin` | `Qwen`, `openai`, `zai-org`, `moonshotai`, `deepseek-ai`, `google`, `meta-llama`, `mistralai`, `nvidia`, `prism-ml`, `BAAI`, `thinkingmachines` | Model authors. Accepted as they are. |
| `packager` | `unsloth`, `ggml-org`, `bartowski`, `mlx-community`, `lmstudio-community`, `gpustack` | Re-encoders. Needs `--allow-packager` and `--derived-from`. |
| `runtime_repos` | `ggml-org/llama.cpp`, `PrismML-Eng/llama.cpp`, `unslothai/llama.cpp` | GitHub repos that publish runtime zips. |
| `overlay_repos` | `Hellblazer/qwen-coprocessor-stack` | Repos whose workflow runs may produce an overlay file. |
| `source_repos` | `Hellblazer/phlegethon` | Repos we may build a runtime from. |

Other repos are refused. To add an owner, open a pull request that changes
`allowlist.json`, and give the reason in the commit message.

`lmstudio-community` was added as a packager for the Inkling entry. The entry
`inkling-2-mini-gguf@23c938b0` comes from `lmstudio-community/Inkling-2-Mini-GGUF`.

`BAAI` is an origin: it publishes bge-m3 and bge-reranker-v2-m3. Those
models ship pickle and ONNX weights, not `.safetensors` or `.gguf`, so the
tool cannot load them from the origin. When an origin has no loadable weight
files, the entry's `derived_from_files` records its pickle or ONNX files with
the published hash and `load_refused: true`. A `load_refused` record is a
reference only. The tool never fetches or loads that file.

`gpustack` is a packager. It publishes the GGUF builds of bge-m3 and
bge-reranker-v2-m3 that the embed and rerank slots load.

`Hellblazer/lethe` is not on the list yet. It is planned for the next phase of
RDR-017.

## Tool reference

`provenance.py` has 18 subcommands. Run `provenance.py <command> --help` for
each one's flags.

| Command | What it does |
|---|---|
| `validate` | Checks `models/MANIFEST.json` against its schema. |
| `fetch` | Downloads a model from an allowlisted Hugging Face repo, checks every file, and writes the entry. |
| `add-runtime` | Records a GitHub release runtime zip. Also records an overlay when given the overlay flags. |
| `install-runtime` | Installs an origin-tier release archive (the Mac llama.cpp build) under `~/.qwen-coprocessor-stack/runtimes/`, after checking the archive and every member against the manifest. |
| `runtime-path` | Prints where `install-runtime` puts the binary of an entry. |
| `add-source-build` | Records a runtime built from source in an allowlisted repo, after every build check passes. |
| `record-reproduction` | Adds a second clean build of the same commit to a source-built entry, when it gives the same binary. |
| `register` | Records a local, self-quantized file that has no upstream to compare with. |
| `adopt` | Records files already on a host by matching their hashes. Nothing is downloaded. |
| `verify` | Re-hashes local files, or a listing from a host, and compares them with the manifest. |
| `import-listing` | Alias of `verify --listing`. |
| `check-path` | Cheap check of membership, status and size. Hashes only with `--verify-sha256`. The keepalive calls it before each launch. |
| `install-path` | Prints the install path of a self-built entry. |
| `list` | Lists the manifest entries. |
| `status` | Lists the entries, and can check specific served paths (`check-path --host box`). |
| `hf-meta` | Prints the resolved sha and each file's hash and security status as JSON. |
| `drift` | Compares entries with the current upstream. |
| `match` | Walks a Hugging Face repo's commit history to find the revision that published a given sha256. |

## Runbooks

### Add a model

Run these steps in order. Use an external disk for the large files.

1. Plan the fetch. The dry run shows the sha, the verdict for each file, the
   scan status, and the byte count.

   ```bash
   P="python3 scripts/ops/provenance/provenance.py"
   $P fetch Qwen/Qwen3.8-27B --dry-run
   ```

2. Fetch the model. The tool verifies every file and appends the entry. If a
   run stops, run it again. A weight file in the destination that matches
   upstream's sha256 is kept. A `.part` file continues with a Range request.
   Use `--no-resume` to discard a `.part` file. Every finished file is still
   hashed in full.

   ```bash
   $P fetch Qwen/Qwen3.8-27B
   ```

3. Recommended: quantize the safetensors on the Mac, then register the output.
   The llama.cpp checkout must be on `/Volumes/SanHell`, not on the SD card.

   ```bash
   python3 <llama.cpp>/convert_hf_to_gguf.py <safetensors dir> --outfile Qwen3.8-27B-BF16.gguf
   <llama.cpp>/build/bin/llama-quantize Qwen3.8-27B-BF16.gguf Qwen3.8-27B-Q8_0.gguf Q8_0
   $P register --id qwen3.8-27b-q8_0 --kind model --format gguf --trust-tier self-quantized \
      --derived-from qwen3.8-27b-safetensors@1d4bf0f2 \
      --quantized-by-tool llama-quantize --quantized-by-version <build> \
      --quantized-by-command "llama-quantize ... Q8_0" --root <dir> --include 'Qwen3.8-27B-Q8_0.gguf'
   ```

4. Ship the file to the box. The `PROVENANCE_TRANSFER=1` marker lets the guard
   hook allow the copy. Then hash the copy on the box and verify it there.

   ```bash
   PROVENANCE_TRANSFER=1 scp Qwen3.8-27B-Q8_0.gguf qwentescence:C:/models/qwen3.8-27b/
   ssh qwentescence powershell -NoProfile -ExecutionPolicy Bypass \
      -File C:\claude-coordination\Get-ProvenanceListing.ps1 -Root C:\models\qwen3.8-27b -Out C:\Users\<user>\qwen3.8.listing
   scp qwentescence:C:/Users/<user>/qwen3.8.listing ./
   $P verify --id qwen3.8-27b-q8_0 --listing qwen3.8.listing --host box
   ```

5. Wire the model into the keepalive. Check that it loads and generates. Run
   `scripts/shakeout.py`. Then add the backend to the config.

Pitfalls and timings from the Qwen3.8-27B fetch (dated 2026-08-15):

- Plan about 4 hours for a 27B dense model on the external disk. The fetch takes
  about 35 minutes. The BF16 conversion takes about 36 minutes and is limited by
  writes. Each `llama-quantize` run takes about 25 minutes. A copy to the box
  runs at about 14 to 20 MB/s, so 51 GB takes about an hour. Run the disk-heavy
  steps one after another.
- On the Metal device, `mlx_lm.convert` failed at save time for this model. Run
  it on the CPU device instead: call `mx.set_default_device(mx.cpu)` before
  `convert(...)`. The run takes about 20 minutes, and the output has the same shape.
- Windows reports a `Length` of 0 for a file that `sftp-server` still holds open.
  That does not mean the copy was cut short. Wait for the exit code of `scp`.
- Announce the copy and the probe separately in
  `C:\claude-coordination\QWEN_SERVER_NEGOTIATION.md`. Hash only the new
  directory on the box.
- A state file that shows `unarmed:empty-manifest` with `enforce=1` means the
  manifest has no entries to enforce yet. It is not a bypass.

### Add a llama.cpp build on the box

1. Record the release zip. The tool downloads it and hashes the zip and each member.
2. Copy the zip to the box with the marker, unzip it there, and verify the folder.

   ```bash
   $P add-runtime --tag <build>
   PROVENANCE_TRANSFER=1 scp <zip> qwentescence:C:/
   ssh qwentescence powershell ... Get-ProvenanceListing.ps1 -Root C:\llama-<build> -Out C:\Users\<user>\<build>.listing
   $P verify --id llama.cpp@<build> --listing <build>.listing --host box
   ```

The serving build on the box is `llama.cpp@b11541-patched`, which is an overlay
(see below). Do not change the serving build without checking the GPU memory
numbers too. See [Box GPU memory](DEVELOPMENT.md#box-gpu-memory).

### Overlay runtimes

An overlay is an official release zip in which one file, here
`ggml-vulkan.dll`, is replaced by a binary we built from a patch against that
release's source. The patch files are in `scripts/ops/patches/`:

- `vulkan-uma-honor-disable-host-visible-vidmem.patch` (the base patch)
- `vulkan-uma-honor-disable-host-visible-vidmem-b11541.patch` (for b11541, the serving build)
- `vulkan-uma-honor-disable-host-visible-vidmem-b12651-mix.patch`
- `vulkan-uma-honor-disable-host-visible-vidmem-b12722.patch`

The workflow `.github/workflows/llama-vulkan-patched.yml` builds the patched
DLL. It runs only when started by hand.

```bash
$P add-runtime --tag <build> --from-zip <official zip> \
   --overlay-dir <extracted patched artifact> \
   --overlay-repo Hellblazer/qwen-coprocessor-stack \
   --overlay-run <run id> \
   --patch scripts/ops/patches/<patch file> \
   --id llama.cpp@<build>-patched
```

The tool refuses in each of these cases. Each refusal names the next step.

- `--overlay-repo` is not in `overlay_repos`.
- Only some of the overlay flags are given.
- `PATCHED-BUILD.txt` is missing from `--overlay-dir`, or the folder holds any file other than the DLL and `PATCHED-BUILD.txt`.
- The DLL's hash or size does not match `dll_sha256` and `dll_bytes` in `PATCHED-BUILD.txt`.
- `base_tag` in `PATCHED-BUILD.txt` is not `--tag`, or its `patch` is not the name of `--patch`.
- The DLL is not a member of the official zip.
- `--patch` is not on disk.

The entry records an `overlay` object. It holds `repo`, `run_id`, `artifact`,
`file`, `sha256`, `bytes`, `base_tag`, `base_sha`, `patch_path`,
`patch_sha256`, `verification`, and `head_sha` when the check ran online. The
entry's `trust_tier` is `self-quantized`, not `origin`. One file in it is ours,
not the upstream file.

**Online check (the default).** The tool ties the local DLL to the run that
made it. It checks each point below.

- The run has `conclusion: success` on the patched-build workflow.
- The run's `head_sha` is a real commit on `--overlay-repo`, and a branch or tag
  of that repo contains it. A fork in the same network is not enough.
- The run's artifacts include one named `--overlay-artifact` (default
  `ggml-vulkan-<tag>-patched`) that has not expired.
- That artifact's zip holds a `ggml-vulkan.dll` and a `PATCHED-BUILD.txt` that
  match the local copies byte for byte, by sha256 and size.

Any mismatch refuses, and the message names the file and the reason.
`overlay.verification` records which mode ran: `online-artifact-hash`, or
`offline-unverified` when `--offline` was given. Offline mode stays allowed,
because GitHub artifacts expire. The b10867 artifact expires on 2026-12-11.
An old entry must still verify after that date.

**Timeouts.** Each GitHub read gives up after 60 seconds, and each read has a
120-second deadline in all. The commit lookup has the same bound at 30 seconds
a request and 120 seconds in all. The artifact zip, about 45 MB, has a 120-second
socket timeout and about 30 minutes in all. A timeout, a reset, a bad response
or a truncated zip is a refusal. Every refusal starts with `refusing:`.

**Auth.** The GitHub calls need a token. The tool uses `GH_TOKEN` or
`GITHUB_TOKEN` when set. Otherwise it runs `gh auth token`. With no token the
request goes out unauthenticated, and GitHub refuses it. The tool fails closed.

**Keepalive.** The keepalive takes the expected `/props` `build_info` from the
base tag. It removes the `-patched` suffix first. The provenance lookup still
uses the full directory name. When the entry has an `overlay`, the keepalive also
checks the overlaid file, such as `ggml-vulkan.dll`, with `check-path`. That check
tests membership and size only. A full byte check is `verify --root` or
`verify --listing`.

### Record files that were already on a host (adopt)

Use this for files that were copied before the protocol existed.

1. Hash the tree on the box. Do this in a service window.
2. Find the revision that published those hashes. Packagers re-quantize in
   place, so the filename alone does not identify a revision.
3. Record the entry, matched by hash. Nothing is downloaded.

```bash
$P match --repo unsloth/Qwen3-Coder-Next-GGUF --listing coder-next.listing
$P adopt unsloth/Qwen3-Coder-Next-GGUF --revision <sha from match> --listing coder-next.listing \
   --host box --allow-packager --derived-from Qwen/Qwen3-Coder-Next@<origin sha> --id <id>
```

A host may lawfully lack a file. Defender once quarantined a CPU-variant DLL
from a verified llama.cpp tree. Use `verify --allow-missing <glob>` for that
case. The entry then records the gap in `missing_on_host`. This option never
excuses a hash mismatch.

The 2026-08-15 adoption results are in the manifest notes. The box mmproj for
the retired Qwen3.6-35B-A3B model was not manifested, because it matches
`lmstudio-community` by name, size and hash but is not the repo's file. If the
box needs it again, re-acquire it from an allowlisted packager.

### Check after a disk event

On the Mac, run:

```bash
$P verify --id <id> --root <dir> --host mac
```

On the box, run `Test-Provenance.ps1 -Manifest <MANIFEST.json> -Id <id> -Root C:\models\... -TargetHost box`,
or make a listing and run `verify --listing`.

**Do not bulk-hash a disk that holds a model served with mmap.** The box's
external D: drive (OWC Aura Ultra IV) has dropped off the bus under sustained
reads. In 2026 it took `llama-server` down with it (`0xc0000006`). Announce a
service window in `QWEN_SERVER_NEGOTIATION.md`, or hash one file at a time with
the served model on `--no-mmap`. For the current box layout, see
[Box boot and reboot](DEVELOPMENT.md#box-boot-and-reboot).

### Check for upstream drift

`$P drift --all` fetches the Hugging Face metadata for each pinned sha. It downloads
the GitHub assets again and compares them with the manifest. The CI workflow
`.github/workflows/provenance.yml` runs schema validation, the tool's tests,
the hook tests, and `drift`. It runs on pull requests that change `models/**`
or the tool. There is no schedule, to limit cost.

## Enforcement points

| Point | What it enforces |
|---|---|
| The tool | Fails closed at each step. Each refusal names the sanctioned next step. `validate` checks self-built entries against `source_repos`. `add-source-build` runs the same checks before it writes. |
| The guard hook, `plugins/qwen-stack/hooks/provenance-guard.sh` | Runs before each Bash command. It denies raw downloads, unmarked weight copies, pickle loads and `trust_remote_code`. It asks before `QWEN_PROVENANCE_ENFORCE=0`. It is wired in the plugin and in `.claude/settings.json`. |
| The box keepalive, `scripts/ops/keepalive-coprocessor.sh` | Calls `provenance.py check-path <model> --host box` before each launch. It refuses unmanifested or unverified paths. It also refuses when the manifest is malformed or `python3` is missing. Only a well-formed empty manifest counts as bootstrap. `write_state()` records the manifest ids. The refusal line starts with `REFUSING to launch coder-box`. |
| The Mac keepalive, `scripts/ops/keepalive-mac.sh` | Uses `--host mac`. It gates the launch and the adopt of each slot: `vision-mac`, `reason-mac`, `coder-mac`, `embed-local`, `rerank-local`, and `inkling-mac`. The vision, reason and coder shards are checked by name and size. The embed and rerank GGUFs and the `llama-server` binary and dylibs they run are hashed, and so is the self-built inkling binary, at every spawn. The inkling GGUF is checked for size. |

**Escape hatch for unattended use.** The keepalive runs under launchd. An
environment variable in your shell does not reach it. To skip the check, do one
of these:

- Run `launchctl setenv QWEN_PROVENANCE_ENFORCE 0`, then
  `launchctl kickstart -k gui/$(id -u)/com.qwen.coprocessor-keepalive`.
- Add `EnvironmentVariables` with `QWEN_PROVENANCE_ENFORCE=0` to
  `~/Library/LaunchAgents/com.qwen.coprocessor-keepalive.plist`, then unload and load it.

Each skipped launch logs `PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0)`. Undo
the setting when the manifest is fixed: `launchctl unsetenv QWEN_PROVENANCE_ENFORCE`.

## Mac models with manifest entries

Four Mac slots have manifest entries. Each slot passes its gate before it
launches, and again when a server that is already running is adopted. The
manifest ids are these.

| Slot | Manifest id | What the gate checks |
|---|---|---|
| `vision-mac` | `qwen2.5-vl-7b-instruct-mlx-4bit@fdcc572e` | Every `*.safetensors` file and `tokenizer.json` of the pinned snapshot: name and size. The cache's `refs/main` must name the pinned sha. |
| `reason-mac` (off by default) | `qwen3.6-35b-a3b-mlx-4bit@38740b84` | The same checks as `vision-mac`. |
| `embed-local` | `bge-m3-gguf-q8_0@2d48f173` | The GGUF that `start-embed-server.sh` loads: sha256 and size. |
| `rerank-local` | `bge-reranker-v2-m3-gguf-q8_0@3093af03` | The GGUF that `start-rerank-server.sh` loads: sha256 and size. |

The embed and rerank gate finds the GGUF the way the start script does. It
reads `.env`, then `MODELS_DIR` (default `~/.qwen-coprocessor-stack/models`),
then the repo's `models/` folder. It hashes the file with
`--verify-sha256 --verify-max-mib 1024`. It passes the path it checked to the
start script in `QWEN_GATED_GGUF`. The script refuses to load any other path.

The llama-server of `embed-local` and `rerank-local` is the manifest entry
`llama.cpp@b12649-macos-arm64`, the official macOS arm64 release. `install-runtime`
puts it under `~/.qwen-coprocessor-stack/runtimes/llama.cpp-b12649-macos-arm64/`:

```bash
python3 scripts/ops/provenance/provenance.py install-runtime --id llama.cpp@b12649-macos-arm64
python3 scripts/ops/provenance/provenance.py runtime-path --id llama.cpp@b12649-macos-arm64 --runtimes-dir ~/.qwen-coprocessor-stack/runtimes
```

It reads the archive from `--archive`, else from the download cache that
`add-runtime` left, else downloads it from the entry's GitHub release. The
archive's sha256 must equal the entry's `zip:` row, and each member must equal
its own row, before anything is installed. The tree is built in a staging
folder and renamed into place. It refuses a member the manifest does not list,
a manifested file that is missing, a symlink that is not a bare name beside
itself, any other non-regular file, and an existing install folder that is not
identical, file modes included (it never overwrites or deletes one). Modes are set to 0755 for an executable and 0644 for the rest, whatever the archive says. The versioned-dylib symlinks
the release carries (`libggml.1.dylib` and the like) are recreated and are not
hashed on their own.

The keepalive gate hashes `llama-server` and every `*.dylib` in its folder
(the rpath is `@loader_path`, and ggml loads its backends from there). A symlink
must be a bare name that resolves in the same folder to a regular dylib. A
`*.so`, a dylib the entry does not list, or a count other than
`LLAMA_RT_DYLIB_COUNT` (17, the dylibs of the entry) refuses. The path comes from
`runtime-path`, unless `.env` sets `LLAMA_BIN` or `LLAMA_DIR`, as the start
scripts read them. The gate passes the path to the start script in
`QWEN_GATED_LLAMA_BIN`, and the script refuses another. For a server that is
already running, the gate also requires that its executable is that path and
that neither it nor any dylib beside it has changed since the process started. A refusal at adopt is
an `ALERT`, and the server is left running. `LLAMA_RUNTIME_ID` in the
keepalive's environment names another entry. A new build changes
`LLAMA_RUNTIME_ID`, `LLAMA_RT_DYLIB_COUNT` and the default in both start scripts together.

A refused launch gate is remembered for 60 seconds for each slot
(`QWEN_GATE_REFUSAL_CACHE_S`). A fixed manifest or file is seen within that
time. The bypass, `QWEN_PROVENANCE_ENFORCE=0`, is never remembered.

The embed and rerank files are described in
[embed, rerank and tokenize](integrations/embed-rerank-tokenize.md).

## Gaps in the provenance gate

These gaps remain in the code after the change that registered the four
models above.

- `check-path` checks name and size, and does not read the file, except where
  it hashes. It hashes the Mac inkling binary, the two bge GGUFs, and the llama.cpp binary and dylibs of `embed-local` and `rerank-local`. It does not
  hash the vision, reason, or coder snapshot shards. `provenance.py verify`
  hashes them when you run it.
- A running server that fails an adopt gate keeps running. The keepalive logs
  an `ALERT` and retries. It never stops the server. The box keepalive works the
  same way for an adopted server.

## Self-built runtimes (RDR-017)

A self-built runtime is a binary we compile from source. The source repo must
be in `source_repos`. Today that is `Hellblazer/phlegethon`, the engine. It was
`Hellblazer/erisinky` until 2026-11. The `erisinky@` entries were retired when
`phlegethon@dd2ebf9c3525` was added. The cartridge tool `Hellblazer/lethe`
(formerly `Hellblazer/inkling-ikv`) is planned for the next phase.

An entry has `kind: runtime`, `trust_tier: self-built`, `format: binary`,
`source: {host: local, repo, revision}` and a `build` object. The `build`
object records the repo, the commit (40 hex characters), the commit's first 12
characters, the Rust and Cargo versions, the `Cargo.lock` hash, the remap
targets, the link arguments, the target directory, the build command, the build
environment, the macOS SDK and linker versions, the Command Line Tools package
version, `reproduced_on` (the distinct build hosts, at least one), and `builds`
(one record per build, with the checkout path and an optional note). No other
`build` key is allowed. `build` is refused on every other trust tier.

Three names come from one commit. They are never used for one another:

| Name | Value | Source |
|---|---|---|
| Manifest `id` | `phlegethon@<commit12>` | `build.commit[:12]` |
| `/props` `build_info`, and the backend's `expected_build` | `phlegethon-<commit12>` | The commit baked in through `PHLEGETHON_COMMIT` |
| `files[0].path` | `phlegethon-<binsha12>/phlegethon` | First 12 characters of `files[0].sha256` |
| Install path | `~/.qwen-coprocessor-stack/runtimes/phlegethon-<binsha12>/phlegethon` | The same as `files[0].path` |

The recipe is chosen by `build.repo`. Today there is one profile.

`files` holds exactly one entry: the binary's sha256 and size.

`validate` refuses a self-built entry when any of these is true:

- `build` is missing, or `kind` is not `runtime`.
- `format` is not `binary`, or `source.host` is not `local`.
- `build.repo` is not in `source_repos`. A missing or non-list `source_repos` allows nothing.
- `source.repo` is not `build.repo`, or `source.revision` is not `build.commit`.
- The commit is not 40 lowercase hex characters, `commit12` is not 12 characters, or the binary hash is not 64 hex characters.
- `commit12` is not `commit[:12]`.
- `build_env` holds anything but `PHLEGETHON_COMMIT`, or its value is not `build.commit`.
- The `id` is not `phlegethon@<commit12>`.
- `files` does not hold exactly one entry, or its path is not `phlegethon-<binsha12>/phlegethon`.
- `builds`, when present, is not a list of `{host, worktree}` records. Worktree paths must be absolute, have no NUL character, and differ from each other when compared in lower case. A note must be 1 to 500 characters, with no control, bidi, zero-width or line-break character.
- `reproduced_on` is not the distinct hosts of the records, in the order they first appear.
- `verified_on` holds anything but `mac`. A `box` entry would let `check-path --host box` serve the binary. `verify --id <self-built id> --host box` prints `REFUSED`, writes nothing and exits 2. `verify --all --host box` prints `skipped` for each self-built entry, and does not count it toward the exit code. If nothing was checked, it also says so and still exits 0.
- A key outside the documented list appears on the entry, on `source`, or on `files[0]`. Refused keys include `local_path`, `hf_security`, `source.url`, `source.asset`, `derived_from*`, `quantized_by`, `remote_code_*`, `missing_on_host` and `overlay`.

Across the whole manifest, `validate` also refuses these cases:

- Two entries share an `id`, and at least one is self-built. Duplicate ids with no self-built entry are left alone.
- Two self-built entries share `commit12`, `files[0].path`, or an install directory.
- Any other entry has a path with a directory segment that starts with `phlegethon-`, compared in lower case. A path that ends with a separator is refused. So is a final segment named exactly like an install directory, `phlegethon-<12 hex>`. A file such as `phlegethon-notes.txt` is allowed.

`check-path` and `verify` never read `local_path` on a self-built entry. A hand-edited
manifest therefore cannot make the tier vouch for a different file.

`install-path` prints where the binary goes. It uses the same function that
`validate` uses for `files[0].path`:

```bash
$P install-path --id phlegethon@<commit12> [--runtimes-dir ~/.qwen-coprocessor-stack/runtimes]
```

It refuses a missing id, an entry that is not self-built, and a hash that is not
64 hex characters. It prints the path and checks nothing about the file. The
Mac keepalive calls it through `inkling_resolve_bin`. If that call times out or fails,
the keepalive refuses the launch. The naming rule therefore lives only in
`provenance.py` (PR #190).

`validate` also holds the pinned recipe. `link_args` must be exactly
`["-Wl,-S"]`. `remap_targets` must be exactly `["/build/phlegethon", "/cargo"]`.
`target_dir` must be `/tmp/phlegethon-build/target`.

`check-path` checks membership, status and size, by path or basename. With
`--verify-sha256` it also hashes the local file and compares the hash. That option
covers files up to 512 MiB, including small GGUF files such as an mmproj. `--verify-max-mib`
raises that cap for one call, up to 1 GiB. This narrows
the race window between the check and the launch. It does not close the window.
A file that is renamed over or rewritten after the hash is not caught.
Only the final path component is checked, so a symlinked directory is followed.
`check-path --verify-sha256` is not a replacement for `verify`. The Mac keepalive runs it
on the inkling binary at every spawn (`inkling_prov_ok`), and on the embed and rerank GGUFs
with `--verify-max-mib 1024` at each launch and adopt. The box keepalive does not use it.

### `add-source-build`

```bash
PHLEGETHON_COMMIT=<40-hex> bash scripts/phlegethon/build-facts.sh --worktree <wt> --binary <bin> --target-dir /tmp/phlegethon-build/target > facts.json
$P add-source-build --repo Hellblazer/phlegethon --commit <40-hex> --worktree <wt> \
    --binary <bin> --facts facts.json --build-command "<the exact command the build ran>" --host mac
```

The command takes `--manifest`, `--allowlist`, `--schema` and `--gh-api-base`,
like the other commands. It also takes `--notes` for the entry, and `--note TEXT`
for this build's record. There is no `--id`. The id is always `phlegethon@<commit12>`.
`--host` is `mac`, because the binary is a macOS binary. `--build-command` is required, because
`build-facts.sh` cannot know the command. The command needs Python 3.11 or later,
because it reads `rust-toolchain.toml` with `tomllib`.

The facts file is the JSON that `build-facts.sh` prints. It must hold these fields:
`host`, `commit`, `clean`, `rustc_vV`, `cargo_V`, `cargo_lock_sha256`, `rustflags`,
`target_dir`, `phlegethon_commit`, `macos_sdk`, `ld_v`, `clt_pkg_version`,
`worktree` and `binary{path,sha256,size}`. Facts without `worktree` come from an
older script and are refused. Run `build-facts.sh` again.

The command writes nothing unless all these checks pass. They run in this order,
so a check that needs the network runs last.

1. `--build-command` is not empty, and `--commit` is 40 lowercase hex characters.
2. `--binary` is a regular file and not a symlink.
3. The facts file is a JSON object with every field above. `clean` is `true`.
   `binary.sha256` is 64 hex characters. Older flat fields (`sha256`, `size`,
   `sdk_version`, `ld_version`) are not read.
4. The facts' `commit` is `--commit`, and the facts' `worktree` is `--worktree`.
   The facts were taken in the checkout being recorded.
5. `git rev-parse HEAD` in the worktree equals `--commit`. The worktree is its own top level.
6. `git status --porcelain --untracked-files=all` is empty. An untracked file counts.
7. `rust-toolchain.toml` at the commit parses as TOML and sets `channel = "1.95.0"`.
8. The facts' `rustc -vV` output has the `rustc 1.95.0` banner and the
   `release: 1.95.0` line. A nightly build with that number is refused.
9. `rustflags` holds exactly the two remap targets (`/build/phlegethon` and `/cargo`)
   and exactly one link argument, `-C link-arg=-Wl,-S`. Any other flag, or a token
   with a quote, a backslash, or whitespace other than the space character, is refused.
10. `target_dir` is `/tmp/phlegethon-build/target`.
11. The facts' `phlegethon_commit` is `--commit`.
12. The facts' `binary.sha256` and `binary.size` match the `--binary` file.
13. The new entry passes `check_self_built_entry`. This check confirms that `--repo` is in `source_repos`.
14. No entry with this id exists yet. A rebuilt commit is not overwritten. Remove the
    old entry on purpose, or record a second build with `record-reproduction`. The
    new manifest validates against the schema. A second commit that gives a byte-identical
    binary would share the install directory, and that is refused.
15. GitHub's `/repos/<repo>/commits/<commit>` returns that sha, and the commit is
    reachable from a branch or tag of `<repo>`. The tool then compares the commit with
    the default branch, the other branches and the tags. It reads at most 200
    refs. Each listing reads 100 refs a page, up to 5 pages. Only a 404 counts as "not contained". Any other error, including a rate
    limit or a 5xx after retries, is a refusal that names the status. The whole
    ref check has a 120-second budget, and each request has 30 seconds.
    A commit beyond the 200th ref is refused, and the message says so.
    The tool checks the ref and does not record it on the entry.
16. The manifest is read again just before the write. If another writer changed it
    during the lookups, nothing is written.

RUSTFLAGS are compared by meaning, not as text. The string is split on the ASCII
space, as cargo 1.95.0 splits it. Runs of spaces collapse. There is no quote or
escape handling. Remap sources are host paths, so they are not compared. The
manifest stores the sorted, unique remap targets and link arguments.

The manifest is written to a temporary file in the same directory, then renamed
over the original. The permission bits are kept. A failed write leaves the old file in place.

### `record-reproduction`

G2a asks for two clean builds that give the same binary. On the laptop both
builds run on one host, so the host cannot tell them apart. The checkout path can.
Each build is therefore recorded as `build.builds[] = {host, worktree}`.
`add-source-build` writes the first record. `record-reproduction` appends each later one.

```bash
# in a fresh checkout of the same commit, at another path, with /tmp/phlegethon-build/target removed first
PHLEGETHON_COMMIT=<40-hex> bash scripts/phlegethon/build-facts.sh --worktree <wt2> --binary <bin2> --target-dir /tmp/phlegethon-build/target > facts2.json
$P record-reproduction --id phlegethon@<commit12> --worktree <wt2> --binary <bin2> --facts facts2.json --host mac
```

It makes no network call and runs no build. It refuses, and writes nothing, when
any of these holds:

1. The id names one self-built entry, the manifest validates, and the entry has a `builds` list.
   An entry written before `builds` existed is refused by name. Record it again with `add-source-build`.
2. Toolchain: `clt_pkg_version`, `ld_v` and `macos_sdk` equal the entry's. A mismatch
   prints `setup error: toolchain differs`. This is not a reproduction result.
3. The facts' `worktree` is `--worktree`. The worktree's HEAD is the entry's commit,
   the tree is clean, and the binary is a regular file whose hash matches the facts.
4. Inputs: `commit`, `phlegethon_commit`, `rustc_vV`, `cargo_V`, `cargo_lock_sha256`,
   the remap targets, the link arguments and `target_dir` all equal the entry's.
   A mismatch prints `inputs differ`, with each field named.
5. Checkout: the worktree path is not already in `builds`. The comparison is in
   lower case, and it uses `os.path.samefile`. A repeat of the same call is refused
   as `same checkout, not a reproduction`.
6. The binary's sha256 equals `files[0].sha256`. A mismatch prints `not reproduced`.
   The entry stays as it was, and the mismatch goes to the maintainer.
7. The manifest as it would be written passes all the checks, and it is unchanged on disk since it was read.

On success, the tool appends `{host, worktree}` (and the note, if given) to `builds`.
It adds the host to `reproduced_on` if the host is not there. Then it renames the new file into place.

#### What the record proves

Two `builds` records at different checkout paths, with equal toolchain and
inputs and a byte-equal binary, prove exactly that. They do not prove:

- That the pinned target directory was removed before the second build. Nothing in the facts shows that the directory was empty.
- That the binary is not a copy of build 1. A binary hashed in one place and moved into another checkout's target directory is not seen.
- That no ignored file was present. `git status` does not list ignored files, and `build-facts.sh` does not use `--ignored`.
- That the facts are true. The facts file is unsigned JSON. A hand-edited file that has the right worktree, clean flag, toolchain and binary hash passes every check. The checks catch honest mistakes, such as the wrong checkout, a stale facts file or a dirty tree. They do not catch someone who means to deceive.
- That the build used the recorded `RUSTFLAGS` and `PHLEGETHON_COMMIT`. These values are read from the shell that ran `build-facts.sh`, not from the build. Run `build-facts.sh` in the same shell that ran the build.

`--note` is where the person making the build says what the record cannot show.
An example is `--note "pinned target dir removed before build"`. The tool stores the
note as the recorder's claim and does not check it.

A recorded worktree that no longer exists is compared by its key only: the path,
lower-cased, without a trailing `/`. So a checkout recreated at the same path counts as the same checkout.

## Files

| Path | Role |
|---|---|
| `models/MANIFEST.json` | The record. Changed only by the tool. |
| `models/manifest.schema.json` | The schema (a subset of draft-07). |
| `scripts/ops/provenance/provenance.py` | The tool. Standard library only. |
| `scripts/ops/provenance/allowlist.json` | The trust lists. |
| `scripts/ops/provenance/tests/` | Unit tests. They use a fake Hugging Face and GitHub server on port 0. |
| `scripts/ops/win/Get-ProvenanceListing.ps1` | Box: hashes a tree and writes a listing. |
| `scripts/ops/win/Test-Provenance.ps1` | Box: verifies a manifest entry in place. |
| `scripts/ops/win/Get-ProvenanceCheckPath.ps1` | Box: membership check. |
| `plugins/qwen-stack/hooks/` | The guard hook and its tests. |
| `plugins/qwen-stack/skills/provenance/` | The skill. |
| `.github/workflows/provenance.yml` | CI. |
