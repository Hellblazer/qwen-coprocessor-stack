# qwen-agent-server

Stateful MCP supervisor that exposes a local Qwen Code inference stack as a
set of MCP tools. A "supervisor" here is the process that receives tool calls
from Claude Code and manages the work behind them. The stateful tools
(`qwen_spawn`, `qwen_poll`, `qwen_send`, `qwen_stop`, `qwen_sessions`) run
long-lived `@qwen-code/sdk` sessions, one qwen session per task. A "qwen
session" is one run started by `qwen_spawn`. The one-shot tools
(`qwen_oneshot`, `qwen_oneshot_vision`) serve single-request shapes. The direct
tools (`qwen_chat`, `qwen_embed`, `qwen_rerank`, `qwen_tokenize`) send HTTP
requests straight to a backend, because the SDK path handles text only.
`qwen_dispatch` runs one agent on a repo. The operate tools are
`qwen_backends`, `qwen_extensions`, `qwen_reload_extensions`, and
`qwen_settings`. The extension lifecycle tools are `qwen_extension_install`,
`qwen_extension_remove`, `qwen_extension_enable`, `qwen_extension_disable`, and
`qwen_extension_update`. The server registers 21 tools in total. See the
[README's Tools section](../../README.md#tools) for the full list and per-tool
detail.

The server is intentionally minimal. It is a thin supervisor layer, not a
framework. All inference happens inside Qwen Code through the SDK. The server
handles qwen session lifecycle, backend routing, and the `canUseTool` permission
gate. See `docs/rdr/RDR-001` for the full architecture rationale.

---

## Quick start

Most users should install the plugin and not run the supervisor from a
checkout. The plugin runs the published npm package
(`npx -y qwen-agent-server@0.14.0`), so no local build is needed. The tested
install steps are in the top-level [README](../../README.md#install).

To run a checkout for development:

1. Install the Qwen Code CLI with `npm install -g @qwen-code/qwen-code`. Check
   it with `qwen --version`. If `qwen` is not on `PATH`, set `QWEN_REAL_BIN` to
   the absolute path of the binary. The supervisor exits at startup if it cannot
   find either.
2. In this directory, run `npm install`, then `npm run build`.
3. Start a backend. With no `QWEN_BACKENDS` and no config file, the built-in
   default is one backend, `local-27b`, at `http://localhost:8080/v1`. That
   backend is a llama-server you run yourself. Its health endpoint
   `http://localhost:8080/health` must return 200. To use other backends, set
   `QWEN_BACKENDS` (see Configuration).
4. To register the checkout by hand instead of through the plugin (development
   only):

```bash
claude mcp add --scope user qwen-agent-server \
  "node /path/to/repo/mcp-bridges/qwen-agent-server/dist/server.js"
```

After registration, the `qwen_*` tools appear in Claude Code's MCP tool list.

---

## Configuration

All configuration is via environment variables passed to the server process.
Backends can also come from `~/.qwen-coprocessor-stack/config.json`. The
backend source order is: `QWEN_BACKENDS`, then the config file, then the
built-in default.

| Variable | Default | Description |
|---|---|---|
| `QWEN_BACKENDS` | `[{"id":"local-27b","url":"http://localhost:8080/v1","model":"qwen3.6-27b-instruct","tier":"local","capacity":"fast"}]` (built-in default, used only when neither `QWEN_BACKENDS` nor the config file supplies backends) | JSON array of `Backend` objects (see `src/types.ts`). Each entry requires `id`, `url`, `model`, `tier` (`"local"` or `"remote"`), `capacity` (`"fast"` or `"heavy"`). Optional: `weight` (default 1). |
| `QWEN_SUPERVISOR_MAX_SESSIONS` | `3` | Maximum number of qwen sessions in the pool. When the pool is full, `qwen_spawn` evicts one qwen session first. It evicts a finished one (`complete` or `error`) if there is one. Otherwise it evicts the qwen session that was polled least recently, even if that session is running. |
| `QWEN_SUPERVISOR_IDLE_TTL_MS` | `1800000` | Milliseconds before an idle qwen session (no `qwen_poll` activity) is evicted. Default = 30 minutes. |
| `ROUTER_HEAVY_THRESHOLD_TOKENS` | `2000` | Estimated token count above which the router prefers a `capacity:heavy` backend. |
| `ROUTER_HEAVY_KEYWORDS` | `prove,derive,architect,design` | Comma-separated prompt keywords that trigger routing to a `capacity:heavy` backend regardless of token count. |

Example with a remote box on the network, next to a local backend:

```bash
QWEN_BACKENDS='[
  {"id":"coder-box","url":"http://qwentescence:1235/v1","model":"qwen","tier":"remote","capacity":"heavy"},
  {"id":"local-27b","url":"http://localhost:8080/v1","model":"qwen3.6-27b-instruct","tier":"local","capacity":"fast"}
]' \
  claude mcp add --scope user qwen-agent-server \
  "node /path/to/repo/mcp-bridges/qwen-agent-server/dist/server.js"
```

The router prefers `capacity:heavy` for prompts over
`ROUTER_HEAVY_THRESHOLD_TOKENS` or containing
`ROUTER_HEAVY_KEYWORDS`, falling back to `capacity:fast`. The `model`
field must match what `/v1/models` returns from each backend (for
llama-server it's the `--alias` value; for LM Studio it's the loaded
GGUF's identifier).

---

## Extensions

Per-spawn Qwen Code extension loadout (RDR-002). The orchestrator chooses
which extensions are active for each qwen session via `qwen_spawn`'s
`opts.extensions` field. The SDK doesn't expose `extensions` in
`QueryOptions` directly. The supervisor bridges by setting
`pathToQwenExecutable` to a wrapper script (`scripts/qwen-extensions-wrapper.sh`)
that reads `QWEN_AGENT_EXTENSIONS` from env and prepends `--extensions <list>`
to the CLI's argv.

**Startup resolution.** The supervisor resolves the real `qwen` binary
once at startup. `QWEN_REAL_BIN` (env override, verified to exist and be
executable) takes precedence; otherwise `which qwen` is consulted. Either
miss is a fail-fast non-zero exit. An operator who hasn't installed Qwen
Code cannot recover at first spawn. Only fixing the install helps.

**Per-spawn semantics.** `opts.extensions` accepts three optional
sub-fields:

| Field | Effect |
|---|---|
| `only: ['a','b']` | Exact-set semantics. `enable` and `disable` are ignored in this branch. Empty `only: []` disables all extensions for the spawn (`--extensions none`). |
| `enable: ['c']` | Additively unions onto the default base. |
| `disable: ['a']` | Subtractively removes from the default base after `enable`. `disable` wins on overlap. |

The default base is `QWEN_DEFAULT_EXTENSIONS` (a comma-list) when
set, otherwise the CLI's defaults (all enabled per
`extension-enablement.json`). In that case the wrapper drops the
`--extensions` flag and the CLI inherits its own behaviour. Because the
supervisor cannot enumerate the implicit set, `enable`/`disable` without
either `QWEN_DEFAULT_EXTENSIONS` or `only` is rejected with a
`spawn_error` envelope rather than silently producing the wrong set.

Example: pin a qwen session to one extension:

```jsonc
// qwen_spawn input
{
  "task": "Refactor the auth module",
  "opts": { "extensions": { "only": ["serena"] } }
}
```

Names match `config.name` from each extension's `qwen-extension.json`,
case-insensitive. Resolved unknown names produce a
`{ error: { code: "spawn_error", message: "unknown extension(s): X" } }`
envelope and no qwen session is started.

**Cache + reload.** The supervisor caches the installed-extension name
list at startup by parsing `qwen extensions list` output. Drain semantics
apply: qwen sessions in flight keep whatever set was resolved at their spawn
time; cache reloads only affect future spawns. Operators who install or
uninstall extensions while the supervisor is running can pick up the
change via the `qwen_reload_extensions` MCP tool. The tool was once gated
behind `QWEN_ADMIN_TOOLS=1` (before v0.3). The gate was removed. The tool is
now registered unconditionally whenever an extensions cache is wired, which
is always the case in `main()`. See RDR-002 §Resolution-algorithm and
§Installed-extensions cache for the full design.

| Variable | Default | Description |
|---|---|---|
| `QWEN_REAL_BIN` | (resolved via `which qwen`) | Override for the real Qwen Code binary path. Verified at startup. |
| `QWEN_DEFAULT_EXTENSIONS` | unset (CLI defaults apply) | Comma-list of extension names that the supervisor uses as the default base for each qwen session when `opts.extensions.only` is unset. |

---

## SDK pin policy

`@qwen-code/sdk` is pinned to the exact version `0.1.7` in `package.json` and
`package-lock.json`. Do not bump it unless the integration suite passes against
a live backend.

The four pin tests in `tests/integration/sdk-behavior.test.ts` check
behaviour that the supervisor depends on and that the SDK does not promise in
its public contract:

| Pin | What it checks | Needs llama-server on :8080 |
|---|---|---|
| 1 (RDR-001 §C1) | Turn 2 reports `cache_read_input_tokens` above 0, so KV-cache locality holds. The KV cache is the memory that holds attention state for the context. | Yes |
| 2 (RDR-001 §C2) | `ask_user_question`, when it is not excluded, arrives as a tool-use block with a structured `questions` list. | Yes |
| 3 (RDR-001 §Q1) | A user turn pushed through `streamInput` after turn 1 is read by the model in turn 2. | Yes |
| 4 (RDR-002 Layer 2) | The wrapper bridge: the SDK runs a script-path executable, passes `QueryOptions.env` into it, and builds an argv that accepts a prepended `--extensions`. | No |

**Why these pins matter.** Three points depend on SDK behaviour that is not
public API:

- `ask_user_question` is excluded from the inner Qwen's tools by default
  (RDR-001 §Q1). The model is told to ask in plain text. The caller's answer
  arrives as a user turn through `qwen_send`, which uses `streamInput`. The
  other route, a `deny` with a message from `canUseTool`, was tested on
  2026-05-04 and did not deliver answers to the model. Do not use it.
- KV-cache affinity depends on the SDK keeping one connection for all turns of
  one `query()` call. The qwen session code sets `session.backend` at
  construction and never changes it (§Q3). An SDK change to connection handling
  could break cache locality without any error.
- The wrapper bridge (pin 4) is how per-spawn extensions reach the inner Qwen
  Code. Without it, `opts.extensions` has no effect.

**Gate before bumping:**

```bash
# 1. Start a backend on :8080. Pins 1 to 3 need it. Pin 4 does not.
curl -sf http://localhost:8080/health

# 2. Run the integration suite
cd mcp-bridges/qwen-agent-server
npm run test:integration
```

The tests read `QWEN_MODEL` (default `qwen3.6-27b-instruct`) and
`OPENAI_BASE_URL`. The health check always uses `http://localhost:8080/health`.

If **any** of the four pin tests fails, do **not** bump the SDK. File a report
against RDR-001 and check whether the fallback paths documented there cover the
regression.

---

## Development

```bash
cd mcp-bridges/qwen-agent-server

# Unit tests (no backend required)
npm test

# Integration tests. Pins 1 to 3 need llama-server on :8080.
# Tests that need a backend skip when :8080 does not answer.
npm run test:integration

# Build
npm run build

# Run directly (after build)
node dist/server.js
```
