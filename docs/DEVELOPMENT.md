# Development and operations

This page covers how to build and test the code, how a release is cut, and how
the two hosts are run. For the design, read the [Architecture](ARCHITECTURE.md).
For usage, read the [User Guide](USER_GUIDE.md).

The repository has two code bases. The TypeScript MCP supervisor lives in
`mcp-bridges/qwen-agent-server/`. The Python evaluation harness lives in
`scripts/coding-eval/`. Each has its own tests. They share one contract, which
the contract section describes.

Terms used on this page:

- **Backend**: one model server that the supervisor can call, such as `coder-box`.
- **Pool**: the set of backends the router chooses from for automatic work.
- **Supervisor**: the MCP server process. Claude Code starts one for each Claude
  Code session. A Claude Code session is one run of the Claude Code process.
- **Qwen session**: one stateful task that `qwen_spawn` starts inside the
  supervisor.
- **Keepalive**: a script that a macOS LaunchAgent runs. It starts a model
  server, watches it, and restarts it when it fails.
- **Slot**: one server that `keepalive-mac.sh` holds on a fixed port.
- **Manifest**: `models/MANIFEST.json`, the list of model and runtime files the
  stack may serve.

---

## Build and test the supervisor

Run these commands in `mcp-bridges/qwen-agent-server/`.

1. `npm install`. This installs dependencies. No install script runs.
2. `npm run build`. This compiles `src/` to `dist/` with `tsc`. The build must
   be clean before anything ships.
3. `npm test`. This runs the unit tests. They need no backend. It skips
   `tests/integration/`.
4. `npm run typecheck:tests`. This type-checks the test files.

To run one test file, use `npx vitest run tests/backends.test.ts`.

The package runs the build again before it is published (`prepublishOnly`).

## Integration tests: which need a model server

`npm run test:integration` runs the tests in `tests/integration/`. A test that
needs a model server on `localhost:8080` skips when that port does not answer.

The file `sdk-behavior.test.ts` holds four SDK pin tests. Pins 1 to 3 need the
backend. Pin 4 does not, so CI runs pin 4 on every pull request. See
[The SDK pin policy](#the-sdk-pin-policy).

## Evaluation harness (Python): setup and offline gate

Create the virtual environment once. The `.venv` folder is gitignored.

```bash
cd scripts/coding-eval
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
```

Run the offline gate for any change to the contract. These suites must pass:

```bash
.venv/bin/python -m pytest \
  tests/test_contract_conformance.py \
  tests/test_run_arm.py \
  tests/test_swebench_decoupling.py -q
```

`pytest tests/ -q` is not fully offline. `tests/test_subset.py` downloads a
SWE-bench snapshot over the network. To skip it, run
`pytest tests/ -q --ignore=tests/test_subset.py`. A live eval needs Docker, a
served backend, and `swebench`.

## Other test suites and what they need

| Suite | Command | Needs |
|---|---|---|
| Manifest schema | `python3 scripts/ops/provenance/provenance.py validate` | Python 3 |
| Provenance tool | `python3 -m unittest discover -s scripts/ops/provenance/tests -v` | Python 3, no network |
| Upstream drift | `python3 scripts/ops/provenance/provenance.py drift --all` | Network. Checks each manifest entry against its upstream. |
| Provenance hook guard | `bash plugins/qwen-stack/hooks/tests/test-provenance-guard.sh` | bash |
| Keepalive (macOS) | `/bin/bash scripts/ops/tests/test-keepalive-mac-inkling.sh`, and the other `test-keepalive-*.sh` scripts in that folder | macOS. `/bin/bash` is version 3.2. |
| Phlegethon build facts | `/bin/bash scripts/phlegethon/test-build-facts.sh` | macOS with the Xcode command line tools |

CI runs the keepalive-mac inkling slot test (which runs
`test-keepalive-mac-gates.sh`) and the build-facts test twice: once with Python
3.12 and once with the system Python 3.9. The keepalive can fall back to the
system Python, so both versions are tested. It also runs the three coder-mac
tests (`test-keepalive-mac-coder.sh`, `-coder-launch.sh`, `-coder-live.sh`),
the first under both Pythons and the other two under 3.12.

## End-to-end shakeout against a live endpoint

Against a live endpoint:

```bash
QWEN_URL=http://<host>:<port> python3 scripts/shakeout.py
```

The script covers chat, JSON-schema output, tool calling, vision and OCR,
tokenize, embed, and rerank. Vision tests fail on text-only models by design.

---

## Where to start in the code

The file names say what each file does. The [Architecture](ARCHITECTURE.md)
explains how the files fit together. There are two entry points.

- **Supervisor** (`mcp-bridges/qwen-agent-server/src/`): start at `server.ts`
  (the tool surface) and `backends.ts` (the router). `session.ts` is the state
  machine for one qwen session. `dispatch*.ts` holds the executor contract. `types.ts`
  holds the wire types.
- **Eval harness** (`scripts/coding-eval/`): `run_arm.py` is the shared fairness
  core. `arm_a.py`, `arm_b.py` and `arm_c.py` are the three drivers.
  `orchestrate.py` runs all three.

---

## The RDR lifecycle: from design record to closed work

Design decisions are written as RDRs (Research-Design-Review documents) in
[`docs/rdr/`](rdr/) before they are built. The conexus plugin skills drive the
lifecycle:

```
rdr-create → rdr-research → rdr-gate → rdr-accept → (implementation phases) → rdr-close
```

- **create** writes the document and gives it the next sequential ID.
- **research** records findings. Each finding is checked where possible.
- **gate** runs structural, assumption, and AI-critique checks. It must return
  PASSED before the RDR can be accepted.
- **accept** marks the RDR ready and produces a plan in phases.
- **close** writes a post-mortem and a cross-check between the RDR's
  `§Approach` items and the beads that closed them.

At each phase boundary, the `phase-review-gate` skill compares the `§Approach`
items with their closing beads. This catches scope that was quietly dropped
before it grows. The index of all RDRs and their status is
[`docs/rdr/README.md`](rdr/README.md). RDR-001 is the primary design document.
RDRs 007 to 011 form the dispatch-contract set.

### Review discipline: two reviews before each pull request

A non-trivial change gets two reviews before its PR. First,
`code-review-expert` checks correctness, security, and line-level bugs. Then
`substantive-critic` checks unvalidated assumptions, scope drift, and fit with
the spec. The two reviews find different problems. Neither replaces the other.

---

## The contract and conformance discipline

The dispatch contract ([Architecture](ARCHITECTURE.md#how-the-dispatch-contract-is-built-in-layers))
crosses two languages. The supervisor, written in TypeScript, produces the wire
shape. The eval harness and any other consumer, written in Python, reads it.
The project has no shared schema compiler. Instead, one golden fixture file is
checked by a test on each side, so any drift makes a test fail.

Both suites check the four-kind `Artifact` union and the shape of each kind
against this one file. To change the contract:

1. Change the fixture and both suites in the same commit. If only one side
   changes, the other side's test fails. That is the purpose of the check.
2. The four-kind union (`patch | value | entity | tier`) does not grow unless a
   real consumer needs a new kind. A fifth kind is a design decision.
3. The executor emits only `patch` and `value`. The `entity` and `tier` kinds
   belong to the orchestrator. Do not wire an entity or tier producer into the
   executor. That contract is for the downstream host. See
   [`docs/contracts/harvest-producer-contract.md`](contracts/harvest-producer-contract.md).

The conformance suites are part of the offline gate. A drift therefore fails CI
and does not show up later, at integration time.

---

## Evaluation methodology

The harness has rules for measuring results. A mistake against any of these
rules gives numbers that look right and are wrong.

- **Never compare numbers across harnesses.** The gap between a vendor's own
  scaffold and a standard scaffold is 10 to 30 points. Before you trust any
  other number, reproduce a known anchor in your own harness. For example,
  Claude Sonnet scored 65% in mini-swe-agent.
- **Check a subset against gold patches before you trust it.** Gold patches
  must score about 100%. Some instances are broken or flaky (Lite 36/40,
  Verified 46/50). Exclude them. Build images one at a time, because parallel
  cold builds report false out-of-memory failures.
- **`temperature=0` makes Qwen-coder loop.** With the same context, the model
  sends the same command again, hits the step limit, and returns an empty patch.
  Use the model's intended sampling, for example temperature 0.7 and top-p 0.8.
- **A generation limit that is too low cuts off tool calls.** A tool call cut
  in the middle cannot be parsed, and the run stalls. Set the limit high, for
  example 16384, but keep it bounded.
- **Vendor SWE-bench numbers do not reproduce in minimal harnesses.** Models
  trained for agentic work hold up across harnesses. Other models do not.
- **Best-of-k gains do not survive a random sample.** A lift seen on an enriched
  sample came from unstable instances, not from a real gain in the selector.
- **Scoring images changed on 2026-11-22.** Earlier scores came from images
  built locally. Later scores use the prebuilt `swebench/` images, which is the
  default of `score.py`. Each report records its `namespace`. Emulation can
  crash a test run and mark it unresolved, so re-score any
  `crash_suspect_ids` before you trust a count.

Fuller write-ups: [`docs/qwen-coding-agent-eval.md`](qwen-coding-agent-eval.md)
and [`docs/history/qwen-coding-agent-eval-postmortem.md`](history/qwen-coding-agent-eval-postmortem.md).

---

## CI and release workflows: what runs and when

The workflows run in these cases. No workflow runs when a change merges to
`main`, because each pull request is tested before it merges.

```mermaid
flowchart LR
  PR["Pull request to main"] --> CI["ci: build, typecheck, unit and integration tests"]
  PR -->|"keepalive-mac, plist, phlegethon or manifest paths change"| KT["keepalive-tests: macOS runner"]
  PR -->|"models/ or provenance tool changes"| PV["provenance: schema, tool tests, upstream drift"]
  MAN["Manual run"] --> LV["llama-vulkan-patched: builds a patched ggml-vulkan.dll"]
  TAG["Tag vX.Y.Z pushed by the releaser"] --> REL["release: parity check, build, tests, npm publish, GitHub Release"]
```

| Workflow | Runs when | What it does |
|---|---|---|
| `ci` | Pull request to `main`, or a manual run | Typechecks, builds, and runs the unit and integration tests for the supervisor. Pin 4 always runs. |
| `keepalive-tests` | Pull request to `main` that changes `scripts/ops/keepalive-mac.sh`, `scripts/start-embed-server.sh`, `scripts/start-rerank-server.sh`, a plist example in `scripts/ops/`, `scripts/ops/tests/`, `scripts/ops/provenance/`, `scripts/phlegethon/`, `models/MANIFEST.json`, `models/manifest.schema.json`, or the workflow file itself. A manual run also starts it. | Runs the macOS tests for `keepalive-mac.sh` (the inkling slot, the gates, the coder-mac slot), the bind test for the embed and rerank start scripts, and the phlegethon build facts. It runs on `lab-mac-s` on the hellmini pool. When the repo variable `QWEN_COPROCESSOR_STACK_CI_POOL` is `off`, a pull request skips the job, and a manual run uses hosted `macos-15`. A pull request from a fork also skips it. The job does not run `keepalive-coprocessor.sh`. |
| `provenance` | Pull request to `main` that changes `models/`, `scripts/ops/provenance/`, or the workflow, or a manual run | Checks the manifest against its schema, runs the tool's unit tests, checks upstream drift (metadata only for models, asset bytes for runtimes), and runs the hook guard tests. |
| `llama-vulkan-patched` | Manual run only | Builds a patched `ggml-vulkan.dll` for a chosen release tag. It is a build tool, not a gate. |
| `release` | Push of a tag that matches `v*` | Checks that the tag matches `package.json`, builds, runs the unit tests (including version parity), publishes to npm with Trusted Publishing (OIDC, no npm token), and creates a GitHub Release from the CHANGELOG. |

---

## Release process

The plugin uses pinned sources. The marketplace entry names an immutable
release tag as its source ref. The `main` branch can move on without affecting
installed plugins. A user's installed plugin changes only when a new tag is cut
and the bump script moves that ref.

The supervisor ships as the npm package `qwen-agent-server`. The plugin's
`mcpServers` entry runs it with `npx -y qwen-agent-server@<version>`.

There are five version sites. Editing them by hand caused a release with
mismatched versions once. Use the script instead:

```bash
scripts/bump-version.sh <X.Y.Z>   # rewrites all five sites, adds a CHANGELOG stub, then checks them
```

The five sites the script keeps in step:

1. `mcp-bridges/qwen-agent-server/package.json` (and `package-lock.json`).
2. `mcp-bridges/qwen-agent-server/src/version.ts`, the `SUPERVISOR_VERSION` value.
3. `.claude-plugin/marketplace.json`, the `.metadata.version` and
   `.plugins[0].version` fields.
4. `.claude-plugin/marketplace.json`, the `.plugins[0].source.ref` field
   (`"v<X.Y.Z>"`).
5. `plugins/qwen-stack/.claude-plugin/plugin.json`, the `version` field and the
   `qwen-agent-server@<X.Y.Z>` npx pin.

Then the steps are:

1. Fill in the CHANGELOG section for the release.
2. Open a pull request to `main`. CI runs on it.
3. Merge the pull request.
4. The releaser tags the merge commit `vX.Y.Z` and pushes the tag. This starts
   `.github/workflows/release.yml`.

The releaser makes the decision to release. An AI agent can prepare the branch
and the pull request, but the tag push is a human step.

The test `tests/version.test.ts` checks that `SUPERVISOR_VERSION` matches
`plugin.json` and both version fields in `marketplace.json`. A missed site
fails CI. The fourth site, `source.ref`, is set by the bump script, but no test
checks it. Do not edit it by hand.

Release when users would notice the change. A set of related pull requests
can ship in one bump.

---

## Operations

The reference setup has one Mac and one Windows machine called `qwentescence`.
The Windows machine is called "the box" in this document. The box runs one
large model server. The Mac runs several smaller model servers. Each rule below
came from a real failure. The dates show when each rule was set.

```mermaid
flowchart LR
  subgraph MAC["Mac (M4 Max, 128 GB, MLX and llama.cpp)"]
    SUP["Supervisor (one per Claude Code session)"]
    KM["keepalive-mac.sh (launchd)"]
    KM --> VM["vision-mac :8083"]
    KM --> CM["coder-mac :8085"]
    KM --> IM["inkling-mac :8086 (pin_only)"]
    KM --> EM["embed-local :8081"]
    KM --> RM["rerank-local :8082"]
  end
  subgraph BOX["Box qwentescence (Windows, 64 GB reserved for the GPU)"]
    LS["llama-server :1235 (coder-box)"]
  end
  KC["keepalive-coprocessor.sh (launchd, ssh -n)"] -->|"launches and probes over ssh"| LS
  SUP --> VM
  SUP --> CM
  SUP --> EM
  SUP --> RM
  SUP --> LS
```

### Box hardware

- The box is `qwentescence`, a Windows machine with an AMD Radeon 8060S
  integrated GPU on a Ryzen AI Max+ 395. It has 128 GB of unified memory and
  about 256 GB/s of memory bandwidth.
- The BIOS reserves 64 GB of memory for the GPU. This reserved amount is called
  the carve. Windows gets the remaining 63.6 GB. The pagefile is fixed at 128 GB.
  This was the best setting measured (set 2026-09-12). Do not raise the carve.
  The board allows 96 GB, but a larger carve leaves less memory that the GPU can
  use (see [Box GPU memory](#box-gpu-memory)).
- The Mac is an M4 Max with 128 GB of unified memory and about 546 GB/s of
  bandwidth. It serves models with MLX.
- Decoding speed depends on memory bandwidth more than on capacity. Models with
  30 to 120 billion parameters, of which few are active per token, fit on both
  machines. On the box, density costs more than size. gpt-oss-120B (5.1 billion
  active, 63 GB) measured 47 tokens per second inside the carve. Dense
  Qwen3.8-27B measured about 13.

### Box GPU memory

The box has one GPU memory ceiling, and it comes from Windows, not from the carve.

- Usable dedicated video memory is the smaller of the carve and the memory
  Windows can see. Overflow goes to shared memory, which is about half of
  Windows RAM. In short: capacity = min(carve, RAM) + RAM / 2.
- Plan on about 62 GB of dedicated memory for one model's weights, its KV cache
  (the per-token memory of the context), and its compute.
- Run one llama-server with one large model. Never run two large models at once.
  Two large models crashed the box.
- A load that fails shows `vk::Queue::submit: ErrorOutOfDeviceMemory`. llama.cpp
  still reports free memory that it cannot use. Check GPU dedicated usage and
  "Available MBytes" in Windows. Do not judge a build by tokens per second
  alone.
- Shared memory is the same LPDDR5X memory at the same bandwidth, so spilling
  into it is not slow. Spilling into the pagefile is slow.
- Coder-Next at Q6_K did not fit. Its weights reached 61.85 GB dedicated, and
  context creation then failed (2026-09-13). UD-Q5_K_XL fits only up to a
  131K context. Q4_K_XL at 262K was the better trade, so it is the served model.
- An older note said that 58 GB or more out-of-memory on every build. That note
  was wrong. The headroom it saw came from a model served out of the pagefile.

### The box: served model and llama-server build

- The served model is Qwen3-Coder-Next UD-Q4_K_XL, a text-only model. It runs
  from `C:\models\qwen3-coder-next\` on the patched build
  `C:\llama-b11541-patched\`. The server listens on port 1235 and is the
  `coder-box` backend. Promoted 2026-09-13.
- Coder-Next needs the Gated-DeltaNet normalization fix (upstream PR 28068).
  Build `b10867` has the fix. Build `b9596` does not. The serving build,
  `b11541-patched`, is upstream `b11541` plus the local patch described below.
- Environment: `GGML_VK_DISABLE_HOST_VISIBLE_VIDMEM=1`.
- Flags: `--ctx-size 262144 --ubatch-size 1024 --batch-size 4096 --flash-attn 1 --jinja`.
- Do not pass `-lm mmap`. It places the model the same way but leaves Windows
  with 6.7 GB of memory instead of 53.9 GB.
- Do not pass `--kv-unified`. It caused a cancel-task stall in b9090. Do not
  use `--cache-reuse`. It caused an agentic stall.
- Measured 2026-09-13: 53 GB dedicated, 52.7 GB available, 42 to 45 tokens per
  second decode (30 at 65K depth). The agentic
  battery passed 9 of 9, with a median of 0.90 minutes.
- Build history. The b11541 build measured on 2026-10-10 against b10867 with the
  same model and flags: prefill of 512 tokens 956 against 656 tokens per second,
  decode 45.0 against 45.8. The battery median was 43.2 s against 50.6 s. The
  carve held at 53.7 GB dedicated. Results are in
  `extensions/qwen-toolkit/battery/results/`.
- Upstream llama.cpp PR #22930 (first in b9668) changed how UMA devices
  (GPUs that share system memory) allocate memory. It has no opt-out. Builds
  b9596 and b9667 kept 28.17 GB dedicated. b9668 fell to 0.07 GB. The patch
  `scripts/ops/patches/vulkan-uma-honor-disable-host-visible-vidmem-b11541.patch`
  makes the environment variable above work again without changing the default.
  Check the patch again for every new build.
- When the build changes, update `expected_build` for `coder-box` in the same
  change. Otherwise the health probe reports the backend unhealthy, and the
  router drops it.
- Older builds stay on disk as reverts. `D:\llama-b9596\` is the revert for
  Qwen3.8.

### The box: keepalive

The keepalive is `scripts/ops/keepalive-coprocessor.sh`. A launchd LaunchAgent
runs it from `scripts/ops/com.qwen.coprocessor-keepalive.plist.example`. It
holds the box server over SSH, restarts the server when it fails, and does not
depend on a login shell. It runs from the git worktree, so switching branches
changes what production runs.

At start, the keepalive does these steps in order:

1. **Interactive-session guard.** It waits, with no time limit, until a logged-in
   desktop session exists. The server cannot reach the GPU from session 0, and
   SSH answers before anyone logs in.
2. **Preflight.** It refuses to launch unless all of these hold:
   - The carve is 64 GB.
   - The pagefile is fixed at 128 GB.
   - Exactly one launcher exists. No program in a Startup folder, no enabled
     scheduled task, and no service has a name that contains `qwen` or `llama`.
     Tasks named `qwent-usage*` are ignored.
   - No inbound firewall Block rule exists for `llama-server.exe`.

   `QWEN_PREFLIGHT_ENFORCE=0` skips the preflight. It is a logged escape hatch.
3. **Provenance gate.** The files that will run must match the manifest. The
   `QWEN_PROVENANCE_ENFORCE=0` skips the gate. It is a logged bypass.
4. **Launch.** If the launch SSH session ends before port 1235 answers, the
   keepalive logs the SSH return code and retries. The backoff runs from 20 s
   to 280 s. This replaces a single wait of up to 20 minutes.
5. **Post-load check.** GPU dedicated memory must land in the expected range.
   If it does not, the model is in shared or pageable memory. This is the
   class of failure that PR #22930 caused. Liveness and tokens per second do not
   reveal it, so the check is required.
6. **Adopt.** If a server is already running, the keepalive adopts it and does
   not restart it.

The keepalive follows these rules for SSH and shell use. Each rule came from a
real failure.

- Use `ssh -n`. A backgrounded SSH that reads stdin gets SIGTTIN under launchd
  and stops the daemon.
- Guard every `kill`. `kill 0` signals the whole process group, and the
  keepalive ends itself in a loop.
- Use `--log-file`, not a shell redirect nested inside the command.

#### Inference stall reclaim (since 2026-11-28)

A server can answer `/health` and still never finish a request. On 2026-11-26
and 2026-11-27, one server hung for about 22 hours. The probe logged "timed out"
each time and took no action. The keepalive now handles this case.

- A hard failure relaunches the server at once. A hard failure is a 60 s probe
  timeout while a slot is idle, an HTTP status other than 200 or 503, or a 200
  response with no content.
- A stall counts toward `QWEN_PROBE_STALL_MAX`. The default is 5, the minimum is
  3, and 0 disables the feature. At the default, the limit is about 30 minutes.
  A stall is a timeout with no idle slot, or with all slots busy and no sign of
  progress since the last probe.
- Progress comes from a moving counter in `/slots`. If `/slots` cannot be read,
  progress comes from a change in the size of `C:\logs\coder-box.log`, read over
  SSH through an open file handle. A request that is still running moves the
  counters and resets the stall count. A state that is unknown is never counted
  as a stall.
- Both paths share a budget of 2 relaunches. When the budget is used up, probing
  stops (`probe_off` is 1 in the state file). The keepalive then logs an alert
  each hour and sends a macOS notification. `QWEN_KEEPALIVE_NOTIFY=0` mutes the
  notification. Probing resumes when a passive probe passes.
- A relaunch goes through `start_coder`, which runs the preflight and the
  provenance gate before it stops the old server. A notification about a relaunch
  can therefore be followed by a refused relaunch. Check the log.
- `QWEN_KEEPALIVE_SELFTEST=1` checks the interactive guard and the assertions
  against the live box. It launches nothing.
- A keepalive restart adopts the running server and resets every count. On
  2026-11-28 the restart caused no downtime.

#### The box state file

The keepalive writes `C:\claude-coordination\qwen-server-state.json` on every
relaunch. Its fields are these:

- `pid_source`: how the server's process ID was found (`owner-query`,
  `caller-verified`, or `tasklist-fallback`).
- `provenance`: the gate result, with `gate`, `gate_reason`, `gate_class`,
  `gate_pid` and `gate_at`. A `gate` of `launch-pass` means the files matched the
  manifest at `gate_at`. `gate_class` is `transient` for a box read error or a
  timeout, `definitive` for any other refusal, and `none` when no failure
  stands.
- `inference_probe`: stall counts, the threshold, the number of relaunches,
  `probe_off`, `held`, and `last_reason`.

An adopted server is checked again when its process ID changes, and then every
hour. A failed check on an adopted server raises an alert. It does not stop the
server.

### Box boot and reboot

- Auto-login is on. Sysinternals Autologon stores the password as an LSA
  secret. The password is not in plain text.
- The keepalive survives an unattended reboot. This was tested on 2026-09-12.
  The server was serving again 111 seconds after the reboot, with no input.
- Do not add a boot task or a Startup program. A scheduled task runs in
  session 0, where the GPU is not available. An enabled task that matches the
  name rules also makes the preflight refuse to launch.
- `Start-Process -WindowStyle Hidden` ends when the SSH session ends. The
  keepalive holds the box server. Start and stop the server through the
  keepalive, not by hand over SSH.
- Since 2026-10-15, drive `D:` is the external OWC drive again. It holds other
  models, the reverts, and the `D:\claude-coordination` stub. Nothing that
  serves depends on it. The served model and runtime are on `C:` since
  2026-10-09. On the OWC controller (VEN_1DBE&DEV_5236), keep
  `DisableRuntimePowerManagement=1` and `DisableD3Cold=1` in StorPort. The
  controller crashed the host three times in October 2026 when its power state
  changed.

### Box coordination

A Claude instance on the box manages it locally. Changes to the server
are coordinated through the append-only channel
`C:\claude-coordination\QWEN_SERVER_NEGOTIATION.md`. Announce a service window in
that file before you start or stop a server. The `C:` copy of
`C:\claude-coordination` is the live one. `D:\claude-coordination` is a stub.

Box `curl` has a quirk. Full, unranged HTTPS downloads from Hugging Face and
GitHub CDNs stall at 0 bytes. Download on the Mac and copy the file to the box
over the LAN. Use the provenance tool for the copy, as described in
[MODEL_PROVENANCE](MODEL_PROVENANCE.md).

### Mac: model slots

The Mac keepalive is `scripts/ops/keepalive-mac.sh`. It runs as a LaunchAgent.
It holds these slots:

| Slot | Port | Model and runtime | Notes |
|---|---|---|---|
| `embed-local` | 8081 | bge-m3, llama.cpp (`start-embed-server.sh`) | Manifest `bge-m3-gguf-q8_0@2d48f173`, run by the manifested `llama.cpp@b12649-macos-arm64` release (`provenance.py install-runtime`). The GGUF, the `llama-server` binary and its dylibs are hashed at launch and at adopt. An adopted server must run the gated binary. The start script runs and loads only the paths the gate checked (`QWEN_GATED_LLAMA_BIN`, `QWEN_GATED_GGUF`). |
| `rerank-local` | 8082 | bge-reranker-v2-m3, llama.cpp (`start-rerank-server.sh`) | Manifest `bge-reranker-v2-m3-gguf-q8_0@3093af03`. Checked the same way as `embed-local`. |
| `vision-mac` | 8083 | Qwen2.5-VL-7B, MLX (`mlx_vlm`) | The only vision backend. Manifest `qwen2.5-vl-7b-instruct-mlx-4bit@fdcc572e`. The server loads the pinned snapshot with `HF_HUB_OFFLINE=1`. The `vision-mac` backend's `model` in `config.json` must be the snapshot path, not the repo id (see [Reload a keepalive](#reload-a-keepalive)). |
| `reason-mac` | 8084 | Qwen3.6-35B-A3B, MLX (`mlx_lm`) | Off by default. Manifest `qwen3.6-35b-a3b-mlx-4bit@38740b84`. Gated like `vision-mac` when enabled. |
| `coder-mac` | 8085 | Qwen3-Coder-Next 4-bit, MLX (`mlx_lm`), about 45 GB resident | Pooled with `coder-box`. |
| `inkling-mac` | 8086 | Inkling 2 Mini Q4_K_M, served by `phlegethon serve-openai` | Off by default. Set `INKLING_ENABLED=1` to enable it. The backend is `pin_only`. It cannot run with `coder-mac` at the same time. The runbook is in [The inkling-mac slot](#the-inkling-mac-slot). |

Live state, with dates:

- Since 2026-10-14, `coder-mac` is disabled by its `.off` file. The maintainer
  made this decision.
- Since 2026-11-30, `inkling-mac` serves the manifest entry
  `phlegethon@dd2ebf9c3525`. The live plist must name that entry in
  `INKLING_MANIFEST_ID`.

Check the LaunchAgent plist and the `.off` files for the current state.

Rules for the Mac slots:

- Stop a slot without changing the plist by creating its `.off` file, for
  example `touch ~/.qwen-coprocessor-stack/coder-mac.off`. The slot stops within
  one check cycle (about 20 seconds). Remove the file to start it again.
- Remove a slot for good by setting `CODER_MAC_ENABLED=0` in the plist.
- Never run `keepalive-mac.sh` by hand. At start, it stops existing MLX servers.
  This is how it enforces one server per slot.
- `coder-mac` must be served as `default_model`. `mlx_lm.server` loads whatever
  model a request names. The keepalive sets `HF_HUB_OFFLINE=1`, so a name that is
  not cached returns 404. It does not download anything. The server serves a
  pinned snapshot path, and it has no authentication.
- The Mac servers (`vision-mac`, `reason-mac`, `coder-mac`, `embed-local`,
  `rerank-local`) listen on `127.0.0.1`. Set `MAC_BIND_HOST=0.0.0.0` in the
  plist to reach them from another machine. Only `127.0.0.1`, `localhost` and
  `0.0.0.0` are accepted: the keepalive probes `localhost`, so a server bound to
  another address would read as dead and be restarted in a loop. `localhost`
  binds the IPv6 loopback (`::1`) only on this Mac (`llama-server` b12649), so
  clients that use `127.0.0.1` are refused: use `127.0.0.1`. Any other value
  logs one `WARN MAC_BIND_HOST=...` line at start and uses `127.0.0.1`. Every
  Mac backend in `config.json` uses `localhost`, so the default needs no config
  change.
  - `vision-mac`, `reason-mac` and `coder-mac`: a server that is already
    running keeps its old bind until the keepalive next starts it (a reload of
    the LaunchAgent adopts it as it is).
  - `embed-local` and `rerank-local`: a normal keepalive reload (SIGTERM) runs
    its trap, which stops both servers, and the keepalive starts them again
    with the new bind. A keepalive that dies without the trap (SIGKILL) leaves
    them running, and they are adopted with the bind they have.
  - The keepalive passes its checked value to `start-embed-server.sh` and
    `start-rerank-server.sh`. Run by hand, each defaults to `127.0.0.1`, and a
    value other than the three above makes it print a message and exit with
    status 1. A `MAC_BIND_HOST` in the repo's `.env` is ignored under the
    keepalive, which always passes a non-empty value; in a manual run the
    environment wins over `.env`, and an empty value counts as unset.
- Once `coder-mac` is ready, the keepalive sends it a one-token completion
  every 300 seconds (`CODER_LIVE_EVERY`, 0 turns it off), with a 120 second
  bound (`CODER_LIVE_TIMEOUT`). Three failures in a row (`CODER_LIVE_FAILS_MAX`,
  at least 3) mean the generation thread is dead although `/v1/models` still
  answers. By default that logs one `ALERT coder-mac: the generation thread
  looks dead ... not restarted` line and sends a notification; the server is
  left running. With `CODER_LIVE_RESTART=1` the slot also goes back to the
  readiness check and is restarted if it stays silent (the readiness probes
  then count toward the usual three failed probes before the reap, and once
  the slot has declared the server dead the memory floor does not count that
  server against its replacement; a server that merely misses probes is still
  held to the floor). A
  restart rereads 42 GB and ends every session, and the busy test below has
  not been measured on a live generating server, so the restart is opt-in. A
  timeout while the server used at least 5 seconds of CPU during the probe
  (`CODER_LIVE_BUSY_CPU_S`) is read as a busy server: it is not counted and it
  ends the streak, in both stages. The failure line is
  `coder-mac liveness probe failed (n/3)`.
- The older rule to serve with `-w1` for agentic runs is retired for `coder-mac`.
  It did not reproduce with `mlx_lm.server` 0.31.3 at two concurrent 121K
  qwen sessions. More than two long qwen sessions are unmeasured.
- Measured 2026-10-11 on the M4 Max: `coder-mac` prefill 1232 tokens per second
  and decode 58 tokens per second at 8K. At 60K, prefill was 580 and decode 42.
  The battery median was 31.6 s, against 43.2 s on the box.
- Inkling checks before each start: the binary is hashed against the manifest,
  and the GGUF size is checked. Only one phlegethon engine runs at a time. A
  refusal is logged as `REFUSING`. The slot needs about 27 GB free
  (`INKLING_MIN_FREE_GB`). The keepalive refuses to run `coder-mac` and
  `inkling-mac` together, because free memory does not show the swap pressure
  that mapped weights cause.

#### The inkling-mac slot

The inkling-mac slot is an optional model server on the Mac. It serves Inkling 2 Mini on port 8086. The model file is in Q4_K_M format, a compressed format for model weights. The engine is the phlegethon program, built from the `Hellblazer/phlegethon` fork. The engine runs as `phlegethon serve-openai`. The keepalive script, `scripts/ops/keepalive-mac.sh`, starts it, watches it, and restarts it.

The slot is off by default. It is `pin_only`, so no automatic choice reaches it. Only a call that names it (`opts.backend: "inkling-mac"`) or a dispatch provider that pins it reaches it. The slot runs on the laptop only, not on hellmini. It runs one engine at a time.

Terms used in this section:

- **Keepalive**: the script that starts, watches, and restarts the Mac model servers.
- **Slot**: one model server that the keepalive manages.
- **Manifest entry**: a verified record in `models/MANIFEST.json`.
- **Off-file**: a file in `~/.qwen-coprocessor-stack/`. When it exists, the keepalive keeps the slot down.
- **GGUF**: the model file format that the engine loads.
- **Full Disk Access (FDA)**: a macOS privacy grant that lets a program read protected folders such as `/Volumes/SanHell`.
- **TCC**: the macOS privacy database. It stores the FDA grants.
- **launchd**: the macOS job runner. The keepalive runs as a launch agent.

##### Enable the slot

The slot stays off until all three of these are true:

1. `models/MANIFEST.json` has a verified `phlegethon@<commit12>` entry. It comes from `provenance.py add-source-build`. The binary sits at its install path, `~/.qwen-coprocessor-stack/runtimes/phlegethon-<binsha12>/phlegethon`. The 12 hex digits are the first 12 digits of the binary's own sha256 hash. They are not the first 12 digits of the commit.
2. `INKLING_MANIFEST_ID` in the launch agent's `EnvironmentVariables` names that entry. The default, `phlegethon@unset`, matches nothing. A slot that is enabled with no matching entry logs `REFUSING to launch inkling-mac` once, and starts nothing.
3. `INKLING_ENABLED=1` is set in the same dictionary. Reload the keepalive with `launchctl`. Do not run the script by hand. A run by hand stops the MLX servers when it starts.

##### Grant Full Disk Access before the first start

Each new `runtimes/phlegethon-<binsha12>/phlegethon` is a new, unsigned binary to macOS. launchd cannot start it against `/Volumes/SanHell` until it has Full Disk Access. Grant the access before the reload that points `INKLING_MANIFEST_ID` at the new path.

The TCC database records the grant against the binary's path. The client column holds the install-copy path. This was checked on 2026-11-30 in `/Library/Application Support/com.apple.TCC/TCC.db`, service `kTCCServiceSystemPolicyAllFiles`. So each new install copy needs its own grant before its first launchd start.

Without the grant, the engine hangs before it opens the GGUF. On 2026-11-29 the first reload hung for 47 minutes. A second new binary that day took about 20 minutes. The vision slot reads the same volume, so it stalls too. While the engine is blocked, vision-mac sat at 0% CPU and was restarted every 900 seconds. The same thing happened with the P3 binary, a build from before the rename. The first spawn stalled for about 20 minutes, and vision-mac stalled with it.

A grant that is missing shows no error. The gate's interpreter lookup can also time out until the grant is made.

##### Detect a missing grant

If the engine has not opened the GGUF, and is not listening, `INKLING_FIRST_OPEN_S` seconds after a spawn (default 90; 0 disables the check), the keepalive does the following:

1. Kills that one process.
2. Logs `ALERT inkling-mac: pid N (<binary>) has not opened <GGUF> ... a macOS TCC block`, which names the binary.
3. Posts a macOS notification. `QWEN_KEEPALIVE_NOTIFY=0` disables the notification.
4. Refuses that path with `REFUSING to launch inkling-mac` for one hour.

A different path starts at once. The same path is tried again after the hour.

To retry sooner, grant Full Disk Access first. Then run `touch` and `rm` on `~/.qwen-coprocessor-stack/inkling-mac.off`, with about 20 seconds between them. You can also wait the hour. Removing the off-file lifts the block. The log records `the TCC block on <binary> is lifted`. The next tick starts that path. An engine that is loading the model is never stopped. The 900-second load budget still applies to it.

##### What the slot checks

- **Gate before each spawn.** The binary is hashed against the manifest with `check-path --verify-sha256`. A changed byte is refused, even when the size is the same. The GGUF is checked by its manifested size only. It is not hashed at spawn. Both checks must pass. A missing file, a wrong size, a changed byte, or an unknown id logs `REFUSING`, and the slot stays down. `QWEN_PROVENANCE_ENFORCE=0` logs `PROVENANCE BYPASS` and starts anyway. The slot does not start when there is no binary or no GGUF to run. It also does not start when the binary is outside a `phlegethon-<hex>/` directory under `~/.qwen-coprocessor-stack/runtimes`. If the manifest cannot be read, the install path cannot be found. The bypass then starts nothing, unless `INKLING_BIN` is also set.
- **One engine at a time.** While another `phlegethon` engine runs (a CLI run, or a benchmark from a build directory), the slot refuses with `REFUSING ... another phlegethon engine is running (pid N)`.
- **Find and adopt the server by one pattern.** The slot finds its processes with `.*/phlegethon-[0-9a-f]+/phlegethon serve-openai .*--port 8086( |$)`. That matches any install directory, but only port 8086. A server that outlived the previous keepalive is adopted if the pattern matches it and the adopt gate passes. The server may be serving or still loading. `/health` returns 200 or 503 in those cases.

  The adopt gate reads the command line the way the engine does. `-m` and `--model` are aliases, and the last one wins. The gate counts them together. The command line must have these parts:

  - the manifested binary as `argv0`, by real path;
  - the `serve-openai` subcommand;
  - exactly one model flag, whose value is the manifested GGUF path;
  - exactly one `--port 8086`;
  - `--host` absent, or exactly `--host 127.0.0.1`;
  - `-c` or `--ctx`, and `--effort`, each with a value.

  Nothing else is allowed. `-m=PATH`, a positional argument, another flag, and a path with a space are all refused. The gate also hashes the binary on disk and checks the GGUF size, as at spawn. The binary must not have changed since the process started. The check compares the change time (`stat -f %c`) with the start time (`ps -o lstart=`). It uses the change time, not the modification time, because `cp -p` and `rsync -t` restore the modification time. A start time or change time that cannot be read is a refusal.

  A server that fails the gate is not adopted. The gate and the normal path never stop it. The off-file is the one exception. The keepalive logs `ALERT inkling-mac adopt gate: <reason>`. It retries after 60 seconds, then every 300 seconds. It repeats the alert for the same cause once an hour. It does nothing else with that server. It does not prune duplicates, reap after a probe failure, or start a second engine. A passing process ID is checked again each hour, and at once when the ID changes. Fix the cause, or stop the server yourself. The next retry logs `adopt gate now passes`.

  The off-file is the exception to "never stopped". When `~/.qwen-coprocessor-stack/inkling-mac.off` exists, each tick stops any server that `INKLING_PAT` matches. A refused server is stopped too, because the off-file is an operator stop. The hash is taken from the file at the install path. The change-time check catches a server started from a binary that was replaced later. With `QWEN_PROVENANCE_ENFORCE=0`, a failed gate logs `PROVENANCE BYPASS`, and the server is managed anyway. A shutdown stops the slot's server, but not one that the gate refused.

  After `INKLING_MANIFEST_ID` changes, the running server's `argv0` no longer matches the manifested binary. The gate refuses it, and it is not replaced. To swap in the new binary, run `touch ~/.qwen-coprocessor-stack/inkling-mac.off`. Wait one tick, so that the old server stops. Then run `rm` on the file. The slot starts again from the new entry.
- **A foreign listener.** A process on `:8086` that `INKLING_PAT` does not match (a hand-run engine from a build directory, or another server) is outside the keepalive. It is not gated, not reported, and not signalled. No engine starts beside it. The keepalive logs `ALERT inkling-mac: foreign listener on :8086 (pid N, <argv0>) is not gated` at start, again for each new process ID, and then hourly while it stays.
- **Memory floor.** A restart is deferred, with a log line, while reclaimable RAM is below `INKLING_MIN_FREE_GB` (default 27). The default is made of 16.3 GB of weights, a 4 GB cap on parked context, 1.6 GB of prefill scratch (temporary memory for reading the prompt), 4 GB of KV cache at 128K, and 0.5 GB of checkpoints. The KV cache is the memory that holds attention state for the context. The deferral is logged once per run of deferrals.
- **Not at the same time as coder-mac.** The two slots cannot run together. With coder-mac loaded next to inkling, the Mac had 49 GB reclaimable but only 24.3 of 25.6 GB of swap free (RDR-017 G2f). So the memory floor cannot keep them apart. The keepalive applies these rules instead. Each rule logs one `REFUSING` line per change of state. Neither server is ever stopped by the other's rule.
  1. If the coder-mac server is running, loading, or something listens on `:8085`, inkling-mac is never started or adopted. A tick that finds both servers up leaves both alone (`REFUSING to run inkling-mac`). Stop one with its off-file.
  2. If an inkling-mac server is running, coder-mac is never started (`REFUSING to launch coder-mac, inkling-mac is serving`).
  3. If neither is running, a new inkling-mac is refused while the coder-mac slot is enabled and `~/.qwen-coprocessor-stack/coder-mac.off` is absent. The reason: coder-mac starts on its own tick and takes the memory. inkling-mac may start when the coder-mac slot is disabled, or when `coder-mac.off` exists.
  4. An inkling-mac server that is already running stays managed when the coder-mac slot is enabled but its server is down. For example, the off-file was removed while inkling served. A stalled server is restarted in place. If it crashes instead, rule 3 refuses a new one, and coder-mac starts on the next tick. It takes the memory.

  To run inkling-mac, run `touch coder-mac.off`, wait one tick for coder-mac to stop, then remove `inkling-mac.off`. To go back, run `touch inkling-mac.off`, wait one tick, then remove `coder-mac.off`. Adopting a running inkling-mac server at keepalive start is refused only under rule 1. `QWEN_PROVENANCE_ENFORCE=0` does not lift any of these rules. When the inkling slot is disabled, none of this runs, and coder-mac is not affected.
- **Ready.** The slot is ready when `/health` answers. Until the first success after a start, it also needs a one-token completion to succeed.
- **Off switch.** `touch ~/.qwen-coprocessor-stack/inkling-mac.off` stops the slot within one tick and keeps it down. `rm` starts it again.

##### Settings

| Setting | Default | Meaning |
|---|---|---|
| `INKLING_ENABLED` | `0` | Enables the slot when set to `1`. |
| `INKLING_MANIFEST_ID` | `phlegethon@unset` | The manifest entry to serve. |
| `INKLING_EFFORT` | `0.9` | The engine's `--effort` at spawn. |
| `INKLING_MIN_FREE_GB` | `27` | The memory floor. |
| `INKLING_BIN` | the install path of the entry | An override. It must still be in a `phlegethon-<hex>/` directory under `~/.qwen-coprocessor-stack/runtimes`. `provenance.py install-path` prints the default. |
| `PROV_MANIFEST` | `models/MANIFEST.json` | The manifest the gate reads. |
| `QWEN_PROV_PY_TIMEOUT` | `20` | Seconds per gate call. 0 or a non-number means 20. |

When `PROV_MANIFEST`, `INKLING_MANIFEST_ID`, or `INKLING_BIN` is set, the keepalive logs one `override:` line for each at start. Each one replaces an input of the gate. The server log is `~/.qwen-coprocessor-stack/logs/inkling-mac.log`. The backend entry for `config.json` is `config/coprocessor-pool-inkling-mac.example.json`.

The example entry has `id: inkling-mac`, `url: http://localhost:8086/v1`, `tier: remote`, `capacity: heavy`, `ctx_size: 131072`, `modality: text`, `no_schema`, `no_tokenize`, and `pin_only: true`. The `pin_only` flag keeps the backend out of every automatic choice. The entry has no `roles`, so a role does not choose it either. Only `opts.backend: "inkling-mac"`, or a dispatch provider that pins it, reaches it.

`expected_build` must contain the commit12 of the manifested build. For the current entry, that is `phlegethon-dd2ebf9c3525`. The example holds a placeholder. When `INKLING_MANIFEST_ID` changes, change `expected_build` in the live `~/.qwen-coprocessor-stack/config.json` as well. Otherwise the health check reports the backend unhealthy.

The slot serves Inkling 2 Mini from the `Hellblazer/phlegethon` fork. The current build is the manifest entry `phlegethon@dd2ebf9c3525`. The launch agent's `INKLING_MANIFEST_ID` names that entry. The keepalive serves only the `phlegethon-<binsha12>/phlegethon` install form.

##### Enable, disable, and reload

- The off-file, `touch ~/.qwen-coprocessor-stack/inkling-mac.off`, is the normal switch. It stops the slot within one tick. `rm` serves it again. Keep `coder-mac.off` in place while you measure, because the two slots share memory and bandwidth (546 GB/s).
- The launch agent's `INKLING_ENABLED`, `INKLING_MANIFEST_ID`, and `INKLING_EFFORT` are in its `EnvironmentVariables`. `INKLING_EFFORT` becomes the engine's `--effort` at spawn. `0.9` is the script default. `0.1` was the P3 arm B. A change to any of the three needs a reload, and a reload restarts every keepalive child.
- A reload (`launchctl bootout`, then `bootstrap`) restarts vision-mac, embed, and rerank as well as inkling-mac. Embed and rerank were back within 15 seconds. A `bootstrap` right after `bootout` can fail with rc 5. Retry after a few seconds.

##### Measurements and the pooling decision (RDR-017)

The P3 battery is `extensions/qwen-toolkit/battery/run_battery.py`. It ran 3 tasks with 3 repeats, in series, with coder-mac off and `max_output_tokens` 16,384. The runner pinned `inkling-mac`. The build was 9792189fa312, from before the rename. It used the Q4_K_M GGUF and the M4 fallback prefill path, with the pinned shared head.

| Arm | `--effort` | Pass | Median wall |
|-----|-----------|------|-------------|
| A | 0.9 | 9/9 | 53.1 s |
| B | 0.1 | 9/9 | 31.57 s |

Arm B is the counting arm. It is the faster arm that passed. Goals G3a and G3b are met (31.57 s against 134 s). G3c is triggered (at or under 67 s). The median is a statistic for cheap tasks. The three `001-interval-debug` dispatches are the slowest in both arms, and they do not affect it. The pinned head saves about 10 seconds per dispatch. Results are in `extensions/qwen-toolkit/battery/results/run-inkling-mac-arm-{A,B}-2026-11-29*.json`, with `.metrics.json` files. A critique of the run found that the gate call stands.

SWE-bench Verified gold-clean 25 (mini-swe-agent, network off). The served config was Q4_K_M at effort 0.1, on the fallback prefill path. Result: 15 of 25 resolved. That is the same count as the earlier run (15/25). It took 3.36 hours, against 16.2 hours for that earlier run. One context overflow happened (sphinx-9229). Each arm ran once. The runtime, quantization, effort, and prefix cache all differ from the earlier run, so the difference cannot be attributed to one of them.

Pooling: not pooled. The maintainer decided on 2026-11-29 to keep the slot off. The reason, recorded on 2026-11-30, is coexistence with coder-mac. inkling-mac stays `pin_only`. It was disabled after P3 with `inkling-mac.off`. `INKLING_EFFORT` is reset to 0.9 in the plist. To use the slot, remove the off-file and pin `opts.backend`. To measure at effort 0.1 again, set `INKLING_EFFORT=0.1` and reload.

Tests (offline, no server started): `bash scripts/ops/tests/test-keepalive-mac-inkling.sh`.

### Mac: storage

- Models and the repository live on `/Volumes/SanHell`, an NVMe drive. The
  Hugging Face cache is `HF_HOME=/Volumes/SanHell/hf-cache`.
- Do not use `/Volumes/Transcend Hell`, the SD card. It corrupted two 50 GB
  downloads without an I/O error. Its stored data checked clean, so the fault
  came from sustained writes.
- Keep the `mlx-venv` on internal storage. Time Machine excludes `SanHell`, the
  SD card, and `~/llm-staging`.

### Mac: macOS permissions (Full Disk Access)

These rules come from failures on the Mac. Each one stops a job without an
obvious error.

- launchd cannot read an external volume unless `/bin/bash` has Full Disk Access.
  Without it, the job fails with `Operation not permitted` and return code 126.
- Full Disk Access on bash is not enough for logs. launchd opens
  `StandardOutPath` and `StandardErrorPath` before it runs the job. Keep log
  paths on internal storage. An external log path makes the job fail with
  `EX_CONFIG` (78) and it never runs.
- Homebrew's Python re-executes into `Versions/3.14/Resources/Python.app`. macOS
  treats that bundle as a separate app. Grant Full Disk Access to `Python.app`
  too. Without it, the manifest read blocks with no error. On 2026-09-13 the
  box keepalive was down for 28 minutes for this reason. Each Python call in the
  box keepalive's provenance gate is limited to 20 s (`QWEN_PROV_PY_TIMEOUT`). A
  timeout refuses the launch and names the `Python.app` grant. The limit was
  tested against a sleeping interpreter, not against a real permission block.
- Each new unsigned binary needs its own Full Disk Access grant before its
  first launchd start. The TCC database, which is macOS's record of privacy
  grants, stores each grant against the binary's path. The client column holds
  the path of the install copy. The grant is recorded under the service
  `kTCCServiceSystemPolicyAllFiles` in
  `/Library/Application Support/com.apple.TCC/TCC.db`. This was verified on
  2026-11-30. Each new install copy of phlegethon therefore needs its own grant.
  Without the grant, the engine hangs with no message. On 2026-11-29 it hung for
  47 minutes, and it stalled the other children that read `/Volumes/SanHell`.
- A `launchctl` reload restarts every keepalive child.

### Keepalive runbook

Two LaunchAgents run keepalives on the Mac. `com.qwen.mac-keepalive` runs
`keepalive-mac.sh`, which holds the Mac slots. `com.qwen.coprocessor-keepalive`
runs `keepalive-coprocessor.sh`, which holds the box server. This section gives
the log files, the switch files, the reload steps, and the meaning of each
refusal and alert line. The box keepalive's launch steps are in
[The box: keepalive](#the-box-keepalive).

#### Log files

| What | Where |
|------|-------|
| `keepalive-mac.sh` lines (LaunchAgent `com.qwen.mac-keepalive`) | `~/.qwen-coprocessor-stack/logs/mac-keepalive.log`, for both stdout and stderr |
| Each Mac slot server | `vision-mac.log`, `reason-mac.log`, `embed-mac.log`, `rerank-mac.log`, `coder-mac.log`, and `inkling-mac.log`, in the same folder |
| Provenance tool errors | `slot-prov.err` (vision-mac, reason-mac, coder-mac, embed-local and rerank-local) and `inkling-mac-prov.err`, in the same folder |
| `keepalive-coprocessor.sh` lines (LaunchAgent `com.qwen.coprocessor-keepalive`) | `~/.qwen-coprocessor-stack/logs/keepalive.log` for stdout, and `keepalive.err` for stderr |
| The box server | `C:\logs\coder-box.log` on the box. llama-server writes it with `--log-file`. |

The keepalives print their lines to stdout, so their lines go to the log of
their LaunchAgent. Keep these paths on internal storage. launchd cannot start a
job whose log path is on an external volume (see
[macOS permissions](#mac-macos-permissions-full-disk-access)).

#### Switch files

- `~/.qwen-coprocessor-stack/coder-mac.off`: while this file exists, coder-mac
  is held down. Create it with `touch` to stop coder-mac within one check cycle
  (about 20 seconds). Remove it with `rm` to start coder-mac again. Creating it
  also frees coder-mac's memory, so inkling-mac can start.
- `~/.qwen-coprocessor-stack/inkling-mac.off`: the same switch for inkling-mac.
  Create the file, then remove it, to retry an inkling-mac start that a macOS
  privacy block stopped. Removing it lifts the recorded block, and the binary may
  start again.

#### Reload a keepalive

1. Unload the LaunchAgent:
   `launchctl bootout gui/$(id -u)/com.qwen.mac-keepalive`
2. Load it again from its plist:
   `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.qwen.mac-keepalive.plist`
3. If the load fails with return code 5, wait a few seconds and run step 2 again.

Before you reload, check the `vision-mac` backend in
`~/.qwen-coprocessor-stack/config.json`. Its `model` must be the pinned snapshot
path, for example
`/Volumes/SanHell/hf-cache/hub/models--mlx-community--Qwen2.5-VL-7B-Instruct-4bit/snapshots/fdcc572e8b05ba9daeaf71be8c9e4267c826ff9b`.
The Mac keepalive sets `HF_HOME` to `/Volumes/SanHell/hf-cache`. The server
loads whatever model a request names. If the name is the repo id, the server
loads the cache's `refs/main` instead of the checked snapshot. The keepalive
logs a `WARN` line when the server reports another model. It does not stop the
server. The example pool, `config/coprocessor-pool-coder-mac.example.json`, has
the correct value. When `reason-mac` is enabled, its backend's `default_model`
must be the pinned snapshot path too.

**Moving `embed-local` and `rerank-local` onto the manifested llama.cpp** (bead 7mks)
needs these steps in this order. The keepalive runs out of the repo checkout, so
the script it runs changes when you pull, and the new gate refuses to launch
until the runtime is installed.

1. Install the runtime first:
   `python3 scripts/ops/provenance/provenance.py install-runtime --id llama.cpp@b12649-macos-arm64`.
   It installs under `~/.qwen-coprocessor-stack/runtimes/llama.cpp-b12649-macos-arm64/`
   and does nothing when that folder already holds the same tree.
2. Pull the merged change into the live checkout.
3. Reload promptly (the steps above). A running bash reads its script by byte
   offset, so a keepalive left running across the pull can misread it.

Check that neither `.env` nor the plist sets `LLAMA_DIR` or `LLAMA_BIN`: either one
points the servers at a binary the manifest does not list, and the gate refuses it.
The reload stops the two old servers (their pidfiles) and the new keepalive starts
them on the new binary. If an old server survives, the keepalive logs
`ALERT ... adopt gate: pid N runs ...` and leaves it running. Stop it by pid and the
next tick starts the new one.

For the box keepalive, use the label `com.qwen.coprocessor-keepalive`. launchd
reads the plist environment when the job loads. Change a variable in the plist,
then reload. A reload restarts every child of the Mac keepalive. A reload of the
box keepalive does not restart the box server, because the keepalive adopts the
running server.

#### Log lines: cause and fix

Each row gives one line prefix that a keepalive prints. Text in angle brackets
varies. The variable parts are described below the table, with their sources.
The `—` in these lines is part of the printed text.

| Line | Cause | Fix |
|------|-------|-----|
| `REFUSING to launch coder-mac — inkling-mac is serving (a server on :8086)` | A server answers on port 8086, so coder-mac does not start. The two models do not fit in memory together. | Touch `inkling-mac.off`. This stops inkling-mac and frees its memory. coder-mac starts on a later tick. |
| `REFUSING to launch coder-mac — <reason> (fix the manifest: ...)` | The coder-mac provenance gate refused the launch. The reason is one of the coder-mac reasons below. | Fix the named file or the manifest. Run `provenance.py check-path` on that file. See [Model and runtime provenance](MODEL_PROVENANCE.md). |
| `PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): <reason> — launching coder-mac anyway` | The bypass is set, so the failed gate did not stop the launch. | Fix the reason. Then remove the bypass with `launchctl unsetenv QWEN_PROVENANCE_ENFORCE` and reload. |
| `REFUSING to launch <label> — <reason> (fix the manifest: ...)`, where `<label>` is `vision-mac`, `reason-mac`, `embed-local` or `rerank-local` | The gate for that slot refused the launch. The slot does not start. The line is logged once for each run of the same refusal. A refusal is remembered for 60 s (`QWEN_GATE_REFUSAL_CACHE_S`), then the gate runs again. | Fix the named file or the manifest. The reasons are listed below. |
| `PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): <reason> — launching <label> anyway`, where `<label>` is one of the four slots above | The bypass is set, so the failed gate did not stop the launch. | As in the coder-mac bypass row. |
| `ALERT <label> adopt gate: <reason> — server pid <n> left running, not stopped; retry in <n>s`, where `<label>` is `vision-mac`, `reason-mac`, `coder-mac`, `embed-local` or `rerank-local` | A server that was already running on its port failed its gate. The keepalive does not stop the server. The gate runs again after 60 s, then every 300 s. The same alert repeats for the same cause after an hour. | Fix the reason. The line stops when the gate passes. |
| `<label> adopt gate now passes (pid <n>)`, for the same five labels | The adopt gate passed after a failure. | None. |
| `PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): adopted <label> not verified — <reason>`, for the same five labels | The bypass let an adopted server run without passing its gate. | As in the coder-mac bypass row. |
| `WARN vision-mac is serving <model>, not the pinned snapshot <path>: a request named another model ...` | A request named a model other than the snapshot. The server loaded that model, and the keepalive does not stop it. The `WARN` line appears once for each model. | Set the `vision-mac` backend's `model` to the snapshot path, as in [Reload a keepalive](#reload-a-keepalive). The line clears after the snapshot is loaded again. |
| `REFUSING to launch inkling-mac — <reason> (fix the manifest: ...)` | The inkling-mac provenance gate refused the launch. The reason is one of the inkling-mac reasons below. | Fix the named item. For a timeout, see the next row. |
| `REFUSING to launch inkling-mac — <reason> (QWEN_PROVENANCE_ENFORCE=0 cannot launch what is not there, ...)` | The bypass is set, but the binary or model file is missing, or the keepalive cannot see or stop the server. | Put the file at the expected path, or set `INKLING_BIN` to the install path. |
| `<step> timed out after 20s — ... Python.app ...` | A Python call in a Mac gate did not finish in time. The gate can be any slot's gate, including the inkling gate. The time bound is `QWEN_PROV_PY_TIMEOUT`, 20 s by default. macOS privacy (TCC) is the usual cause. | Grant Full Disk Access to Homebrew's Python.app, as in [macOS permissions](#mac-macos-permissions-full-disk-access). The next tick runs the gate again. |
| `REFUSING to launch inkling-mac — another phlegethon engine is running (pid <n>)` | Only one phlegethon engine runs at a time, and another one is running. | Find the process with `ps -o command= -p <n>`. Stop it if it is not needed. |
| `REFUSING to launch inkling-mac — <exe> was killed for not opening the GGUF within <n>s (a macOS TCC block): grant Full Disk Access to that binary ...` | macOS blocked the binary from reading its model file. The keepalive killed the process and waits before it tries again. | Grant Full Disk Access to that binary in System Settings. Then touch and remove `inkling-mac.off` to retry at once. The keepalive also retries after the backoff, or at once under a new install path. |
| `REFUSING to launch\|adopt\|run inkling-mac — coder-mac is up (<why>); the two do not fit in memory together (RDR-017 G2f). Neither server is stopped` | coder-mac is up, or its slot is enabled and `coder-mac.off` is absent. `<why>` is `its server is running on :8085`, or `its slot is enabled and <path> is absent`. | Touch `coder-mac.off`. Or set `CODER_MAC_ENABLED=0` in the plist and reload. |
| `PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): <reason> — launching inkling-mac anyway` | The bypass is set, so the failed inkling gate did not stop the launch. | As in the coder-mac bypass row. |
| `ALERT inkling-mac: pid <n> (<exe>) has not opened <GGUF> <n>s after the spawn and is not listening — a macOS TCC block. Killed that pid.` | macOS blocked the new process. The keepalive killed only that process and sends a notification. vision-mac reads the same volume, so it stalls while the block lasts. | Grant Full Disk Access to the binary that the line names. Then use the TCC row above. |
| `ALERT inkling-mac: foreign listener on :8086 (pid <n>, <name>) is not gated — not adopted, not signalled, and no engine is started beside it` | A process that the keepalive does not recognize listens on port 8086. | Find it with `ps`. Stop it yourself if it is not wanted. The keepalive does not signal it. |
| `inkling-mac adopt gate now passes (pid <n>)` | An adopted inkling-mac server passed the gate after a failure. | None. |
| `PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): adopted server not verified — <reason>` | The bypass let an adopted inkling-mac server run without passing the gate. | As in the coder-mac bypass row. |
| `ALERT inkling-mac adopt gate: <reason> — server pid <n> left running, not adopted; retry in <n>s` | The gate refused a server that is already running on port 8086. The keepalive does not stop that server. | Fix the reason. The gate runs again after 60 s, then every 300 s. |
| `inkling-mac: <path> removed — the TCC block on <exe> is lifted, it may be spawned again` | `inkling-mac.off` was removed after a TCC block. | None. The binary may start again. |
| `override: PROV_MANIFEST=<path> (...)` | The environment sets `PROV_MANIFEST`. Every slot's gate reads that manifest, not the repository's. | Unset it unless it is intended. |
| `override: INKLING_MANIFEST_ID=<id>` | The environment sets the inkling manifest id. The current entry is `phlegethon@dd2ebf9c3525`. | Check that the id is the entry you expect. |
| `override: INKLING_BIN=<path> (not derived from the manifest)` | The environment sets the binary path, so the manifest does not choose it. | Unset it unless it is intended. |
| `ALERT STANDS: <text>` (two forms: `coder-box inference-dead ... probing OFF` and `inference probe still failing after <n> relaunches`) | Probing is off. The keepalive stopped relaunching a server that answers `/health` but cannot generate. The server stays up. A notification is sent. | Read the box log, `C:\logs\coder-box.log`. Fix the cause, then restart the keepalive. A passing passive probe enables probing again. |
| `ALERT: coder-box INFERENCE-DEAD (...) but the reclaim is HELD: the adopt-time provenance gate failed definitively (<reason>). Server left running` | The provenance gate failed for the running server, so the keepalive does not relaunch it. | Fix the provenance reason. The gate runs again every hour and when the server's pid changes. |
| `ALERT: coder-box INFERENCE-DEAD: <n>/<N> consecutive probes stalled (<probe reason>); ... reclaiming (<k>/<N>; start_coder gates before it kills)` | The server answered liveness but made no progress. The keepalive relaunches it, within the budget of 2 relaunches. | No action if the server recovers. If the line repeats, read the box log. |
| `ALERT STANDS: coder-box inference probing is still OFF after <n> relaunches (last: <probe reason>) ...` | Probing is still off. This line repeats every hour. | As in the first `ALERT STANDS` row. |
| `ALERT: provenance gate FAILED on the adopted server (pid <n>, <class>) -- <reason>. Server left running` | The gate refused the running box server. `<class>` is `transient` (a box read error or a timeout) or `definitive`. | A transient failure is retried. For a definitive failure, fix the named item. |
| `PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): adopted server not verified -- <reason>` | The bypass let the adopted box server run without passing the gate. | As in the Mac bypass rows. |
| `provenance gate now passes on the adopted server (model <id>, runtime <id>)` | The gate passed on the adopted server. | None. |
| `ALERT: GPU residency assertion FAILED on the adopted server -- <GPU reason> (measured: <GPU>)` | The running server's dedicated GPU memory is outside the expected range. | Read the GPU numbers on the box: dedicated memory and Available MBytes. Then decide whether to restart the server through the keepalive. |
| `provenance gate UNARMED — models/MANIFEST.json has no artifacts yet (bootstrap); launching unverified` | The manifest has no entries, so the gate has nothing to check. | Add entries with `provenance.py`. See [Model and runtime provenance](MODEL_PROVENANCE.md). |
| `PREFLIGHT BYPASS (QWEN_PREFLIGHT_ENFORCE=0): <reason> -- launching anyway` | The bypass is set, so the failed preflight did not stop the launch. | Fix the reason. Then remove the bypass and reload. |
| `ALERT: coder-box launch refused by PREFLIGHT: <reason> (QWEN_PREFLIGHT_ENFORCE=0 bypasses, logged)` | A box check failed before the launch. The keepalive waits 280 s, then checks again. The reasons are listed below the table. | Fix the named item on the box. |
| `preflight assertions now pass` | The preflight passed after a refusal. | None. |
| `PROVENANCE BYPASS (QWEN_PROVENANCE_ENFORCE=0): <reason> — launching anyway` | The bypass is set, so the failed box gate did not stop the launch. | Fix the reason. Then remove the bypass and reload. |
| `REFUSING to launch coder-box — <reason> (fix the manifest: ...)` | The box provenance gate refused the launch. The reason is one of the box provenance reasons below. The keepalive waits 280 s, then checks again. | Fix the named item in the manifest or on the box. For a timeout, grant Full Disk Access to Homebrew's Python.app. |
| `provenance gate now passes (model <id>, runtime <id>)` | The gate passed after a refusal. | None. |
| `ALERT: GPU RESIDENCY ASSERTION FAILED -- <GPU reason> (measured: <GPU>). Relaunching, attempt <k>/<N>` | After a launch, the GPU memory check failed. The keepalive relaunches the server, up to `<N>` times. | If the line does not stop, read the GPU numbers on the box. |
| `ALERT STANDS: GPU residency assertion failed <N> times -- <GPU reason> ... THE MODEL IS PROBABLY SERVING FROM PAGEFILE/SHARED MEMORY` | The keepalive stopped relaunching after the last failed check. The server stays up. | Read the GPU numbers on the box. Fix the cause, then restart the keepalive. A live `/health` does not show that the model is in dedicated memory. |
| `ALERT: GPU residency assertion failed on the SERVING model -- <GPU reason> (measured: <GPU>). NOT restarting from the periodic check` | The periodic GPU check failed on the running model. The keepalive does not restart from this check. | Read the GPU numbers on the box, then decide on a restart. |

The variable parts, with their sources:

- **Mac slot reasons** (`prov_check_file`, `snapshot_prov_ok`, `snapshot_refs_ok`, `gguf_prov_ok`, for `vision-mac`, `reason-mac`, `coder-mac`, `embed-local` and `rerank-local`; `coder-mac` has no refs/main check): `missing <path>`; `<n> of <N> manifested files present in <dir>`; `<file>: <last line of slot-prov.err>`, which is a provenance tool error; `refs/main of <repo> is <sha or empty>, not the pinned <sha>`, which means a request that names the repo id would load another revision; or `cannot resolve the path of <file>: <repo>/.env does not source cleanly`. Fix the named file, then run `provenance.py check-path` on it.
- **Mac coder-mac reasons** (`coder_prov_ok`, which is `snapshot_prov_ok` on the coder snapshot, so the reasons above apply): `missing <path>`, `<n> of <N> manifested files present in <snapshot>`, `<file>: <last line of slot-prov.err>`, which is a provenance tool error, or `check of <file> timed out after <n>s — <python> is probably blocked by macOS TCC`, which means the interpreter hung (grant Full Disk Access to Homebrew's `Python.app`). A refusal is remembered for 60 seconds. Fix the named file. Then run the check again.
- **Mac inkling-mac reasons** (`inkling_prov_ok`, `inkling_resolve_bin`, and the process checks): `no install path for <id>: <last line of inkling-mac-prov.err>`; `<exe> is not under a phlegethon-<hex>/ install directory`; `missing <path>`; `<file>: <last line of inkling-mac-prov.err>`; `<n> of 2 inkling-mac files checked`; or a process or argument check, such as `serves <model>, not <path>`, `--port must be given once as 8086`, `pid <n> runs <name>, not <path>`, or `<exe> is newer than pid <n>`. For a binary problem, check the install path and reinstall the binary through `provenance.py`.
- **Box probe reasons** (`infer_probe`): `all slots busy`; `timed out after 60 s`, with `with an idle slot` added when a slot is idle; `curl rc <n> (transport)`; `HTTP 503`; `HTTP <code>`; or `200 without content`.
- **Box preflight reasons** (`preflight`). Each one has its fix:
  - `preflight probe returned nothing (ssh or powershell failure)`. Check ssh to the box, and check that PowerShell answers.
  - `BIOS GPU carve is '<value>', expected 68719476736 (64 GiB)`. The value is in bytes. Set the BIOS carve to 64 GB, then restart the keepalive.
  - `pagefile is '<value>', expected fixed 131072/131072 MB`. Set the pagefile to a fixed 128 GB.
  - `executable(s) in a Startup folder: <names>`. Remove the program from the Startup folder. Only the keepalive may start llama-server.
  - `enabled scheduled task(s) whose name contains qwen (not qwent-usage*) or llama: <names>`. Disable or remove the task.
  - `Windows service(s) whose name contains qwen (not qwent-usage*) or llama: <names>`. Stop and remove the service.
  - `inbound firewall Block rule(s) for <program>: <rules>`. Set those rules to Allow, or remove them.
- **Box provenance reasons** (`prov_gate`): `could not stat <path> on box`; `model not verified: <error>`; `mmproj not verified: <error>` (the mmproj is the image projector file that a vision model loads with its main file); `runtime not verified (llama.cpp@<build>): <error>`; `overlay lookup failed` or `overlay file not verified`; `provenance tool missing at <path>`; `manifest unreadable or <python> unavailable`; or a timeout. `<error>` is the last output of `provenance.py check-path`.
- **GPU reasons** (`gpu_check`): `GPU dedicated usage <n> GB is BELOW the <min> GB floor`. This means the model is in shared or pageable memory. `GPU dedicated usage <n> GB is ABOVE the <max> GB ceiling`. This means a second large model may be loaded.

The box keepalive also sends a macOS notification for the stand-down and
reclaim alerts. `QWEN_KEEPALIVE_NOTIFY=0` mutes it. The Mac keepalive sends
notifications for its TCC alerts in the same way.

### Scripts: what each file is for

[`scripts/`](../scripts/) holds the setup, launch, and keepalive scripts. The
table lists the ones that matter. Items marked legacy are kept for reference.
Do not use them for served models.

| Script | Purpose |
|---|---|
| `ops/keepalive-coprocessor.sh` | Box keepalive. Holds the box server over SSH (see [The box: keepalive](#the-box-keepalive)). |
| `ops/keepalive-mac.sh` | Mac keepalive. Holds the local slots (see [Mac: model slots](#mac-model-slots)). Do not run it by hand. |
| `ops/provenance/provenance.py` | Fetches, verifies and records models and runtimes. See [MODEL_PROVENANCE](MODEL_PROVENANCE.md). |
| `ops/patches/` | llama.cpp patch files for the box, including the UMA patch for b11541. |
| `ops/win/` | PowerShell helpers for the Windows side, including the provenance listing. |
| `start-embed-server.sh`, `start-rerank-server.sh` | Start the llama.cpp embed and rerank servers. Models default to `~/.qwen-coprocessor-stack/models`. The keepalive holds these servers. |
| `shakeout.py`, `shakeout-openrouter.py` | End-to-end endpoint checks. |
| `bump-version.sh` | Release version bump (see [Release process](#release-process)). |
| `dsh/` | Launcher for the dsh headless runs. Routing through dsh is suspended. |
| `phlegethon/` | Build-facts script for the phlegethon fork, and its test. |
| `bench/`, `coding-eval/` | Benchmark runner and the evaluation harness. |
| `setup-mac-host.sh` | Legacy. Builds llama.cpp for Metal and downloads a model with a raw Hugging Face download. That download is not allowed for served models (see [MODEL_PROVENANCE](MODEL_PROVENANCE.md)). |
| `start-stack.sh`, `stop-stack.sh` | Legacy. Start and stop a local Mac llama-server. |
| `setup-qwen-agent-server.sh` | Legacy. Builds the supervisor and prints a `claude mcp add` command. The plugin install replaces it. |
| `launch-llama-vulkan.cmd` | Legacy. A Windows launcher for the retired 35B model on `D:`. The box is launched by `keepalive-coprocessor.sh`. |
| `register-llama-task.ps1` | Legacy. Creates a boot task for the launcher. Do not run it. The keepalive preflight refuses to launch while such a task exists. |

---

## The SDK pin policy

`@qwen-code/sdk` is pinned to the exact version `0.1.7` in `package.json` and
`package-lock.json`. The four SDK pin tests in
`tests/integration/sdk-behavior.test.ts` check behaviour the supervisor relies
on. Run them before any version bump. The supervisor also keeps a `WRITE_TOOLS`
set in `src/permissions.ts` for this SDK version. If the SDK adds a tool that
can write, the permission gate must learn about it. Full detail is in the
[supervisor README](../mcp-bridges/qwen-agent-server/README.md#sdk-pin-policy).
