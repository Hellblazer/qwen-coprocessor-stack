# Changelog

All notable changes to the qwen-coprocessor-stack are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

As of 0.11.1 the supervisor ships as a published npm package
(`qwen-agent-server`); the Claude Code plugin's `mcpServers` runs it via
`npx -y qwen-agent-server@<version>`, and the marketplace installs the
plugin from a `git-subdir` source pinned to the release tag (tracked
files only — no working-tree copy). The two artifacts of interest to
operators are the **published supervisor** (`npx qwen-agent-server`) and
the **Claude Code plugin** at `.claude-plugin/plugin.json`.

## [Unreleased]

## [0.15.0] - 2026-12-13

Adds OpenRouter provider routing per backend, on the direct-HTTP tools and, through a per-spawn qwen-code system
settings file, on the agentic path, where a backend's `headers` now arrive too. The same settings file stops a user or
project `.qwen/settings.json` from redirecting an agentic spawn. Also: a content check on every fetched model file,
loopback binds for the Mac servers, a gated llama.cpp runtime for embed and rerank, and a coder-mac liveness probe.

### Added

- A backend may carry `provider`, OpenRouter's provider routing object (`order`, `only`, `ignore`, `allow_fallbacks`,
  `quantizations`, ...). The supervisor sends it unchanged in the request body on `qwen_chat`, `qwen_oneshot_vision`,
  `qwen_embed`, `qwen_rerank` and `qwen_tokenize`, and, through the per-spawn settings file below, on the agentic path
  (`qwen_spawn`, `qwen_oneshot`, `qwen_dispatch`), where tool calls happen: across 48 models, a median 25x gap in invalid
  tool calls between a model's worst and best provider (blog.dottxt.ai). Example on `glm-openrouter` in
  `config/coprocessor-pool-openrouter.example.json`; recipe in `docs/USER_GUIDE.md`. (mxwm)
- Every agentic spawn writes a qwen-code system settings file (`QWEN_CODE_SYSTEM_SETTINGS_PATH`, a private `qwen-agentic-<pid>-*`
  temp directory, 0700/0600, removed when the session ends; a startup sweep removes directories of dead supervisors).
  It holds one `modelProviders.openai` entry for the backend, with its `provider` as `extra_body.provider` and its `headers`
  as `customHeaders`, so both now reach the agentic request; the API key is never written. A `$version: 3` admin system
  settings file is merged (its other entries stay) together with its `system-defaults.json`. The spawn fails closed
  instead of running without what the backend declares: it is refused, naming the backend, for a `$` in `provider`,
  `model` or `url` (qwen-code expands `$VAR` in settings strings), for an existing admin system settings file that is not
  `$version: 3` or does not parse, and on a write error. Headers are attribution: credential-like names (a match on
  `auth|key|token|secret|cookie|password|credential|session`) and values containing `$` are left out with a WARN.
  `HTTP-Referer` on a URL containing `openrouter.ai` does not arrive (qwen-code overwrites it; read from source, not run):
  `agentic_headers_not_forwarded` now fires only for that, and `agentic_provider_not_forwarded` is gone. INFO
  `agentic_provider_pin` at each spawn logs what the entry carries. At startup the supervisor runs
  `$QWEN_REAL_BIN --version` once and WARNs `agentic_cli_version_untested` outside qwen-code 0.15.2 and 0.15.6, the versions
  tested; it never blocks a spawn. Integration test: `tests/integration/agentic-provider.test.ts` (bundled 0.15.2 and
  Homebrew 0.15.6). (yrv7)
- coder-mac liveness probe: once ready, a one-token completion every 300 s (`CODER_LIVE_EVERY`). Three failures in a row log
  an `ALERT coder-mac: the generation thread looks dead` line and send a notification; the server is left running. Restart
  after the alert is opt-in (`CODER_LIVE_RESTART=1`). A timeout while the server used CPU is read as busy and not counted
  (bead 3emk).
- `provenance.py install-runtime` and `runtime-path`: install an origin-tier release archive (the macOS llama.cpp
  build) under `~/.qwen-coprocessor-stack/runtimes/`, after the archive and every member match the manifest, and print
  where the binary goes. The Mac keepalive now gates the `llama-server` of `embed-local` and `rerank-local`
  (binary and dylibs hashed at launch and adopt; an adopted server must run the gated binary) and the start scripts
  run the manifested `llama.cpp@b12649-macos-arm64` by default (bead 7mks).
- `provenance.py check-path --verify-sha256`: hashes the local file at PATH and compares it with the
  manifest's sha256. Refuses a missing file, a symlink, a non-regular file and anything over 512 MiB.
  Without the flag `check-path` is unchanged (RDR-017 P2, gj36.3.6).

### Changed

- The provenance allowlist's `origin` tier includes `thinkingmachines`, the authors of Inkling 2 Mini and
  `TML-d24-varloop-research`, so their files (the DSpark `mtp.safetensors` drafters, the varloop weights) are fetched
  from the source rather than through a packager (RDR-018).
- `provenance.py fetch` now checks the head of every `.gguf` and `.mmproj` (must start with the GGUF magic) and
  `.safetensors` file (an 8-byte header length that is non-zero, at most 100 MB and inside the file, then a UTF-8 header
  that starts with `{` and parses as a JSON object), as it already did for `.gguf_file`. It catches a file whose head is
  the wrong format; a truncated file is caught by the sha256 and the short-read check, and a hostile one by neither. The
  check runs on fresh, resumed and already-present files. A file `fetch` downloaded is deleted on refusal; a file that was
  already on disk is refused and left in place. No refusal writes a manifest entry. A download whose first bytes are wrong
  stops at the first chunk, and a `.part` with a wrong head is deleted before it is hashed (bead mc46).
- `vision-mac`, `reason-mac` and `coder-mac` now bind `127.0.0.1` instead of `0.0.0.0` (`MAC_BIND_HOST`; `0.0.0.0`,
  `localhost` and `127.0.0.1` are accepted). A server that is already running keeps its old bind until the keepalive next
  starts it. Set `MAC_BIND_HOST=0.0.0.0` in the plist for a client on another machine (bead 3emk).
- `embed-local` (:8081) and `rerank-local` (:8082) bind `127.0.0.1` instead of `0.0.0.0`, under the same `MAC_BIND_HOST`.
  `start-embed-server.sh` and `start-rerank-server.sh` default to `127.0.0.1` when run by hand, accept `127.0.0.1`,
  `localhost` and `0.0.0.0`, and refuse any other value with a message and exit status 1; the keepalive hands them its
  checked value. A normal keepalive reload (SIGTERM) stops both servers and the keepalive starts them again with the new
  bind; a keepalive that dies without its trap (SIGKILL) leaves them running, and they are adopted with the bind they have.
  `localhost` binds the IPv6 loopback only with this llama-server build; use `127.0.0.1` (bead wwqt).
- coder-mac's launch gate now runs `provenance.py` under the same wall-clock bound and 60 s refusal cache as the other
  slots, so a TCC-blocked python refuses instead of stalling the loop (bead 8f2i).
- The default `llama-server` of `start-embed-server.sh` and `start-rerank-server.sh` moved from
  `$HOME/src/llama.cpp/build/bin/llama-server` to the installed, manifested
  `~/.qwen-coprocessor-stack/runtimes/llama.cpp-b12649-macos-arm64/`. Run
  `provenance.py install-runtime --id llama.cpp@b12649-macos-arm64` first, then pull, then reload the Mac
  keepalive promptly. `LLAMA_BIN` and `LLAMA_DIR` still override, and the keepalive refuses them (bead 7mks).

### Fixed

- A `.qwen/settings.json` (user or project) with a `modelProviders.openai` entry whose `id` equals the backend's model no
  longer redirects an agentic spawn: the request went to the entry's `baseUrl`, or to api.openai.com when it had none,
  carrying the supervisor's resolved key. The per-spawn system settings entry replaces the user's and the project's.
  Side effect, for every agentic backend including local ones: a `model.generationConfig` in user, project or admin
  settings (`samplingParams`, `extra_body`, `timeout`, `maxRetries`, `contextWindowSize`, `modalities`, ...) no longer
  applies to agentic spawns, because qwen-code takes every generation field from the entry. `contextWindowSize` and
  `modalities` come from qwen-code's model-id tables (unchanged for `qwen`, `default_model` and `inkling-2-mini`);
  qwen-code's defaults apply to timeout (120 s) and rate-limit retries (10 x 60 s). There is no per-backend sampling,
  timeout or retry setting yet. (cimn)
- The provenance skill's box listing step names the Windows profile path as `C:\Users\<user>` instead of one
  person's profile (#223).

## [0.14.0] - 2026-10-12

Makes one-shot dispatch dependable with models that narrate before they act. A dispatched
run that ends without changing its worktree now gets one follow-up and is reported as an
error if it is still empty, where before it came back `completed`; every dispatch carries a
standing one-shot preamble; and `qwen_dispatch` sends progress notifications while it runs.
Also: an optional build-identity check in the backend health probe, a settings-page warning
for the providers-set-but-dispatch-off trap, all tools registered through `registerTool()`
with read-only annotations, and CI that no longer re-tests a tree its pull request gated.
Most of this release was written by `qwen_dispatch` runs on DeepSeek V4.1 Flash and reviewed
before merge.

### Added

- Backend field `expected_build` (bead 55q). The health probe only checked liveness, so a
  backend was reported healthy while a DIFFERENT llama-server build was answering on its
  port. When `expected_build` is set, `probeHealth` additionally GETs the server's `/props`
  endpoint and requires the reported `build_info` to contain that substring (llama-server
  reports e.g. `b11541-f2918cabb`; an operator sets `b11541`). A mismatch — or an
  unreadable, non-OK, or non-JSON `/props`, a missing/non-string `build_info`, or no
  substring match — makes the backend unhealthy, with one `backend_build_mismatch` warning
  per mismatch episode. With the field unset or empty, no `/props` request is made and
  behavior is unchanged. `qwen_backends` shows the configured value when set.
  `config/coprocessor-pool-coder-mac.example.json` sets it on `coder-box`.
- `qwen_dispatch` now sends MCP progress notifications while a run is in flight (bead ht9).
- The session settings page warns when providers are set but dispatch is off for the
  session, and ticking a provider while Dispatch is still on "use the launch environment"
  switches it to "on". An explicit "on" or "off" is never overridden (bead 9jui).
- `readOnlyHint` annotations on `qwen_poll`, `qwen_backends`, `qwen_sessions`,
  `qwen_extensions`, `qwen_tokenize`, `qwen_embed` and `qwen_rerank` (bead bpv).

### Changed

- All 21 MCP tools are registered with `registerTool()` in place of the deprecated
  `.tool()` form. Names, descriptions, input schemas and behaviour are unchanged (bead bpv).
- CI no longer runs on pushes to main: pull requests are the gate, and the merge
  push re-tested the same tree. The suite can still be run by hand with
  `workflow_dispatch`, and superseded runs on the same ref are cancelled.
  `release.yml` gains a non-cancelling concurrency group (bead eoy).
- `qwen_dispatch` no longer reports `outcome: "completed"` for a write-authorised run that ended
  without changing its worktree (bead q5mj): such a run gets one follow-up nudge message, and if the
  worktree is still unchanged afterwards and the agent did not reply with the `NO_CHANGES_NEEDED`
  sentinel the outcome is `error`. Every dispatched prompt now carries a standing one-shot preamble
  telling the agent nobody can answer questions and not to end its turn on an announcement.

### Fixed

- `config/coprocessor-pool-openrouter.example.json`: both DeepSeek entries declared a
  200,000-token context; the models have 1,048,576 (bead 9jui).

## [0.13.0] - 2026-10-12

Makes paid and local backends a deliberate, per-session choice. The session settings
page (`qwen_settings`, `/qwen-stack:dispatch`) lets the user opt a session in to
`qwen_dispatch`, pick its provider backends and its extension loadout from the browser,
where before that took two environment variables at launch. The `pin_only` backend flag
keeps a backend out of automatic selection, so a paid remote model is used only when it is
named, routed to by role, or ticked as a dispatch provider; the OpenRouter example pool
marks its paid entries that way and adds two DeepSeek entries. On the ops side the Mac
keepalive now holds a second coder (coder-mac, Qwen3-Coder-Next MLX 4-bit on :8085), and
`provenance.py fetch` can be re-run after an interruption without starting over.

Upgrade note: a supervisor older than 0.13.0 ignores `pin_only`. Do not add paid
`pin_only` backends to a shared `config.json` until every session reading it runs 0.13.0.

### Added

- Backend field `pin_only` (bead 9jui). A `pin_only: true` backend is never chosen by
  automatic selection: not by `qwen_spawn`/`qwen_oneshot` without `opts.backend`, not by
  `qwen_chat` without a backend or role, not by embed/rerank/tokenize, and not by a
  dispatch provider without a `backend` pin. It is chosen by `opts.backend`, a provider
  that pins it (settings page included), or an explicit `opts.role` its `roles` contains.
  A weight of 0 cannot do this (it is clamped to 1). The no-backend errors now name the
  pin-only backends and how to select one; `qwen_backends` and the settings page show the
  flag. A non-boolean `pin_only` skips that backend at load with a `config_invalid`
  warning. `config/coprocessor-pool-openrouter.example.json` adds `deepseek-pro-openrouter`
  and `deepseek-flash-openrouter` (both `pin_only`, role `deepseek`); docs: "Using a paid
  remote model deliberately" in `docs/USER_GUIDE.md`.

- A per-session settings page for `qwen_dispatch` (bead 9sm2). The new read-only MCP tool
  `qwen_settings` returns `{url, state}`; the URL is a loopback HTTP page (127.0.0.1, OS-assigned
  port, random token per supervisor start, Host/Origin checks, CSP) where a person turns dispatch
  on or off for that session, ticks the backends dispatch may use as pinned providers, and picks
  the default extension loadout. State is in memory per supervisor process and is never written
  to disk or `config.json`; with nothing set on the page, `QWEN_DISPATCH_ENABLE`,
  `QWEN_AGENT_PROVIDERS` and `QWEN_DEFAULT_EXTENSIONS` behave as before. No tool or argument can
  change a setting; the page's `POST` is the only write path. The `dispatch_not_enabled` message
  names the page. New skill `/qwen-stack:dispatch` opens it. The settings server closes with the
  supervisor.

- `scripts/ops/keepalive-mac.sh` holds a second coder, **coder-mac**: Qwen3-Coder-Next
  MLX 4-bit on :8085 (`mlx_lm.server`), served from the manifested snapshot and gated
  by `provenance.py check-path --host mac`. `touch ~/.qwen-coprocessor-stack/coder-mac.off`
  stops it without a keepalive restart; `CODER_MAC_ENABLED=0` removes the slot. Example
  pool: `config/coprocessor-pool-coder-mac.example.json` (bead 4f81).
- `provenance.py fetch` can be re-run after an interruption without starting over: a
  weight file already in `--dest` whose sha256 matches upstream is kept, and a `.part` is
  continued with a Range request (`--no-resume` opts out). A transfer that ends early is
  now an error that keeps the `.part`, not a short file that fails its hash check and is
  deleted. The sha256 of every finished file is still compared with upstream (bead cl2p).
  `fetch` also refuses a file whose upstream metadata carries neither an LFS sha256 nor a
  blobId; before, such a file was manifested with its own hash and compared with nothing.
- `provenance.py fetch` locks its destination: a second fetch into the same `--dest`
  is refused while the first runs (flock on `.<dest>.fetch.lock` beside the directory,
  released when the process exits). It also re-reads the manifest just before writing
  its entry, so an entry recorded by another command during a long download is kept.

### Changed

- A pool that sets `pin_only` on `glm-openrouter` (as the OpenRouter example now does)
  stops routing unpinned work to it. Pools that do not set the flag route as before.

### Fixed

- `keepalive-mac.sh` reaped every `mlx_lm.server` when restarting reason-mac. The reap
  and singleton patterns are now port-specific.
- `keepalive-mac.sh` killed any second `mlx_vlm.server` as a vision-mac duplicate. The
  vision pattern is now tied to :8083 like the others (bead s9rm).

## [0.12.0] - 2026-10-11

Ships the RDR-002 §Layer 1 extension-lifecycle surface: five new MCP tools
(`qwen_extension_install`/`remove`/`enable`/`disable`/`update`) alongside the
existing read-only `qwen_extensions`/`qwen_reload_extensions`, plus the
`/qwen-stack:extensions` skill and `USER_GUIDE.md` rewritten for the full
lifecycle (was read-only-listing-only). Local sources are ungated; remote
sources (git/npm/marketplace) are refused unless `QWEN_ALLOW_REMOTE_INSTALL=1`
is set in the supervisor's environment. `--scope` accepts only
`user`/`workspace` (upstream's `system`/`systemdefaults` are validated but
silently downgraded to `user` — this wrapper refuses them instead);
`enable`/`disable` default to the explicit scope `user` when omitted, not
upstream's own asymmetric default. `update` classifies every target via its
`.qwen-extension-install.json` before exec and fails closed on missing or
unrecognized metadata; it never shells a raw `--all` — omitting `names`
enumerates and updates every installed extension individually, reporting
per-item `updated`/`refused`/`failed` results. Every successful mutation
reloads the supervisor's installed-extensions cache itself; no manual
`qwen_reload_extensions` step is needed afterward. (Naming note: RDR-002
calls the listing-detail verb `inspect`; the skill has always spelled it
`info` — same behavior, no functional gap, just a name that never matched
across the two documents.)

Also in this release: the provenance guard hook no longer denies ordinary
curl use. Its two fetch rules tested the whole command text, so any command
that mentioned curl or wget and a Hugging Face hostname anywhere was denied,
and so was a curl or wget of any GitHub release asset, in every project with
the plugin enabled. They now fire only when curl, wget or aria2c is the
program being run, against a real Hugging Face host or a llama.cpp-family
release.

### Added

- **`qwen_extension_install` / `qwen_extension_remove` / `qwen_extension_enable`
  / `qwen_extension_disable` / `qwen_extension_update` MCP tools.** Thin
  shell-out wrappers around `qwen extensions install`/`uninstall`/`enable`/
  `disable`/`update`, gated on the Phase 0 remote-install decision and the
  `--scope` validation described above. Registered whenever the supervisor's
  installed-extensions cache is wired in, same as `qwen_reload_extensions`.

### Fixed

- **Provenance guard denied unrelated curl and wget commands.** A health check
  followed by a commit message naming Hugging Face, a `grep` for both words,
  and a download of another project's GitHub release (the Actions runner
  tarball, 2026-10-10) were all refused. The command is now cut into segments
  at shell separators and a segment counts only when the fetch tool is the
  program it runs; the release rule covers llama.cpp-family repositories only.
  13 new cases in `hooks/tests/test-provenance-guard.sh`.
- **`qwen_extension_install` no longer hangs the supervisor.** The real
  `qwen extensions install <source>` CLI prompts interactively ("Do you want
  to continue? [Y/n]:") unless `--consent` is passed; the exec layer never
  wrote to the child's stdin, so a real call hung forever. Found via a live
  exercise against the real qwen 0.15.6 CLI, not caught by any fixture-script
  unit test — `qwen extensions link <path>` has the same prompt but, unlike
  install, accepts no non-interactive flag at all upstream; `link` isn't
  wired to any MCP tool yet, so this is dormant, not fixed. `update`'s own
  non-interactivity was separately verified live (not assumed) — no flag
  needed there.
- **`qwen_extension_remove`/`enable`/`disable` now validate `name` before
  exec**, matching the defense `update` already had: refused with
  `unknown_extension` if the name isn't in the installed-extensions cache,
  and with `invalid_name` if it's flag-shaped (a leading `-`, which could
  otherwise be misread by the real CLI's argv parser as an option) —
  independent of cache membership, so a hypothetical dash-prefixed installed
  name still gets refused. The installed-set lookup is case-insensitive,
  matching RDR-002 §Q3's documented upstream matching rule, so the tool
  descriptions' "(case-insensitive)" claim is now implemented, not just
  asserted. `MARKETPLACE_RE` (`classifySource`) hardened the same way,
  closing the one source-shape regex that hadn't already excluded a leading
  `-`.

### Changed

- **`/qwen-stack:extensions` skill** rewritten for the full lifecycle — the
  v0.3 read-only framing ("install/remove/enable/disable are deferred to
  v0.4") is gone. Routes all seven subcommands (`list`/`info`/`install`/
  `remove`/`enable`/`disable`/`update`), documents the remote-install gate and
  the `--scope` restriction at the point of use, and states the auto-reload
  behavior explicitly.
- **`docs/USER_GUIDE.md`**: new "Recipe: manage extensions" section (install
  from a local path, install from git showing the gate refusal, enable/disable
  per scope, remove, update) placed before Troubleshooting.
- **Plugin/marketplace description and tag drift.** `plugins/qwen-stack/.claude-plugin/plugin.json`
  and `.claude-plugin/marketplace.json` said "Qwen 3.6" / tagged `qwen3.6`; the
  box has served Qwen3.8-27B since v0.11's box-promotion release. Both now say
  "Qwen 3" / tag `qwen3` — a generation-level reference rather than a minor
  version pin, so this doesn't go stale again on the next model bump. Version
  fields (`version`, `source.ref`) are untouched; those move only through the
  release flow.

## [0.11.17] - 2026-09-15

`qwen_dispatch` now removes its own session when it finishes, so parallel
dispatches no longer leave idle sessions in the pool (bead
qwen-coprocessor-stack-qad). Also adds the project-scoped `qwen-relay`
Claude Code agent (bead qwen-coprocessor-stack-tse).

### Fixed

- **Dispatch sessions lingered after a normal exit.** The dispatcher stopped
  its session only on wall-clock timeout; after a normal finish the session
  sat `idle` in the pool, holding its qwen-code child, until the reaper swept
  it. It now stops the session on every exit path: before the harvest on a
  timeout (as before), otherwise after the harvest, including when polling or
  the harvest throws. A failing stop never masks the run's result or error, and
  is logged as `dispatch_stop_error`.

### Added

- **`qwen-relay` agent** (`.claude/agents/qwen-relay.md`, repo only; not part
  of the plugin): a haiku subagent that runs one coding task on the local Qwen
  coprocessor through `qwen_dispatch` in a worktree the caller provides, and
  returns the patch with outcome, scope and optional test checks. The caller
  creates and removes the worktree and applies the patch; the relay runs only
  read-only git. Needs a session started with `QWEN_DISPATCH_ENABLE=1` and a
  backend-pinned provider.

## [0.11.16] - 2026-09-14

Pins `qwen_dispatch` to the backend its provider names, so a `qwen-local`
dispatch can no longer land on a paid remote backend by round-robin (bead
qwen-coprocessor-stack-11r).

### Added

- **`agent_providers[].backend`** (optional): pins the provider's dispatch
  spawns to one `backends[].id`, forwarded as the spawn's `backend`. Blank
  values are dropped at load. Recipe:
  `QWEN_DISPATCH_ENABLE=1 QWEN_AGENT_PROVIDERS='[{"id":"box","agentKind":"qwen-local","backend":"coder-box"}]' claude`.
  To use two backends from one session, declare two providers and choose with
  `provider_id`.
- **`backend_unavailable`** error code: a pin naming an id that is not in the
  backend pool fails before anything is spawned. Fixture
  `qwen-dispatch-shapes.json` error codes gain it (additive).

### Fixed

- **Dispatch spawns were never backend-pinned.** The qwen-local dispatcher
  spawned without a backend, so the shared weighted round-robin chose among
  every healthy text backend; with coder-box and glm-openrouter both
  remote/heavy/weight 1, every other dispatch ran on OpenRouter. An unpinned
  provider now logs `dispatch_backend_unpinned` once per provider.
- **An invalid pin escaped the error envelope** as a raw `no backend available`
  exception from the spawn path; it is now the typed `backend_unavailable`.

### Notes

- Dispatch still reports `cost: 0` for every backend; it has no per-backend
  price source.

## [0.11.15] - 2026-09-14

Makes `qwen_dispatch` usable and honest, and scopes it to sessions that ask
for it (bead qwen-coprocessor-stack-n8c). Also the first published build since
0.11.13: 0.11.14 was bumped on `main` but never tagged, so this release carries
its `codeIntel` guidance change as well.

### Changed

- **`qwen_dispatch` is opt-in per session.** The tool refuses with the new
  error code `dispatch_not_enabled` unless the supervisor serving the session
  was started with `QWEN_DISPATCH_ENABLE=1`. Each Claude Code session spawns
  its own supervisor and that process inherits the launching shell's
  environment, so `QWEN_DISPATCH_ENABLE=1 QWEN_AGENT_PROVIDERS='[...]' claude`
  scopes dispatch (and its provider) to one session; `agent_providers` in the
  shared config.json can no longer enable dispatch for every session on the
  machine. The gate is checked before provider lookup. Fixture
  `qwen-dispatch-shapes.json` error codes gain `dispatch_not_enabled`.

### Fixed

- **`qwen_dispatch` never granted write authority** (bead
  qwen-coprocessor-stack-n8c). The qwen-local dispatcher spawned its session
  with `write_authority` unset, so every edit came back `permission_denied` and a
  patch harvest could never produce a patch. Dispatch now grants write authority
  by default (it owns the worktree); a new optional `write_authority: false`
  input keeps a read-only run possible (e.g. `harvest: "value"` planners).
- **A fully refused run was reported `outcome: "completed"` with an empty
  patch.** The poll adapter now walks the session's event stream by cursor and
  counts write-tool `permission_denied` events; a `completed` run with refused
  writes and only empty `patch` artifacts is reported `error`. Value-only
  harvests are exempt. Fixture: `write_authority` added to
  `qwen-dispatch-shapes.json` optional keys (additive).

## [0.11.14] - 2026-06-28

Tightens the RDR-014 `codeIntel` guidance so a coprocessor drives agent-lsp
correctly on the first try, closing the "LSP workspace project resolution"
rough edge seen after v0.11.13. Guidance/docs only — no behavior or contract
change; `codeIntel` stays opt-in.

### Changed

- **`codeIntel` agent-lsp guidance** (`CODEINTEL_GUIDANCE`): now states the
  required `start_lsp`-first ordering, that `start_lsp`'s `root_dir` must be the
  build-manifest directory (a subdirectory in a polyglot monorepo, not the repo
  root), the `ready_timeout_seconds`/`scope` knobs, and — for
  typescript-language-server's "No Project" workspace-symbol behavior — to open
  one file with `list_symbols` before retrying `find_symbol` instead of falling
  back to text grep. "No Project" diagnostics are attributed to the emitting
  tool so the model picks the right remedy. Root-caused and reproduced against
  live `uvx agent-lsp` (bead `14t`, PR #77).
- **Docs** (`USER_GUIDE.md`): the `codeIntel` recipe now tells callers to point
  `cwd` at the project/manifest directory rather than a polyglot monorepo root.

## [0.11.13] - 2026-06-28

Ships the RDR-014 `codeIntel` opt-in: a one-flag way to give a spawned
coprocessor read-only code-navigation tools (agent-lsp) without hand-wiring an
`mcpServers` entry. Built on RDR-013 per-spawn forwarding. Before this release
the code lived only on `main`; the published supervisor silently ignored
`opts.codeIntel` (unknown opt). This release makes it live for plugin installs.

### Added

- **`opts.codeIntel` opt-in agent-lsp provider (RDR-014).** `qwen_spawn` /
  `qwen_oneshot` accept `opts.codeIntel?: boolean`. When `true` the supervisor
  synthesizes, server-side at the opts boundary (`applyCodeIntel`), three
  RDR-013-shaped inputs before the session is built: (1) an **agent-lsp** stdio
  `mcpServers` entry under the reserved key `agent-lsp`, launched via
  `uvx agent-lsp` and scoped via `includeTools` to 10 high-signal read-only
  navigation tools; (2) a **symbol-graph guidance** block folded into the system
  prompt (agent-lsp returns a scored symbol-graph, not `file:line` — the guidance
  points the model at the location-yielding tools); (3) a **`max_tool_calls`
  default of 12**, applied only when the caller left it `undefined` (`0` =
  unbounded is preserved). Unset leaves behavior unchanged. (#74)

### Notes / invariants (RDR-014)

- **Caller-wins on the reserved key.** A caller-supplied `agent-lsp` `mcpServers`
  entry is kept untouched (WARN `codeintel_lsp_key_present`) and the synthesized
  guidance is suppressed (it names agent-lsp's tools specifically); the
  `max_tool_calls` default still applies.
- **`includeTools` is enforced** at MCP discovery on the bare tool name (RF-4):
  the 10-tool surface is a hard scope, not advisory.
- **Trust model inherited from RDR-013.** `uvx agent-lsp` launches at SDK init
  regardless of `write_authority` — `codeIntel` is trusted input, not
  permission-gated.
- **Prereq is host-side.** `uvx` + `agent-lsp` must be available on the
  coprocessor host (not installed by the supervisor); a missing binary degrades
  only that spawn (the agent-lsp tools are absent) — it does not fail the spawn.
- Live-validated against a local build: GLM 5.2 drove 7 scoped agent-lsp tools to
  locate a symbol and its callers, completing in 9/12 tool calls with no
  rabbit-hole. Example config: `config/coprocessor-pool-codeintel.example.json`;
  usage recipe in `docs/USER_GUIDE.md`. (#74, #75)

## [0.11.12] - 2026-06-28

Two coprocessor-provisioning features: per-request model override on `qwen_chat`,
and per-spawn MCP-server + subagent forwarding on the agentic path (RDR-013).
Together they let one remote backend serve many models and let a caller hand the
inner agent exactly the tools a task needs (e.g. an LSP code-intelligence MCP
server) without a host-installed extension.

### Added

- **`qwen_chat` per-request `model` override.** When `opts.model` is a non-empty
  string the outgoing chat-completions request uses it instead of `backend.model`;
  absent/empty is unchanged. Lets a single remote backend URL (e.g. an OpenRouter
  endpoint) serve many models without separate backend entries. (#68)
- **Per-spawn `mcpServers` + `agents` forwarding (RDR-013).** `qwen_spawn` /
  `qwen_oneshot` accept `opts.mcpServers` (stdio / SSE / HTTP server configs) and
  `opts.agents` (subagent definitions); both are forwarded into the inner
  qwen-code agent via the `@qwen-code/sdk` control-protocol `initialize`. Unset
  leaves behavior byte-for-byte unchanged. The tool-boundary schema accepts only
  the JSON-serializable external MCP shapes and **rejects** the in-process
  `type:"sdk"` form. (#70)

### Notes / invariants (RDR-013)

- `opts.agents` is only reachable when `allow_subagents: true` — otherwise the
  inner `agent` tool is excluded and the supervisor warns
  `agents_without_allow_subagents` (the agents would be dead config).
- `opts.mcpServers` is **trusted input**: a stdio server's `command` is spawned
  at SDK session initialization, before any tool call, so it is NOT gated by
  `permissionMode`/`canUseTool` — `write_authority: false` does not make a
  session with stdio `mcpServers` read-only.

### Internal

- CI/release workflows bumped off the deprecated Node 20 Actions runtime
  (`actions/checkout` + `actions/setup-node` → `@v5`). (#67)
- Flaky `round-trip` integration test hardened (logPath truncate race).

## [0.11.11] - 2026-06-28

Remote authenticated providers on the **agentic** path (RDR-012). The
direct-HTTP tools already honored per-backend credentials; this closes the gap
so `qwen_spawn`/`qwen_oneshot` can drive authenticated remote OpenAI-compatible
providers (OpenRouter, Together, Fireworks). Enables, e.g., GLM 5.2
(`z-ai/glm-5.2`) as an agentic backend.

### Added

- **Per-backend credentials on the agentic path.** The SDK env's
  `OPENAI_API_KEY` is now resolved from the chosen backend's own
  `api_key` / `api_key_env` (shared precedence helper `resolveBackendKey`,
  also used by `resolveAuthHeaders`), instead of a single process-global key.
  A credentialed remote agentic backend can now be pooled alongside a local
  no-auth llama-server. Local-only behavior is unchanged (the no-credential
  case still falls back to `OPENAI_API_KEY ?? "sk-local"`).
- **Headers-not-forwarded warning.** When an agentic spawn routes to a backend
  declaring custom `headers` (e.g. OpenRouter `HTTP-Referer`/`X-Title`), the
  supervisor warns once per `backend.id` (`agentic_headers_not_forwarded`):
  `@qwen-code/sdk` has no request-header channel, so those headers reach only
  the direct-HTTP tools. Logs header names, never values.
- **`scripts/shakeout-openrouter.py`** — stdlib-only shakeout for an
  authenticated remote endpoint (auth handshake, chat, JSON-schema,
  tool-calling); plus `config/coprocessor-pool-openrouter.example.json` and
  `config/openrouter.env.example` (1Password secret references).

### Security

- A declared-but-unset `api_key_env` resolves to an explicit empty bearer
  (clean provider rejection) — it does **not** fall back to the `sk-local`
  placeholder and does **not** inherit a process-global `OPENAI_API_KEY`
  (which would leak it to the remote provider); the misconfig is logged with
  the backend id + variable name (never the value).

## [0.11.10] - 2026-06-14

Code-review remediation across the supervisor and the eval harness, plus a full
documentation rebuild. No behavior changes to the tool surface; the supervisor
fixes are correctness hardening.

### Fixed

- **Router:** `classifyCapacity` now guards `ROUTER_HEAVY_THRESHOLD_TOKENS`
  against a malformed value — a non-numeric env var previously parsed to `NaN`,
  making every large prompt classify as `fast` and silently routing it to a
  small backend. `roundRobin` clamps an explicit `weight: 0` to 1 instead of
  zeroing the pool weight.
- **Shutdown:** the tool-handler shutdown guard is now actually activated on
  SIGTERM/SIGINT, so `qwen_spawn`/`qwen_oneshot_vision`/`qwen_chat` reject new
  work during shutdown instead of slipping through.
- **Dispatch (`qwen_dispatch`):** `worktree` is validated as an absolute path,
  `agent_kind` is validated against the known dispatcher set, and a wall-clock
  timeout now reaps the spawned session instead of leaving it running until the
  periodic sweep.
- **Inputs:** `qwen_spawn` `task` and `qwen_send` `message` reject empty strings
  at the validation boundary.
- **Oneshot threading:** an expired or unknown `continuation_id` now surfaces
  `continuation_reset: true` so a caller can tell prior context was lost.
- **Vision:** the image-path allowlist is resolved once and memoized instead of
  re-running blocking `realpath` syscalls per image on every multi-image request.
- **Eval harness:** the scoring subprocess is killed (process-group SIGKILL) on
  timeout instead of orphaning Docker containers; corrupt telemetry lines are
  skipped with a warning instead of aborting the report phase; diff-header
  parsing no longer truncates paths containing spaces.

### Documentation

- Composed `docs/ARCHITECTURE.md`, `docs/USER_GUIDE.md`, and
  `docs/DEVELOPMENT.md`, and rebuilt the README around what problem the stack
  solves, why to use it, how to install it, and where to go next. Diagrams are
  Mermaid.

### Internal

- Root `node_modules/` is gitignored; a stray empty directory was removed.

## [0.11.9] - 2026-06-13

Vision-on-Mac topology hardening plus a silent-correctness fix for concurrent
vision requests. The supervisor change is the serialization of multimodal
backends (`6vl`); the rest is operational (topology, keepalives) and ships in
the repo, not the published package.

### Fixed

- **Concurrent requests to a multimodal backend no longer corrupt each other**
  (`6vl`): `mlx_vlm.server` (the vision backend) has no per-request KV
  isolation — simultaneous `/v1/chat/completions` requests interleave decode
  state and return silently-wrong output (deterministic: 4 concurrent OCR → 2
  garbage; 4 sequential → 4/4 correct). New `runSerial` per-key queue +
  `maybeSerialize`, gated on `backend.modality === "multimodal"`, serialize
  per backend id. Wired into **both** `/v1/chat/completions` paths
  (`dispatchVisionOneshot` and `dispatchChat`), so the `qwen_chat`
  multimodal-fallback / explicit-pin route is covered too — not just
  `qwen_oneshot_vision`. Text backends (coder-box, reason-mac) pass through
  untouched, preserving concurrency. mlx_lm is unaffected.
- **`coder-box` no longer crashes under co-resident load** (`akf` / `081`):
  root cause was VRAM exhaustion when coder-box and the vision model shared
  the box GPU. Resolved by the vision-on-mac topology split (coder-box runs
  alone on the box; vision + the 35B move to the Mac).

### Operational (repo, not the published package)

- **Vision-on-Mac topology**: `coder-box` runs alone on the box; `vision-mac`
  (Qwen2.5-VL-7B via mlx_vlm), `reason-mac` (Qwen3.6-35B-A3B via mlx_lm), and
  the `embed-local`/`rerank-local` bge servers are co-resident on the Mac.
  `config/coprocessor-pool-vision.json` updated accordingly.
- **`reason-mac` generation guardrail**: `keepalive-mac.sh` starts
  `mlx_lm.server` with `--max-tokens 4096` to bound generation length on the
  verbose thinking model.
- **embed/rerank held by the Mac keepalive** (`hvr`): `keepalive-mac.sh` now
  health-checks and restarts `embed-local` (:8081) and `rerank-local` (:8082)
  alongside the MLX servers, so they survive a reboot instead of silently
  dropping.

## [0.11.8] - 2026-06-12

Two reliability cleanups: `qwen_tokenize` MLX routing (`id7`) and keepalive
vision recovery (`0e8`).

### Fixed

- **`qwen_tokenize` no longer 404s on unpinned MLX routing** (`id7`):
  new `Backend.no_tokenize` flag excludes backends without a `/tokenize`
  endpoint (MLX / non-llama.cpp) from UNPINNED tokenize selection. coder-mac
  (MLX) is tagged `no_tokenize`, so unpinned `qwen_tokenize` routes to a
  llama.cpp backend (coder-box / vision-box). An explicit `opts.backend`
  pin is still honoured verbatim (tokenizers are model-specific — never
  silently re-routed).
- **Keepalive escalates to a full re-sequence when "vision-on-top" reload
  fails** (`0e8`): after a coder crash, coder's grown context-checkpoint/KV
  footprint can leave no room for the 21 GB vision model on top, so the
  on-top reload repeatedly OOMs. The keepalive now retries on-top twice,
  then escalates to a full clean re-sequence (kill all → fresh coder →
  vision), which reliably fits. Re-sequence logic extracted to a shared
  `resequence()` function.

Routes agentic coding away from the backend that crashes on it (bead `081`).

### Added

- **Backend `no_agentic` flag**: excludes a backend from the AGENTIC pool
  (`chooseBackend` → `qwen_spawn`/`qwen_oneshot`) while keeping it for
  DIRECT dispatch (`qwen_chat` by modality/role) and `qwen_tokenize`. An
  explicit `opts.backend` pin still overrides.
- **Config**: `coder-box` tagged `no_agentic: true`. Agentic coding now
  routes only to coder-mac (MLX, which survives it); coder-box continues
  serving fast direct `qwen_chat` (role="code") + tokenize.

### Notes

- `081` resolution: Coder-Next on the box (qwen3_next / Gated-Delta-Net,
  llama.cpp Vulkan) reliably crashes on the qwen-code *agentic* request
  shape. Confirmed unfixed by dropping `--cache-reuse`, by `--no-kv-unified`
  (which instead crashes warmup), by a full box reboot, AND by upgrading
  the build b9596 → **b9611** (tested 2026-06-12 — coder-box still crashed
  the agentic oneshot). A *direct* `/v1/chat/completions` to the same
  backend is fine. So the supervisor routes around it rather than waiting
  on an upstream llama.cpp Vulkan fix. coder-mac handles agentic; the box
  is fully used for direct operator dispatch + vision.

Explicit role-based routing for `qwen_chat` (bead `k8j`).

### Added

- **Backend `roles` field** + **`chooseBackendByRole`** + **`qwen_chat`
  `opts.role`**: route operator dispatch to a backend by an explicit,
  operator-assigned role rather than a hardcoded id. Resolution
  precedence in `qwen_chat`: `opts.backend` (id pin) > `opts.role` >
  default (text, multimodal fallback). `roles` is a *soft* routing hint,
  distinct from `modality` (a hard capability) — so a `vision_only`
  multimodal backend can still be reached for text via a role (it stays
  out of the agentic text pool, but role routing ignores that).
- **Config tags** (`config/coprocessor-pool-vision.json`): coder-mac /
  coder-box → `roles:["code"]`; the 35B (vision-box) → `roles:["general",
  "reasoning"]`. So `qwen_chat role="code"` hits the fast Coder-Next pool
  (bulk operator dispatch) and `role="general"/"reasoning"` hits the 35B
  (reasoning/judgment operators) — the *same already-loaded vision model*,
  no extra backend.

### Notes

- Settles `k8j` empirically: a clean direct-vs-direct A/B showed
  Coder-Next handles bulk operator tasks well and ~9× faster, while the
  35B wins on reasoning (e.g. the "9.9 vs 9.11" trap Coder-Next fails).
  Hence explicit per-call role selection rather than a single default
  model or a magic auto-router. `qwen_oneshot`/`qwen_spawn` (agentic,
  coding) are unchanged.

Adds `qwen_chat` — a direct text chat-completion dispatch path for
operator/general work, bypassing the qwen-code agentic harness.

### Added

- **`qwen_chat` MCP tool** (bead `5h5`): POSTs `system`+`user` straight to
  a backend's `/v1/chat/completions` (the text twin of
  `qwen_oneshot_vision`) — no `@qwen-code/sdk`, no agentic preamble, no
  tools. For operator dispatch (extract/summarize/classify/judge/answer).
  Supports `json_schema` (→ `response_format`, parsed into `result.parsed`),
  GBNF `grammar` passthrough, `system`, `no_think` (default true),
  `temperature`, `max_tokens`, and thread `continuation_id` (shared store
  with `qwen_oneshot`/`_vision`). Routes to a `text` backend (multimodal
  fallback); pin a general-instruct model via `opts.backend`.

  Rationale (beads `081`/`k8j`): routing simple operator tasks through the
  qwen-code agentic harness was the root cause of three problems measured
  2026-06-12 — ~20 s latency (preamble prefill) vs ~3–5 s direct;
  prompt-echo on terse instructions; and the coder-box crash (`081`, which
  is the agentic request, not direct chat). `qwen_chat` sidesteps all
  three and is backend-agnostic. `qwen_oneshot`/`qwen_spawn` remain the
  agentic path for real coding-agent work. Verified end-to-end against the
  live 35B (`general-box`): `qwen_chat` → "Tokyo" in 4.6 s.

Fixes the agentic tools (`qwen_oneshot` / `qwen_spawn`) failing in the
published package. They spawn the qwen CLI through
`scripts/qwen-extensions-wrapper.sh`, but `package.json` `files: ["dist"]`
excluded it from the npm tarball — so the published supervisor failed with
`Invalid pathToQwenExecutable: … qwen-extensions-wrapper.sh not found`. The
direct-dispatch tools (embed/rerank/tokenize/extensions/backends) were
unaffected (they don't spawn the CLI), which is why it surfaced only on a
full shakeout. Audited all out-of-`dist` runtime file resolutions; the
wrapper is the only one.

### Fixed

- **Publish the wrapper script**: `files: ["dist", "scripts"]` so
  `scripts/qwen-extensions-wrapper.sh` ships in the npm tarball. Verified
  via `npm pack --dry-run`. Server republished; npx pins `@0.11.4`.

## [0.11.3] - 2026-06-11

Fixes the supervisor never starting under npx/bin launch. 0.11.1/0.11.2
wired `mcpServers` to `npx -y qwen-agent-server`, but the server's
main-module guard was `process.argv[1].endsWith("server.js")` — false for
every symlinked launch (`npx`, `npm i -g`, `node_modules/.bin/...`), where
argv[1] is the bin symlink (".../qwen-agent-server"). So `main()` never
ran, the process exited 0 silently, and the MCP client reported "Failed to
connect". The earlier `node ${CLAUDE_PLUGIN_ROOT}/.../dist/server.js`
launch masked it (argv[1] ended in `server.js`); the npx switch exposed it.
Every in-process unit test passed throughout (they import the module, which
correctly skips `main()`), so nothing caught it.

### Fixed

- **Entrypoint detection is now symlink-robust** (`src/server.ts`): resolve
  `realpath(process.argv[1])` and compare to this module's own realpath,
  with a name-suffix fallback. Works for `node server.js`, npx, global
  install, and `.bin` symlink launches.
- **Regression test** `tests/entrypoint.test.ts` spawns the built server
  through a symlink named `qwen-agent-server` and asserts it answers
  `initialize` — the exact production launch path, which no prior test
  exercised.

Versions bumped `0.11.2 → 0.11.3` in lockstep (server republished).

## [0.11.2] - 2026-06-11

Fixes the plugin source so installs are scratch-immune. 0.11.1 pointed
the marketplace at a `git-subdir` source with `path: "."`, but Claude
Code's `git-subdir` only resolves a plugin living in a **subdirectory** —
`"."` sparse-checks out just the repo's top-level files, omitting
`.claude-plugin/`, so the plugin had no manifest. (Plain `git` is an
unsupported source type.)

### Changed

- **Plugin relocated to `plugins/qwen-stack/`** (manifest + the five
  skills: `backends`, `budget`, `defaults`, `extensions`, `status`),
  matching the ecosystem layout. `marketplace.json` plugin source is now
  `git-subdir` with `path: "plugins/qwen-stack"`, `ref: v0.11.2` — installs
  clone only that subtree.
- **Supervisor republished as `qwen-agent-server@0.11.2`** (no code change
  from 0.11.1; version bumped only to keep the strict parity gate —
  `SUPERVISOR_VERSION` == plugin == marketplace — passing). Plugin
  `mcpServers` pins `npx -y qwen-agent-server@0.11.2`.

## [0.11.1] - 2026-06-11

Packaging release: make the plugin installable without copying the
working tree. Previously the marketplace used a directory source, so
`plugin install` recursively copied the entire repo — including
gitignored runtime weights and eval scratch (24 GB+ at worst) — and hung.

### Changed

- **Supervisor distributed via npm.** `mcp-bridges/qwen-agent-server`
  `package.json` un-`private`d, gains `bin` + `files: ["dist"]`, drops
  the dev-only `postinstall: tsc` (replaced by `prepublishOnly`), and the
  entrypoint gains a `#!/usr/bin/env node` shebang. The plugin's
  `supervisor` MCP server now runs `npx -y qwen-agent-server@0.11.1`
  instead of `node ${CLAUDE_PLUGIN_ROOT}/.../dist/server.js`. Rationale:
  `@qwen-code/sdk` self-locates and spawns its own on-disk CLI, so the
  server cannot be bundled into a single file — `npx` lets the registry
  resolve the 56 MB SDK + deps at run time (bead `7e1`).
- **Marketplace plugin source → `git-subdir` @ `v0.11.1`.** Installs now
  clone only tracked files; `models/`, `node_modules/`, and eval scratch
  are never copied.
- **bge embed/rerank models relocated out of the repo.**
  `start-embed-server.sh` / `start-rerank-server.sh` default `MODELS_DIR`
  to `~/.qwen-coprocessor-stack/models` (legacy `$ROOT/models` fallback),
  keeping the plugin source tree small.

## [0.11.0] - 2026-05-21

A consolidated minor release covering everything since 0.10.0. The
intermediate `0.10.1` in `plugin.json` was an in-tree bump that never
shipped as a git tag — its sole fix (`61j`) is folded in below.

### Added

- **`qwen_embed`, `qwen_rerank`, `qwen_tokenize` MCP tools** with
  progress notifications (`515ece0`, bead `q42`). Routed by declared
  backend modality (`embedding` / `rerank` / `text`) via
  `chooseBackendByModality`; bypass the SDK/Qwen-CLI pipeline and POST
  to backend `/v1/...` directly.
- **`continuation_id` threading** across `qwen_oneshot` and
  `qwen_oneshot_vision` (`63fe8fc`, bead `25f`). 3 h TTL, 20-turn cap,
  in-process only. Cross-tool threading supported — vision can
  continue an oneshot thread (prior images replaced with
  `[image attached in prior turn]` placeholders, v1 limitation).
- **GBNF grammar passthrough** on `qwen_oneshot_vision`
  (`974ed32`) via `opts.grammar`. Strictly stronger than
  `json_schema`; emitted as llama-server's `grammar` field for
  token-by-token constrained decoding.
- **Backend `modality` field** plus `active_sessions` count and
  `qwen_oneshot.elapsed_ms` reporting (`0511afa`). Backends can declare
  `text` / `multimodal` / `embedding` / `rerank`.

### Changed

- **Shared OpenAI-compat dispatch helper** factored out of the vision
  and embedding paths (`e6ea649`, bead `zaz`); also adds optional
  `auth` / `headers` fields to `Backend` for backends that need bearer
  tokens or custom headers.
- **README setup uses `hf` rather than the deprecated
  `huggingface-cli`** (`bfebbd8`, bead `q42`).

### Fixed

- **`chooseBackend` modality filter** (bead `w63`). The chat-dispatch
  router (`qwen_spawn`, `qwen_oneshot`) ignored `Backend.modality`,
  letting chat tasks land on embedding/rerank backends — those don't
  implement `/v1/chat/completions` and the call failed immediately.
  `qwen_oneshot_vision` shared the bug and would route to embed/rerank
  backends, then waste a roundtrip before failing with
  `backend_no_mmproj`. `chooseBackend` now restricts the candidate
  pool to `modality ∈ {text, multimodal, unset}` after the explicit-
  pin step (pin still bypasses the filter — caller authority); the
  local-fallback step uses the same filter.
  `qwen_oneshot_vision` switched to `chooseBackendByModality("multimodal")`
  for correct selection and fast-failure when no multimodal backend is
  configured.

- **Upstream API error detection in `qwen_oneshot`** (bead `61j`,
  originally bumped `plugin.json` to 0.10.1 but never tagged — folded
  into 0.11.0). The Qwen CLI surfaces upstream HTTP / streaming / tool
  failures by writing a bracketed sentinel (`[API Error: ...]`,
  `[Stream Error: ...]`, `[Tool Error: ...]`) to stdout and exiting 0.
  The supervisor was treating that as a successful turn.
  `matchUpstreamCliError()` now detects the sentinels once the session
  reaches idle/complete and sets `error.code='upstream_api_error'`
  without retrying.

## [0.10.0] - 2026-05-17

### Added

- **`qwen_oneshot_vision` MCP tool** — stateless multimodal dispatch.
  Accepts `{task, images, opts?}` where `images` is an array of
  `{path}` / `{url}` / `{base64, mime}` discriminated-union entries.
  Bypasses the `@qwen-code/sdk` pipeline (which is text-only — the
  SDK's `ContentBlock` union has no `ImageBlock`) and POSTs OpenAI-
  compatible content arrays directly to the chosen backend's
  `/v1/chat/completions` endpoint. Returns a `VisionOneshotResult`
  with `ok` / `result` / `parsed` / `usage` / `elapsed_ms` /
  `backend_id` / `error` parity with `qwen_oneshot`.

  Backend selection mirrors `qwen_spawn`'s `chooseBackend` logic;
  `opts.backend` pins to a specific backend id. `opts.json_schema`
  emits `response_format.json_schema` with `strict: true`.
  `opts.no_think` defaults to true (prepends `/no_think` to the user
  message to suppress thinking-mode reasoning that would otherwise
  eat the token budget on vision tasks).

  Error code `backend_no_mmproj` is set when the backend rejects the
  request with the llama-server hint *"image input is not supported
  - hint: if this is unexpected, you may need to provide the
  mmproj"*. Callers can route around or fail cleanly.

- **`scripts/start-stack.sh` and `scripts/launch-llama-vulkan.cmd`
  enable multimodal via `--mmproj`.** The Mac/Metal local backend
  picks up an optional `MMPROJ_FILE` env var (defaults to
  `mmproj-Qwen3.6-27B-F16.gguf` in `models/`) and prints which mode
  it lands in. The Windows / Strix Halo launch hard-wires the BF16
  35B-A3B projector at `D:\models\mmproj-Qwen3.6-35B-A3B-BF16.gguf`.

  **Prerequisite for operators** wanting multimodal: download the
  matching `mmproj-*.gguf` from the same HuggingFace repo as the LM
  weights, place it alongside the model file (matching name pattern),
  and restart `llama-server`. `/v1/models` reports `capabilities`
  including `'multimodal'` once the projector is loaded.

### Notes for integrators

- Existing `qwen_oneshot` and the rest of the SDK-backed tool surface
  remain text-only and unchanged. `qwen_oneshot_vision` is a separate
  code path that does not affect the supervisor's session pool or
  KV-cache affinity (the multimodal call is stateless per-request).
- `cache-reuse` is silently disabled by `llama-server` in multimodal
  mode, per upstream behaviour. The launch flag stays set on the
  Strix Halo box; the downgrade is logged at model-load time.

## [0.9.0] - 2026-05-16

### Fixed

- **Supervisor pino loggers redirected to stderr** ([#1](https://github.com/Hellblazer/qwen-coprocessor-stack/pull/1)).
  Default pino destination is stdout; the supervisor is an MCP stdio
  server, so log lines were interleaving with the JSON-RPC protocol
  channel. Claude Code's MCP plugin tolerated the noise; the reference
  Python MCP SDK rejected it with strict `JSONRPCMessage` pydantic
  validation. Discovered when running nexus's spike-D tier-B bench
  through a Python `mcp.ClientSession`. New shared `createLogger(name)`
  factory in `mcp-bridges/qwen-agent-server/src/log.ts` binds every
  logger to `pino.destination(2)`. Subprocess-level regression test
  asserts stdout is empty + stderr contains pino lines.

### Added

- **`docs/integrations/`** — durable record of downstream consumers.
  - `qwen-dispatch-nexus.md`: design sketch + shipped-state record for
    the nexus integration across operator dispatch, aspect extractor,
    and tier-B agentic tools.
  - `qwen-offload-audit-2026-05-14.md`: ranked candidate audit of
    nexus `claude_dispatch` / `claude -p` call sites.
  - `qwen-offload-2026-05-session-summary.md`: comprehensive
    session-end record (17 PRs, bench results, end-state per call
    site, what we know about Qwen3.6-35B-A3B as a coprocessor).
- **README "Downstream integrations" section** documenting the three
  nexus integration tiers, the `nx` Qwen Code extension prerequisite
  for tier-B routing, and the MCP-stdio protocol note about #1.

### Notes for integrators

Any third-party MCP-stdio client connecting to a pre-0.9.0 supervisor
binary will hit the `JSONRPCMessage` validation error described under
[Fixed]. Rebuild from `main` (or use 0.9.0+) before wiring in.

## [0.8.1] - 2026-05-09

### Fixed

- `qwen_oneshot` strips markdown code fences from JSON-conforming
  responses; the model occasionally wraps schema-valid JSON in
  ` ```json ... ``` ` despite the system-prompt directive.
- Bench harness: extract Claude answer from `structured_output`
  envelope key (prior versions walked `iterations[].message.content[]`,
  which is metadata only).

## [0.8.0] - 2026-05-09

### Added

- **`qwen_oneshot` MCP tool** — stateless single-turn dispatch:
  spawn → wait until idle → optional JSON parse + retry → stop.
  Drop-in shape for `claude -p --json-schema` operator dispatch.
- `SpawnOpts.thinking_mode` (default false; Qwen3.6 ships with
  thinking ON, causes ~6× output bloat on dispatch workloads).
- `SpawnOpts.json_schema` — passed through to the inner Qwen CLI for
  schema-constrained generation.
- `scripts/bench/` — A/B harness comparing `qwen_oneshot` against
  `claude -p --json-schema` across operator-shaped prompts.

## [0.7.0] - 2026-05-08

### Added

- Backend-derived `session_budget` defaults: `max_context_tokens`
  default is now `floor(0.85 × backend.ctx_size)` when the backend
  declares one.
- `qwen_sessions` MCP tool — live overview of pooled sessions
  (task_id, backend, state, last-poll, turns, budget counters).

## [0.6.0] - 2026-05-07

### Added

- Live `budget` field on every `qwen_poll` response carrying
  `est_tokens / max_tokens / tool_calls / max_tool_calls`. Event-only
  pressure-threshold callers were missing early warning when a single
  oversized tool_result tripped multiple thresholds on one iteration.

## [0.5.0] - 2026-05-06

### Added

- `/qwen-stack:budget` slash command — operator-facing surface for
  the `session_budget` caps stored in
  `~/.qwen-coprocessor-stack/config.json`.

## [0.4.0] - 2026-05-06

### Added

- **Session budget guardrail** — caps on accumulated tool_result
  context and tool_call count abort a runaway session cleanly before
  the HTTP layer crashes with `ECONNRESET`. Two caps:
  `max_context_tokens` (chars/4 estimate, default 111k) and
  `max_tool_calls` (default 0 = unlimited).
- `context_pressure` event fires once each at 50 / 75 / 90 % of
  `max_context_tokens` for long-running pollers that want to wind
  down gracefully.

## [0.3.1] - 2026-05-05

### Fixed

- Drop dead `currentTarget` reference; strip the `Type` suffix from
  `info.source` event payloads.

## [0.3.0] - 2026-05-05

### Added

- `/qwen-stack:extensions` and `/qwen-stack:defaults` skills — list
  installed Qwen Code extensions; manage the session-default extension
  list applied when a spawn doesn't specify `opts.extensions.only`.
- Plugin renamed from `qwen-coprocessor-stack` to `qwen-stack`.

### Removed

- Admin gate. Slash commands no longer require an opt-in flag; they
  enforce their own scope.

## [0.2.1] - 2026-05-05

### Added

- `/qwen-status` overview slash command — plugin version, supervisor
  process, build freshness, backends + health, env overrides, red flags.

## [0.2.0] - 2026-05-04

### Added

- `/qwen-stack:backends` slash command — backend lifecycle management,
  edits `~/.qwen-coprocessor-stack/config.json` in place; supervisor
  hot-applies on next spawn.
- Hot reload of the config file (mtime-cached) — no supervisor
  restart needed on config edits.

## [0.1.0] - 2026-05-04

### Added

- Initial release as a Claude Code plugin
  (`.claude-plugin/plugin.json`).
- MCP supervisor exposing `qwen_spawn / qwen_poll / qwen_send /
  qwen_stop / qwen_backends`.
- Multi-backend pool with KV-cache affinity per task_id.
- Per-spawn extension loadout (RDR-002): `opts.extensions: {enable?,
  disable?, only?}` wired through the qwen-extensions wrapper script.
