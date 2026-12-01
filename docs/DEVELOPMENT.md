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
- **Supervisor**: the MCP server process. Claude Code starts one for each session.
- **Session**: one stateful task run inside the supervisor.
- **Keepalive**: a script that a macOS LaunchAgent runs. It starts a model
  server, watches it, and restarts it when it fails.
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

## Integration tests

`npm run test:integration` runs the tests in `tests/integration/`. A test that
needs a model server on `localhost:8080` skips when that port does not answer.

The file `sdk-behavior.test.ts` holds four SDK pin tests. Pins 1 to 3 need the
backend. Pin 4 does not, so CI runs pin 4 on every pull request. See
[The SDK pin policy](#the-sdk-pin-policy).

## Evaluation harness (Python)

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

## Other test suites

| Suite | Command | Needs |
|---|---|---|
| Manifest schema | `python3 scripts/ops/provenance/provenance.py validate` | Python 3 |
| Provenance tool | `python3 -m unittest discover -s scripts/ops/provenance/tests -v` | Python 3, no network |
| Upstream drift | `python3 scripts/ops/provenance/provenance.py drift --all` | Network. Checks each manifest entry against its upstream. |
| Provenance hook guard | `bash plugins/qwen-stack/hooks/tests/test-provenance-guard.sh` | bash |
| Keepalive (macOS) | `/bin/bash scripts/ops/tests/test-keepalive-mac-inkling.sh`, and the other `test-keepalive-*.sh` scripts in that folder | macOS. `/bin/bash` is version 3.2. |
| Phlegethon build facts | `/bin/bash scripts/phlegethon/test-build-facts.sh` | macOS with the Xcode command line tools |

CI runs the Mac keepalive and build-facts tests twice: once with Python 3.12
and once with the system Python 3.9. The keepalive can fall back to the system
Python, so both versions are tested.

## End-to-end shakeout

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
  machine for one session. `dispatch*.ts` holds the executor contract. `types.ts`
  holds the wire types.
- **Eval harness** (`scripts/coding-eval/`): `run_arm.py` is the shared fairness
  core. `arm_a.py`, `arm_b.py` and `arm_c.py` are the three drivers.
  `orchestrate.py` runs all three.

---

## The RDR lifecycle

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

### Review discipline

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

```mermaid
flowchart LR
  FIX["docs/contracts/fixtures/agent-shapes.json<br/>(single golden fixture)"]
  TS["TS conformance suite<br/>contract-conformance.test.ts"]
  PY["Python conformance suite<br/>test_contract_conformance.py"]
  FIX --> TS
  FIX --> PY
```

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

## CI and release pipeline

The workflows run in these cases. No workflow runs when a change merges to
`main`, because each pull request is tested before it merges.

```mermaid
flowchart LR
  PR["Pull request to main"] --> CI["ci: build, typecheck, unit and integration tests"]
  PR -->|"keepalive or phlegethon paths change"| KT["keepalive-tests: macOS runner"]
  PR -->|"models/ or provenance tool changes"| PV["provenance: schema, tool tests, upstream drift"]
  MAN["Manual run"] --> LV["llama-vulkan-patched: builds a patched ggml-vulkan.dll"]
  TAG["Tag vX.Y.Z pushed by the releaser"] --> REL["release: parity check, build, tests, npm publish, GitHub Release"]
```

| Workflow | Runs when | What it does |
|---|---|---|
| `ci` | Pull request to `main`, or a manual run | Typechecks, builds, and runs the unit and integration tests for the supervisor. Pin 4 always runs. |
| `keepalive-tests` | Pull request to `main` that changes keepalive, phlegethon, provenance, manifest, or plist files, or a manual run | Runs the macOS tests for the keepalive and the phlegethon build facts. It runs on `lab-mac-s` on the hellmini pool. When the repo variable `QWEN_COPROCESSOR_STACK_CI_POOL` is `off`, a pull request skips the job, and a manual run uses hosted `macos-15`. A pull request from a fork also skips it. |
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
  subgraph BOX["Box qwentescence (Windows, 64 GB GPU carve)"]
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
- The BIOS reserves 64 GB of memory for the GPU (the "carve") and leaves
  63.6 GB to Windows. The pagefile is fixed at 128 GB. This was the best
  setting measured (set 2026-09-12). Do not raise the carve. The board allows
  96 GB, but a larger carve leaves less memory that the GPU can use (see
  [Box GPU memory](#box-gpu-memory)).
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
  Two large models crashed the box (beads 081 and akf).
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

### The box: llama-server

- The served model is Qwen3-Coder-Next UD-Q4_K_XL, a text-only model. It runs
  from `C:\models\qwen3-coder-next\` on the patched build
  `C:\llama-b11541-patched\`. The server listens on port 1235 and is the
  `coder-box` backend. Promoted 2026-09-13.
- Environment: `GGML_VK_DISABLE_HOST_VISIBLE_VIDMEM=1`.
- Flags: `--ctx-size 262144 --ubatch-size 1024 --batch-size 4096 --flash-attn 1 --jinja`.
- Do not pass `-lm mmap`. It places the model the same way but leaves Windows
  with 6.7 GB of memory instead of 53.9 GB.
- Do not pass `--kv-unified`. It caused a cancel-task stall in b9090. Do not
  use `--cache-reuse`. It caused an agentic stall (bead 081).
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
  router drops it (bead 55q).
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
   to 280 s. This replaces a single wait of up to 20 minutes (bead 07i).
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
- Recover in order. If the coder is down, stop everything, clear the GPU,
  restart the coder, then restart the rest.

#### Inference stall reclaim (bead i1y1, since 2026-11-28)

A server can answer `/health` and still never finish a request. On 2026-11-26
and 2026-11-27, one server hung for about 22 hours. The probe logged "timed out"
each time and took no action. The keepalive now handles this case.

- A hard failure relaunches the server at once. A hard failure is a 60 s probe
  timeout while a slot is idle, an HTTP status other than 200 or 503, or a 200
  response with no content.
- A stall counts toward `QWEN_PROBE_STALL_MAX`. The default is 5, the minimum is
  3, and 0 turns the feature off. At the default, the limit is about 30 minutes.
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

#### The state file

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
| `embed-local` | 8081 | bge-m3, llama.cpp (`start-embed-server.sh`) | No manifest entry yet (bead tz3z). |
| `rerank-local` | 8082 | bge-reranker-v2-m3, llama.cpp (`start-rerank-server.sh`) | No manifest entry yet (bead tz3z). |
| `vision-mac` | 8083 | Qwen2.5-VL-7B, MLX (`mlx_vlm`) | The only vision backend. |
| `reason-mac` | 8084 | Qwen3.6-35B-A3B, MLX (`mlx_lm`) | Off by default. |
| `coder-mac` | 8085 | Qwen3-Coder-Next 4-bit, MLX (`mlx_lm`), about 45 GB resident | Pooled with `coder-box`. |
| `inkling-mac` | 8086 | Inkling 2 Mini Q4_K_M, served by `phlegethon serve-openai` | Off by default (`INKLING_ENABLED=1` turns it on). The backend is `pin_only`. It cannot run with `coder-mac` at the same time. The runbook is in the [User Guide](USER_GUIDE.md). |

The slot states change. On 2026-11-30, `coder-mac` was off, and `inkling-mac`
served the manifest entry `phlegethon@dd2ebf9c3525`. Check the LaunchAgent plist
and the `.off` files for the current state.

Rules for the Mac slots:

- Stop a slot without changing the plist by creating its `.off` file, for
  example `touch ~/.qwen-coprocessor-stack/coder-mac.off`. The slot stops within
  one check cycle. Remove the file to start it again.
- Remove a slot for good by setting `CODER_MAC_ENABLED=0` in the plist.
- Never run `keepalive-mac.sh` by hand. At start, it stops existing MLX servers.
  This is how it enforces one server per slot.
- `coder-mac` must be served as `default_model`. `mlx_lm.server` loads whatever
  model a request names. The keepalive sets `HF_HUB_OFFLINE=1`, so a name that is
  not cached returns 404. It does not download anything. The server serves a
  pinned snapshot path, and it has no authentication.
- The older rule to serve with `-w1` for agentic runs is retired for `coder-mac`.
  It did not reproduce with `mlx_lm.server` 0.31.3 at two concurrent 121K
  sessions. More than two long sessions are unmeasured.
- Measured 2026-10-11 on the M4 Max: `coder-mac` prefill 1232 tokens per second
  and decode 58 tokens per second at 8K. At 60K, prefill was 580 and decode 42.
  The battery median was 31.6 s, against 43.2 s on the box.
- Inkling checks before each start: the binary is hashed against the manifest,
  and the GGUF size is checked. Only one phlegethon engine runs at a time. A
  refusal is logged as `REFUSING`. The slot needs about 27 GB free
  (`INKLING_MIN_FREE_GB`). The keepalive refuses to run `coder-mac` and
  `inkling-mac` together, because free memory does not show the swap pressure
  that mapped weights cause (bead mnz4).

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
  first launchd start. The grant is by binary path, so each new install copy of
  phlegethon needs one. Check `kTCCServiceSystemPolicyAllFiles` in
  `/Library/Application Support/com.apple.TCC/TCC.db` before you reload. Without
  the grant, the engine hangs with no message. On 2026-11-29 it hung for 47
  minutes, and it stalled the other children that read `/Volumes/SanHell`.
- A `launchctl` reload restarts every keepalive child.

### Scripts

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
| `dsh/` | Launcher for the dsh headless runs. Routing through dsh is suspended (bead 73bg). |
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
