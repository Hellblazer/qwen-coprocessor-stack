# User Guide

Task-oriented recipes for actually getting work out of the stack. If you want
the design picture first, read the [Architecture](ARCHITECTURE.md); if you want
to build, test, or operate it, see the [Development & Operations guide](DEVELOPMENT.md).

This guide assumes the stack is installed and at least one backend is healthy.
If not, start with the [Quick start](../README.md#quick-start) and confirm with
`/qwen-stack:status`.

---

## Mental model: three shapes of work

The `qwen_*` tools come in three shapes. Pick by the shape of your task, not by
habit.

| Shape | Tools | Use when |
|---|---|---|
| **Stateful session** | `qwen_spawn` · `qwen_poll` · `qwen_send` · `qwen_stop` | Multi-turn work where context should persist and the prefix cache should stay warm: a coding grind, an interactive investigation. |
| **One-shot** | `qwen_oneshot` (text) · `qwen_oneshot_vision` (image+text) | A single request/response, optionally schema-bounded. Bulk extraction, classification, OCR, synthesis. |
| **Direct modality** | `qwen_embed` · `qwen_rerank` · `qwen_tokenize` · `qwen_chat` | A specific OpenAI-compat endpoint, stateless, no agentic loop. |

In Claude Code you rarely call these by hand — you ask Claude to delegate, and
Claude picks the tool. The recipes below show the underlying call so you know
what to ask for and what comes back.

---

## Recipe: delegate a multi-turn task

Spawn returns immediately with a `task_id`; the model runs asynchronously. Poll
until terminal, answer any clarifying question with `send`, then stop.

```mermaid
sequenceDiagram
  participant You as Caller (Claude)
  participant Sup as Supervisor
  participant Qwen as Qwen backend
  You->>Sup: qwen_spawn({task})
  Sup-->>You: {task_id, chosen_backend}
  loop until state is terminal
    You->>Sup: qwen_poll({task_id, opts:{since}})
    Sup->>Qwen: (async inference)
    Sup-->>You: {state, recent_events, latest_event_id, budget}
  end
  opt model asked a question (state=idle)
    You->>Sup: qwen_send({task_id, message})
  end
  You->>Sup: qwen_stop({task_id})
```

Practical notes:

- **Poll incrementally.** Pass the previous `latest_event_id` as `opts.since` so
  each poll returns only new events.
- **`idle` is not done.** A session goes `idle` when the model finished a turn
  and is waiting for input (often a clarifying question surfaced as plain text —
  the supervisor deliberately does not give the inner Qwen an
  `ask_user_question` tool). Resume with `qwen_send`. Terminal states are
  `complete` and `error`.
- **Watch the `budget`.** Every poll carries `budget: { est_tokens, max_tokens,
  tool_calls, max_tool_calls }`. If `est_tokens` is climbing toward `max_tokens`,
  wind the task down — see [Tune the session budget](#recipe-tune-the-session-budget).
- **`qwen_stop` is idempotent.** Stopping an unknown `task_id` returns
  `{ ack: false }`, never an error.

Inspect what is live at any time with `qwen_sessions` (task_id, backend, state,
last poll, turns, live budget).

---

## Recipe: schema-bounded one-shot extraction

For bulk "read this, give me structured JSON" work, use `qwen_oneshot` with a
JSON schema. It is the drop-in for `claude -p --json-schema`-style dispatch:
spawn → wait → parse → retry on parse failure → stop, all in one call.

```jsonc
qwen_oneshot({
  task: "Extract the title, authors, and year from this paper:\n\n<text>",
  opts: {
    json_schema: {
      type: "object",
      required: ["title", "authors", "year"],
      properties: {
        title:   { type: "string" },
        authors: { type: "array", items: { type: "string" } },
        year:    { type: "integer" }
      }
    },
    max_attempts: 3
  }
})
// → { ok: true, result: "<raw>", parsed: { title, authors, year }, attempts, elapsed_ms, continuation_id }
```

- `parsed` is the validated object; `result` is the raw model text. On parse
  failure the call retries up to `max_attempts`, then returns `ok: false` with
  `error.code = "validation_failed"`.
- Markdown code fences around the JSON are stripped automatically before parsing
  (Qwen wraps JSON in ```` ```json ```` more often than it should).
- **Thread follow-ups** with `opts.continuation_id` — pass back the
  `continuation_id` from a prior call to prepend that conversation (3-hour TTL,
  20-turn cap, in-process; shared with `qwen_oneshot_vision`). If the thread has
  expired the response carries `continuation_reset: true` so you know prior
  context was lost.

---

## Recipe: vision / OCR

`qwen_oneshot_vision` is multimodal (image+text → text). It bypasses the SDK and
POSTs an OpenAI-compat content array directly to a `multimodal` backend, so it
needs a backend with the vision projector loaded (`--mmproj`).

```jsonc
qwen_oneshot_vision({
  task: "Transcribe all text in this screenshot, preserving layout.",
  images: [{ path: "/Users/me/Desktop/shot.png" }],   // or {url} or {base64, mime}
  opts: { backend: "qwentescence" }                    // optional pin
})
```

Setup and safety:

- **Enable vision on the backend.** Download the matching `mmproj-*.gguf` from
  the same HF repo as your LM weights, place it beside them, and restart
  `llama-server` with `--mmproj <path>`. The bundled launchers
  (`scripts/start-stack.sh`, `scripts/launch-llama-vulkan.cmd`) already pass the
  flag when the file is present. Verify with
  `curl http://<backend>/v1/models` → `capabilities` includes `multimodal`.
- **Image-path inputs are sandboxed.** `{path}` is `realpath`'d and rejected if
  the canonical path escapes the allowed roots (`$HOME` and the temp dir by
  default). Extend with `QWEN_VISION_IMAGE_PATHS=/extra/dir1:/extra/dir2`.
  Symlink escapes fail because realpath runs before the allowlist check.
- **URL inputs** are restricted to `http://`, `https://`, `data:`; `file:` and
  other schemes are rejected at the supervisor.
- If you pin a non-multimodal backend you get `error.code = "wrong_modality"`
  up front; if the backend lacks `--mmproj` you get `"backend_no_mmproj"` — both
  clean errors, not crashes.

---

## Recipe: embeddings, rerank, tokenize

Three direct, stateless endpoints. Each requires a backend declaring the
matching modality (except tokenize, which works against any text/multimodal
backend since the tokenizer is colocated with the model).

```jsonc
qwen_embed({ texts: ["first chunk", "second chunk"] })
// → vectors, one per input

qwen_rerank({ query: "how does routing work?", documents: ["doc a", "doc b", "doc c"] })
// → documents scored against the query

qwen_tokenize({ content: "count my tokens" })
// → { tokens, count }   (does not consume a generation slot)
```

`qwen_chat` is the text twin of vision-oneshot: a direct POST to
`/v1/chat/completions`, bypassing the agentic harness — fast and crash-free for
plain operator dispatch when you do not need tools or a session.

---

## Recipe: add and pool backends

Backends are pure config. The primary surface is
`~/.qwen-coprocessor-stack/config.json`; start from
[`config.example.json`](../config.example.json).

```jsonc
{
  "backends": [
    { "id": "local-27b",  "url": "http://localhost:8080/v1", "model": "qwen3.6-27b-instruct",
      "tier": "local",  "capacity": "fast",  "weight": 1, "ctx_size": 32768 },
    { "id": "qwentescence", "url": "http://qwentescence:1234/v1", "model": "qwen3.6-35b-a3b",
      "tier": "remote", "capacity": "heavy", "weight": 1, "ctx_size": 131072, "modality": "multimodal" },
    { "id": "embed-local", "url": "http://localhost:8081/v1", "model": "bge-m3",
      "tier": "local", "capacity": "fast", "modality": "embedding" }
  ]
}
```

Then manage it with slash commands (they edit the file in place and the
supervisor hot-applies on the next spawn — no restart):

| Command | Does |
|---|---|
| `/qwen-stack:status` | One-glance health, build freshness, env overrides, red flags. |
| `/qwen-stack:backends list \| add \| remove \| test` | Backend lifecycle + connectivity test. |
| `/qwen-stack:defaults list \| set <a,b,c> \| set --none \| clear` | Session-default extension list. |
| `/qwen-stack:budget list \| set […] \| clear [field]` | The session-budget caps. |

The one field to get right is **`modality`** (`text` / `multimodal` /
`embedding` / `rerank`). It's the gate that lets the router pick the right
backend for each kind of call, so a mixed pool stays safe. Every field is
documented inline in [`config.example.json`](../config.example.json); the ones
worth knowing:

- **`tier`** (`local` / `remote`) and **`capacity`** (`fast` / `heavy`) — the
  router classifies each task (prompt size + a few keywords) and prefers a
  matching backend, falling back to local if nothing remote is healthy.
- **`weight`** — relative share within a `tier:capacity` pool (weighted
  round-robin).
- **`roles`** — soft routing hints (e.g. `["glm"]`, `["code"]`); a caller can
  route by role instead of pinning an id.
- **Control flags**, each excluding the backend from one path: `vision_only`
  (multimodal backend kept out of the text pool — dedicated to
  `qwen_oneshot_vision`), `no_agentic` (excluded from `qwen_spawn`/`qwen_oneshot`;
  use for endpoints that choke on the agentic request shape), `no_tokenize`
  (excluded from unpinned `qwen_tokenize`), `no_schema` (excluded from
  schema-bounded oneshots), and `pin_only` (never chosen automatically; reached
  only when named — see [Using a paid remote model deliberately](#recipe-using-a-paid-remote-model-deliberately)).

### Remote, authed backends (RDR-012)

A backend pointed at a hosted provider (OpenRouter, Together, Fireworks) carries
credentials. Prefer **`api_key_env`** so the key is read from the environment at
request time and never sits in the file; `api_key` (a literal) is also accepted
and wins if both are set. Extra `headers` (e.g. OpenRouter's attribution
`HTTP-Referer` / `X-Title`) can be attached too.

```jsonc
{
  "id": "glm-openrouter",
  "url": "https://openrouter.ai/api/v1",
  "model": "z-ai/glm-5.2",
  "tier": "remote", "capacity": "heavy", "modality": "text",
  "roles": ["glm"],
  "api_key_env": "OPENROUTER_API_KEY",
  "headers": { "HTTP-Referer": "https://github.com/you/your-repo", "X-Title": "your-app" }
}
```

Start from [`config/coprocessor-pool-openrouter.example.json`](../config/coprocessor-pool-openrouter.example.json).
Two things to know:

- **The supervisor must be launched with the env var set** (e.g.
  `OPENROUTER_API_KEY=… ` in its environment) — `api_key_env` names the variable,
  it does not read a secrets manager. If the variable is unset, the agentic path
  sends no credential and logs `agentic_api_key_env_unset` (the provider then
  rejects the request); the direct-HTTP path just omits the header.
- **`headers` are honored on the direct-HTTP tools** (`qwen_chat`,
  `qwen_oneshot_vision`, `qwen_embed`, `qwen_rerank`, `qwen_tokenize`) but **not
  on the agentic path** (`qwen_spawn`/`qwen_oneshot`) — the `@qwen-code/sdk` has
  no request-header channel, so the supervisor warns `agentic_headers_not_forwarded`
  once per backend. OpenRouter works without them (attribution only). The
  prompt-size capacity heuristic isn't meaningful for a remote heavy endpoint —
  pin it with `opts.backend` or route by `role` rather than leaning on
  auto-capacity.

---

## Recipe: using a paid remote model deliberately

A text backend with `tier: remote` and `capacity: heavy` joins the weighted
rotation for unpinned heavy work, alongside your local coder. A `weight` of 0 does
not opt out; it is clamped to 1. To keep a paid backend out of the rotation, set
`pin_only: true` on it:

```jsonc
{ "id": "deepseek-pro-openrouter", "url": "https://openrouter.ai/api/v1",
  "model": "deepseek/deepseek-v4-pro-0813", "tier": "remote", "capacity": "heavy",
  "modality": "text", "roles": ["deepseek"], "api_key_env": "OPENROUTER_API_KEY",
  "pin_only": true }
```

A `pin_only` backend is never picked by automatic selection: not by `qwen_spawn` /
`qwen_oneshot` without `opts.backend`, not by `qwen_chat` without a backend or role,
not by embed, rerank or tokenize, and not by a dispatch provider that has no
`backend`. If nothing else is healthy the call fails with the usual "no backend
available" error, which names the pin-only backends and how to select one; it never
falls back to one. `qwen_backends` and the settings page still list it and show
`pin_only`, and health probing still covers it. The flag must be a boolean; a
backend with `"pin_only": "true"` is skipped at load with a `config_invalid`
warning, so a typo cannot put a paid backend back in the rotation.

You reach it in three ways:

- **Pin it.** `opts.backend: "deepseek-pro-openrouter"` on `qwen_spawn`,
  `qwen_oneshot`, `qwen_chat` or any direct-HTTP tool. A pin bypasses every
  filter, health included.
- **Route by role.** `qwen_chat` with `opts.role: "deepseek"` picks a healthy
  backend whose `roles` contains it, `pin_only` or not. Asking for a role is asking
  for that class of backend, so this is allowed. The role has to come from the
  caller: a call with no role takes the ordinary path and skips `pin_only`
  backends. Give a `pin_only` backend a role no pooled backend shares (here
  `deepseek`, not `code`), or role routing will rotate through both. Two
  backends that share a role rotate between them; pin by id to choose one.
  `qwen_spawn` and `qwen_oneshot` take no role.
- **Make it a dispatch provider.** Pin the provider's `backend` in
  `QWEN_AGENT_PROVIDERS`, or tick the backend on the settings page (see below;
  it is listed as "pin only" and stays selectable). Ticking it is the opt-in for
  that session.

The DeepSeek and GLM entries in
[`config/coprocessor-pool-openrouter.example.json`](../config/coprocessor-pool-openrouter.example.json)
are `pin_only`. They are reasoning models, so give them generous `max_tokens`.

---

## Recipe: hand a coding task to DeepSeek in DeepSeek Harness

Routing DeepSeek coding work through DeepSeek Harness (`dsh`) is suspended (bead
73bg, 2026-11-15); use this recipe only when you want dsh by name. The routing
rested on the battery below, and its dsh arm turned out to have fetched the merged
solutions from GitHub (T2 `ab-iso1-dsh-contamination-github-fetch-2026-10-29`).
Re-measured with every arm in an allow-list sandbox whose network reaches only the
local proxy, 32 sessions, 2 per bead and arm, dsh gained -0.50 tests over the floor
and the best Claude Code arm +0.50 (T2 `dsh-remeasure-results-2026-11-15`). dsh
tried to fetch upstream in 7 of 8 of those sessions.

The superseded evidence was one battery: four merged beads replayed from their base commit and scored by the
tests their PRs added, 20 sessions, one session per bead and arm except bpv (two).
DeepSeek v4.1-flash in dsh gained a mean of 7.4 tests over the no-op floor, and the
same model in Claude Code 0.4 to 1.4. Most of the gap is two beads (55q, q5mj);
on q5mj the Claude Code arms also broke tests that already passed. dsh's two bpv
sessions scored +5 and +0. dsh sends no reasoning-effort setting and thought about
three times as much per session, so harness and reasoning budget are not separated.
dsh cost 1.5 to 2 times as much per session (USD 0.02 to 0.05). DeepSeek through
`qwen_dispatch` was not measured. Records: T2
`deepseek-bead-replay-isolated-2026-10-18`,
`deepseek-harness-headless-bead-replay-2026-10-18`. The supervisor's DeepSeek
backends stay available for `qwen_chat` and pinned use.

`scripts/dsh/dsh-run.sh WORKTREE TASK_FILE [OUTDIR]` runs one headless dsh
session in a linked worktree and prints one JSON line (`turns`, `is_error`,
`usage` with `cost` in USD, `result`, `outdir`); it exits 1 when `is_error` is
true. It needs DeepSeek Harness in `/Applications` (or `DSH_BIN`) and `timeout`
from coreutils.

- The model is reached through `scripts/dsh/dsh-pin-proxy.py`, a loopback proxy
  to OpenRouter's Anthropic-format endpoint. It pins routing to `DSH_PROVIDER`
  (default `DeepInfra`, no fallbacks), forces the model to `DSH_MODEL`, and
  forwards only `POST /v1/messages` and `GET /v1/models`, so nothing goes out
  unpinned and the port cannot reach other models or account endpoints. It
  logs per-request usage, cost and the serving provider to `OUTDIR/usage.jsonl`,
  never request bodies or keys.
- The OpenRouter key reaches only the proxy, on stdin. dsh gets a dummy key, and
  the session's shell has no OpenRouter variable (checked 2026-10-19). That does
  not put the key out of the session's reach: the session runs as you, so if the
  key is in the Keychain item `ds-openrouter`, a command in the session can most
  likely read it with `security` the way the launcher does. Use a key with a
  spending limit.
- dsh runs in `workspace-write` mode, set by the launcher whatever the caller's
  environment says, with a private `TMPDIR` and telemetry off. Its writes go only
  to the worktree, `/tmp` and that temp dir. Its reads and network are not
  restricted, and what it reads goes to OpenRouter and the pinned provider. An
  escalation request fails closed in headless mode (checked 2026-10-19).
- The main checkout is refused, and so is an `OUTDIR` inside the worktree or in
  a temp directory. The default `OUTDIR` is under `~/.cache/dsh-run`.
- When the session ends or times out, the launcher kills dsh's process group,
  then (`scripts/dsh/reap.py`) orphaned processes that started during the run
  and have their working directory in the worktree or dsh's temp dir: jobs dsh's
  shell tool left behind. The JSON lists them under `reaped` (and `reap_error`
  if the check failed). A job that changed its working directory elsewhere is
  not found, and nothing is reaped if the launcher itself is SIGKILLed. Shells
  and editors you open in the worktree have a live parent and are left alone.
- The key comes from `OPENROUTER_API_KEY` or the Keychain item `ds-openrouter`.
  `DSH_MODEL` picks the model (default `deepseek/deepseek-v4.1-flash-1017`) and
  `DSH_TIMEOUT` the wall limit in seconds (default 1500).

From a Claude session, the `dsh-relay` agent wraps the launcher the way
`qwen-relay` wraps `qwen_dispatch`. The caller creates the worktree (outside
`/tmp`), the agent runs one session, and `scripts/dsh/relay-check.py` builds the
patch, checks its scope and runs an optional test command. The caller reviews and
applies the patch. The test command runs under `scripts/dsh/test-sandbox.sb`
(writes only to the worktree, temp and tool caches) without the key, but it is
still model-written code running before review. The agent caps a session at
570 s; for longer work run `dsh-run.sh` directly. Offline tests:
`/bin/bash scripts/dsh/tests/test-dsh-run.sh`.

---

## Recipe: run Claude Code on Kimi K3.1 Pro

`scripts/kimi/kimi` runs the `claude` CLI against OpenRouter's Anthropic-format
endpoint, with every model role (opus, sonnet, fable, haiku, subagents) set to
`moonshotai/kimi-k3.1-pro`. Arguments go to `claude` unchanged, so `kimi`,
`kimi -c` and `kimi -p "task"` work as they do with `claude`. Link it onto your
PATH once: `ln -sf "$PWD/scripts/kimi/kimi" ~/.local/bin/kimi`.

It uses your normal `~/.claude`: settings, plugins, hooks, memory and the
mailbox. The session is a peer of the Claude sessions on the machine: like the
`claude` shell function, the launcher adds `--channels plugin:conexus@nexus-plugins`
and names the session `kimi_<dir>_<hex>` (no hyphen, so the close gates do not
read it as a bead id) unless you pass `-n` or `-p`. To move an existing session
onto Kimi, resume it with `kimi --resume <id>`; resuming it with `claude` sends
the Kimi model name to Anthropic and fails. The OpenRouter token takes precedence over
the claude.ai login, so the claude.ai connectors are off in this session. On
2026-10-23 a headless run with an Explore subagent sent all of its requests to
Kimi, and none went to Anthropic.

- Moonshot is the only provider, serving mxfp4 weights at USD 2 / 10 per
  million input / output tokens (the `highspeed` tier costs twice that). The
  context is 1M. The `[1m]` suffix the script adds tells Claude Code to use the
  full 1M; `KIMI_CONTEXT_1M=0` drops it. Auto-compact fires at 250K tokens,
  not near 1M: the script sets `CLAUDE_CODE_AUTO_COMPACT_WINDOW` from
  `KIMI_COMPACT_WINDOW` (default `250000`, range 100k to 1M). On 2026-10-23 a
  session left to grow to 330-580K tokens cost about USD 0.12 a request even
  with 97% cache reads, and spent USD 37 in six hours.
- Kimi is reachable only from a session started with `kimi`: the endpoint is
  fixed at launch, so picking the Kimi model with `/model` in a `claude`
  session sends it to Anthropic (`model_not_found`). `/model` also saves its
  choice as the default in the shared `~/.claude/settings.json`, where a Kimi
  name breaks new `claude` sessions; in a `kimi` session there is nothing to
  pick, since every role is already Kimi.
- Claude Code's `total_cost_usd` is a guess for non-Claude models. Read the
  real cost on the OpenRouter activity page.
- The key comes from `OPENROUTER_API_KEY`, else the Keychain item
  `kimi-openrouter`, else `ds-openrouter`. Give Kimi its own key: one turn at
  ~380K prompt tokens costs about USD 0.76 uncached, and on the shared
  `ds-openrouter` key a long session spends the limit dsh and the supervisor's
  OpenRouter backends depend on (it ran out on 2026-10-23). Add one with
  `security add-generic-password -a "$USER" -s kimi-openrouter -w`. It is in the
  session's environment as `ANTHROPIC_AUTH_TOKEN`, so the session's
  shell can read it (checked 2026-10-23). Use a key with a spending limit.
- Kimi has not yet been run through the bead-replay battery (bead zmp7). Its
  quality in this harness is not measured.

---

## Recipe: tune the session budget

If long tasks crash with `ECONNRESET`, the inner Qwen is overrunning its context
window. Cap it.

```jsonc
{
  "session_budget": {
    "max_context_tokens": 111000,   // chars/4 estimate; 0 = no cap
    "max_tool_calls": 0             // 0 = unlimited
  }
}
```

Or per call via `opts`, or via `/qwen-stack:budget set --max-context-tokens N
--max-tool-calls M`. Resolution priority: per-spawn `opts` → env → config →
`floor(0.85 × backend.ctx_size)` → hardcoded `111000`. Hitting a cap fires
`state="error"`, `error.code="context_exceeded"` with both counters in the
message. The `context_pressure` events at 50/75/90% are your cue to wind down
before that.

---

## Recipe: give a spawn its own tools and subagents (`mcpServers`, `agents`)

`qwen_spawn` / `qwen_oneshot` can hand the inner agent extra MCP servers and
subagent definitions for the life of that one spawn — no host-installed
extension. They are forwarded into the qwen-code agent via the SDK's
control-protocol `initialize`.

```jsonc
qwen_spawn({
  task: "Review the changed files and suggest fixes",
  opts: {
    backend: "glm-openrouter",
    mcpServers: {
      "lsp": { "command": "agent-lsp", "args": ["--stdio"] }   // stdio
      // or SSE:  { "url": "https://…/sse" }
      // or HTTP: { "httpUrl": "https://…", "headers": { … } }
    },
    agents: [{ name: "reviewer", description: "…", systemPrompt: "…", level: "session" }],
    allow_subagents: true
  }
})
```

Two invariants worth internalizing:

- **`agents[]` only work with `allow_subagents: true`.** Otherwise the `agent`
  tool is excluded, the definitions are dead config, and the supervisor warns
  `agents_without_allow_subagents`.
- **`mcpServers` is trusted input, not permission-gated.** A stdio server's
  `command` is spawned at SDK session init — *before* any tool call — so it is
  not governed by `write_authority` / permission mode. A read-only spawn with a
  stdio `mcpServers` entry is not actually read-only. Only pass servers you
  trust. The in-process `type: "sdk"` form is rejected at the tool boundary (it
  can't cross MCP); use stdio / SSE / HTTP.

`codeIntel: true` (next recipe) is the pre-packaged version of this for code
navigation.

---

## Recipe: give a coprocessor code intelligence (`codeIntel`)

A coprocessor doing cross-file coding work (rename a symbol, trace callers, fix a
type error) wastes turns grepping and reading whole files. Set one flag and it
gets a real language-server-backed symbol graph instead:

```jsonc
qwen_spawn({
  task: "Find every caller of chooseBackend and summarize how each uses the result",
  opts: {
    backend: "glm-openrouter",
    cwd: "/abs/path/to/repo",   // the tree agent-lsp indexes
    codeIntel: true
  }
})
```

`codeIntel: true` synthesizes three things into the spawn, server-side, before
the session starts — no per-call boilerplate:

1. an **agent-lsp** MCP server (stdio `uvx agent-lsp`) under the reserved key
   `agent-lsp`, scoped to a high-signal read-only navigation tool set
   (`start_lsp`, `list_symbols`, `find_symbol`, `find_references`, `find_callers`,
   `inspect_symbol`, `explore_symbol`, `go_to_definition`, `get_symbol_source`,
   `get_diagnostics`);
2. a **guidance block** appended to the system prompt explaining agent-lsp's
   output format (see below);
3. a **`max_tool_calls` default of 12** — applied only if you did not set one. A
   caller value always wins, including `0` (explicit "unbounded").

**The tool scope is enforced, not advisory.** agent-lsp advertises ~65 tools;
`includeTools` is applied at MCP discovery (the inner CLI never registers a tool
that is not on the list), so the model only ever sees the 10 above. This is a
hard scope, verified against the SDK and a live spawn (RDR-014 RF-4).

**Symbol-graph output, not `file:line`.** agent-lsp returns a *scored symbol
graph* — lines like `@NNN <kind> <name> SCORE lsp_resolved`, with resolved file
paths living on the graph nodes — not plain `file:line`. The injected guidance
tells the agent this and points it at the location-yielding tools
(`find_symbol` / `go_to_definition` / `get_symbol_source`) so it does not loop
trying to reformat graph output by hand. A full payload example is in
[`config/coprocessor-pool-codeintel.example.json`](../config/coprocessor-pool-codeintel.example.json).

**When to use it.** Enable for TypeScript / polyglot tasks that need cross-file
symbol navigation; leave it off for self-contained single-file edits or
non-coding work (it adds a process launch and 10 tools to the surface).
`max_tool_calls` 12 is a sane default; raise it for large refactors.

**Point `cwd` at the project root, not a polyglot monorepo root.** The language
server resolves the project from a build manifest (`package.json`/`tsconfig.json`,
`go.mod`, `Cargo.toml`, `pyproject.toml`, …). In a monorepo whose root holds *no*
manifest (the project lives in a subdirectory), set `cwd` to that subdirectory.
The injected guidance also tells the agent to call `start_lsp` first with
`root_dir` = the manifest directory and a `ready_timeout_seconds`, and — when
workspace-symbol search returns "No Project" (typescript-language-server does
this until a file in the project is open) — to open one file with `list_symbols`
before retrying `find_symbol`. A wrong root surfaces as the agent grepping
instead of using the LSP tools (RDR-014 follow-up, bead `14t`).

**Caller-wins.** If you pass your own `agent-lsp` entry in `opts.mcpServers`, the
supervisor keeps yours untouched, logs a `codeintel_lsp_key_present` WARN, and
suppresses the guidance (it describes agent-lsp's specific tools). The
`max_tool_calls` default still applies unless you set one — the WARN says so.

**Prerequisite (not installed for you).** `uvx` (from
[uv](https://docs.astral.sh/uv/)) and `agent-lsp` must be present on the
**coprocessor host** — the supervisor does not install them. Install with
`uvx agent-lsp` (or `pip install agent-lsp`); verify the language servers it can
reach with `agent-lsp doctor` (it auto-detects typescript-language-server,
clangd, gopls, jdtls, …). If `uvx`/agent-lsp is missing, the spawn does **not**
fail at the supervisor — the supervisor does not health-probe MCP servers. The
SDK surfaces the launch failure inside the session (the `agent-lsp` tools simply
never appear and the agent reports it cannot navigate); other backends and the
rest of the spawn are unaffected. Distinguish it from a routing/credential
failure by checking that the session started and only the `mcp__agent-lsp__*`
tools are absent.

**Security surface.** `codeIntel: true` launches `uvx agent-lsp` at SDK session
init — **before any tool call, regardless of `write_authority`** (stdio
`mcpServers` commands are not permission-gated; inherited RDR-013 trust model).
Treat it as trusted input; it is not sandboxed here.

### LSP lifecycle across spawns (TypeScript/Go vs Java)

TypeScript and Go share a warm cross-spawn reuse pattern via agent-lsp's
daemon-broker; Java (jdtls) does not.

**TypeScript/Go.** agent-lsp ships a persistent per-(root, language)
daemon-broker that survives supervisor session teardown. A second codeIntel
spawn on the same root gets warm symbol lookups with no additional
configuration. The broker self-reaps after ~30 minutes idle (Finding 1), so
resident brokers are self-bounding. tsserver is ~88 MB per root (Finding 2).
The supervisor never touches the agent-lsp process tree — the RDR-013 bright
line is unchanged — and killing brokers defeats the reuse. Cross-spawn reuse is
automatic for TS/Go; see [RDR-015](rdr/RDR-015-codeintel-agent-lsp-daemon-lifecycle.md).

**Java (jdtls).** There is no warm cross-spawn reuse. jdtls runs in-process
under each spawn's `uvx agent-lsp`, one shared instance across that spawn's
Java roots, and dies at teardown. It never registers in the daemon registry
(Finding 4). Every Java codeIntel spawn pays a cold `start_lsp` index.

**jdtls cold-start amortizer.** agent-lsp writes a persistent symbol cache at
`.agent-lsp/cache.db.gz` in the target repo (Finding 3). Run one codeIntel
spawn (or agent-lsp directly) against the repo so the cache is written, then
decide per repo whether to commit the file. Committing it is a per-repo
operator decision, not something this project does for you.

**Manual concurrency guidance for Java.** Concurrent codeIntel spawns with Java
roots each hold their own in-process jdtls, ~0.8–2 GB each (~2 GB plateau on a
large Maven repo), alive only for the spawn. The footprint is bounded
and self-cleaning but not capped. Bound the number K of concurrent Java
codeIntel spawns so that K × 2 GB fits in host headroom after the served model
(for example on a 128 GB Mac serving a ~42 GB model). No supervisor-side cap
exists yet; any such cap is deferred to a future decision record.

Observed on agent-lsp 0.15.0 / jdtls 1.57.0. Not contractual — re-measure on
upgrade.

---

## Recipe: use it from your own application

The stack is the supervisor; your app wires its dispatch through it. Two patterns
(the reference is the [nexus integration](integrations/qwen-dispatch-nexus.md)):

1. **Hot path — talk to llama-server directly.** For schema-bounded oneshots and
   large-context extraction, skip the supervisor and pool entirely: POST
   OpenAI-compat to the backend's `/v1` from your own HTTP client. Lowest latency;
   you give up pooling and KV-affinity, which a stateless oneshot does not need.
2. **Agentic path — call `qwen_dispatch`.** Opt-in **per session**: start
   Claude Code with `QWEN_DISPATCH_ENABLE=1` in the environment (and, to keep
   the provider session-local too, `QWEN_AGENT_PROVIDERS='[...]'`); the
   session's own supervisor inherits that env, other sessions see
   `dispatch_not_enabled`. The other way in is the
   [settings page](#recipe-opt-a-session-in-from-the-settings-page). For a one-shot agentic task that
   edits a repo, call the `qwen_dispatch` MCP operator with a `prompt` and either
   a caller-supplied `worktree` (absolute path) or a `repo` slug (the executor
   materializes a throwaway worktree), plus the `base_commit` to diff against. You
   get back a typed `Artifact[]` (`patch` / `value`) you fold into your own
   ledger. The agent has write authority in that worktree by default
   (`write_authority: false` for a read-only `value` run); a run whose writes
   were refused and whose patch is empty comes back `outcome: "error"`, not
   `completed`. The wire shape is published and conformance-tested — see
   [`docs/contracts/qwen-dispatch-operator-contract.md`](contracts/qwen-dispatch-operator-contract.md)
   and the [Architecture](ARCHITECTURE.md#the-dispatch-contract-stack).

> **If a client speaks raw MCP stdio:** the supervisor writes logs to **stderr**
> and keeps stdout clean for JSON-RPC frames. A client that rejects non-JSON on
> stdout (the strict Python MCP SDK does) needs a supervisor build that includes
> this — every published build does.

---

## Recipe: give one session its own extension loadout

`QWEN_DEFAULT_EXTENSIONS` on the launching shell is the per-session knob. The
supervisor inherits that shell's environment (the same mechanism
`QWEN_DISPATCH_ENABLE` uses), and `qwen_dispatch` passes no extension opts of its
own, so a dispatch spawn loads whatever that session's default resolves to:

```bash
QWEN_DISPATCH_ENABLE=1 \
  QWEN_AGENT_PROVIDERS='[{"id":"box","agentKind":"qwen-local","backend":"coder-box"}]' \
  QWEN_DEFAULT_EXTENSIONS='qwen-toolkit' \
  claude
```

It is an **exact set**, not an addition: a session naming only `qwen-toolkit`
gets that and nothing else, `nx` included. Names are validated against the
supervisor's installed-extensions cache, so an unknown name fails the spawn with
`spawn_error`; after installing or removing an extension mid-session, call
`qwen_reload_extensions`.

**Install it default-off.** An installed extension is enabled by default, so
installing one makes every session that sets nothing load it — including other
people's sessions on the same machine. To keep it available but off by default,
disable it for all paths after linking:

```jsonc
// ~/.qwen/extensions/extension-enablement.json
{ "qwen-toolkit": { "overrides": ["!/**"] } }
```

Entries there are cwd-scoped exceptions on a default-enabled extension: a plain
glob is an enable rule (redundant with the default), a `!`-prefixed glob
disables. `qwen extensions disable <name> --scope user` writes only
`!$HOME/*`, which leaves every directory outside your home dir still enabled —
write `!/**` yourself for a machine-wide default-off. `qwen extensions link`
writes the redundant enable rule on its own, and prompts for consent with no
`--consent` flag (`install` has one).

A session that names the extension explicitly still gets it: an explicit
extension list overrides the disable rule. Measured 2026-09-15 with qwen-toolkit
installed under `!/**` — a spawn with no extension opts did not see the toolkit's
coding contract, and a spawn naming it via `opts.extensions.only` did. Measured
again 2026-09-16 through the env var itself: a session launched with
`QWEN_DEFAULT_EXTENSIONS='qwen-toolkit'` and nothing else saw the contract with
no per-call opts, and its spawns had no `nx` tools (the exact-set rule above).
That is what lets a dogfood run record a real `toolkit=<version>` instead of
`none`.

---

## Recipe: opt a session in from the settings page

The launch-env route needs the variables set before `claude` starts. The
settings page does the same job from inside a running session. Type
`/qwen-stack:dispatch`, or ask the assistant to call `qwen_settings`; it opens a
page in your browser. There you can:

- turn `qwen_dispatch` on or off for this session, or leave it to the launch
  environment;
- tick the backends dispatch may run on (`pin_only` backends are labelled and
  selectable here). Each ticked text backend becomes a provider pinned to that backend (`{id: <backend>, agentKind: "qwen-local",
  backend: <backend>}`); with none ticked the providers come from
  `QWEN_AGENT_PROVIDERS` or `config.json` as before;
- choose the session's default extension loadout from the installed list, or
  leave the defaults. It replaces `QWEN_DEFAULT_EXTENSIONS` and the
  `default_extensions` config field for this session, and applies to every
  spawn that passes no `opts.extensions` of its own, not only dispatch;
- see live backend health and what the launch environment currently says.

What it is and is not:

- **Per session, in memory.** The settings live in this session's supervisor
  process. Nothing is written to `config.json` or any other file, other
  sessions are unaffected, and a supervisor restart (a new `claude`) resets them.
  The env vars behave exactly as before when the page has set nothing.
- **Human-operated.** `qwen_settings` is read-only: it returns the page URL and
  the current state and takes no argument that changes anything. The only write
  path is the page's own `POST`. The assistant is told to open the URL for you,
  not to fetch it.
- **Local only.** The page listens on `127.0.0.1` on an OS-assigned port, and
  every request needs the random token in the URL (a new one each time the
  supervisor starts); the page removes the token from the address bar once
  loaded, so a reload needs a fresh link from `qwen_settings`. Requests with another `Host` or a foreign `Origin` are
  refused. Anything on your machine that can read the URL and make HTTP
  requests, a model with a shell or browser tool included, can use it; the
  token keeps out other web pages and other local users' casual probes, not a
  process you have handed the URL to.
- **Same checks as before.** A page-chosen provider still has to pin a backend
  in the pool (`backend_unavailable` otherwise).

---

## Recipe: record a dispatched task (dogfood protocol)

The battery measures the toolkit on fixed tasks; this records how Qwen
dispatches do on real work, so the evidence does not evaporate.

1. **Label.** Any bead whose work was done by a Qwen dispatch (`qwen_dispatch`
   directly, or through the `qwen-relay` agent) gets the label:
   `bd label add <id> qwen-dogfood`. Slice the records with
   `bd list --label qwen-dogfood`.
2. **Outcome write-back.** At completion, the orchestrating Claude session (not
   Qwen, and not the relay) appends exactly one line with
   `bd note <id> "<line>"`, in this format:

   ```text
   qwen-dogfood: family=<debug|implement-tdd|docs-explain|other> outcome=<accepted-as-is|accepted-with-edits|rejected> toolkit=<version|none> backend=<backend id> wall=<minutes> turns=<n|?> wrong=<what went wrong>
   ```

   `wrong=` is the last field and runs to the end of the line. It is mandatory
   and must describe the edits or the failure when the outcome is
   `accepted-with-edits` or `rejected`; `wrong=none` is allowed only with
   `accepted-as-is`. An `accepted-with-edits` line that does not say what was
   edited is not a record. `turns` comes from the `qwen_dispatch` result; write
   `?` when the relay did not report it.
3. **Toolkit revision.** `toolkit=` is the `version` field of the qwen-toolkit
   manifest (`qwen-extension.json`) that the dispatch actually loaded, or
   `none`. Do not assume it from main: run `qwen extensions list` from the
   dispatch's worktree and check that `qwen-toolkit` is listed and enabled.
   `~/.qwen/extensions/extension-enablement.json` records enablement, but do not
   infer scope from it: measured 2026-09-15, an entry naming a single path prefix
   still reported the extension enabled from every directory tried. A link
   install loads whatever its linked checkout contains, so a link left pointing
   at the wrong checkout yields no toolkit at all, silently.
4. **Feedback loop.** When the same cause shows up in `wrong=` on two or more
   records, fix it in the toolkit's QWEN.md contract (or its agents). Any change
   to QWEN.md or the agents is a toolkit revision: bump `version` in
   `extensions/qwen-toolkit/qwen-extension.json` in the same commit, and re-run
   the battery (`extensions/qwen-toolkit/battery/`, see its README) before
   relying on the new revision. No silent contract edits.

This is deliberately manual; automate only once enough records exist to show
the manual step is the bottleneck.
## Recipe: manage extensions

Extensions are Qwen Code's tool-surface plugins — they live on the **supervisor
host** (wherever `npx qwen-agent-server` runs), not the inference backend. The
supervisor is a thin shell-out wrapper around the bundled `qwen extensions ...`
CLI (RDR-002 §Layer 1); five MCP tools cover the lifecycle, plus the read-only
`qwen_extensions` listing already covered above the fold.

**The gate: local ungated, remote refused by default.** A local filesystem path
always installs/updates. A git URL, an npm `@scope/name`, an `owner/repo`
shorthand, or a marketplace `url:name` source is refused with
`remote_install_gated` unless **`QWEN_ALLOW_REMOTE_INSTALL=1`** is set in the
*supervisor's own environment* — set it where the supervisor process launches
(same place as `OPENROUTER_API_KEY` or any other supervisor env var) and
restart it; there's no per-call override.

```jsonc
// Install from a local path — e.g. an extension you're developing in-repo.
// Ungated; no env var needed.
qwen_extension_install({ source: "/abs/path/to/my-extension" })
// → { argv, stdout, source: { type: "local", value: "/abs/path/to/my-extension" } }

// Install from git — refused unless the supervisor has QWEN_ALLOW_REMOTE_INSTALL=1.
qwen_extension_install({ source: "https://github.com/example/some-extension.git" })
// → { error: { code: "remote_install_gated", message: "... set QWEN_ALLOW_REMOTE_INSTALL=1 ..." } }

// Enable/disable take an explicit scope — the supervisor's own default is
// "user" for BOTH verbs (upstream's own default is asymmetric: enable with no
// --scope applies to ALL scopes, disable defaults to User). Only "user" and
// "workspace" are accepted; "system"/"systemdefaults" are rejected outright
// (upstream validates them but silently treats them as "user" — this wrapper
// won't let that happen invisibly).
qwen_extension_enable({ name: "serena" })                              // scope: "user" (default)
qwen_extension_enable({ name: "serena", scope: "workspace" })          // explicit
qwen_extension_disable({ name: "serena", scope: "workspace" })

// Remove — "remove" is the operator-facing verb; the tool performs the
// remove → uninstall translation to the upstream subcommand internally.
qwen_extension_remove({ name: "serena" })

// Update — omit `names` to update every installed extension. This is NEVER a
// raw `qwen extensions update --all`: the supervisor enumerates the installed
// set and updates each one individually, classifying it first via its
// .qwen-extension-install.json (fails closed — missing or unrecognized
// metadata refuses that one extension rather than guessing). The same remote
// gate applies per extension.
qwen_extension_update({})                       // every installed extension
qwen_extension_update({ names: ["serena"] })     // just this one
// → { items: [{ name: "serena", status: "updated", argv, stdout }] }
//   or [{ name: "serena", status: "refused", reason: "..." }]
//   or [{ name: "serena", status: "failed", reason: "..." }]
```

**Reload relationship: automatic, not manual.** `install` / `remove` / `enable`
/ `disable` / `update` each reload the supervisor's installed-extensions cache
themselves on success — a just-installed extension is immediately valid in
`opts.extensions.only`/`enable` on the very next `qwen_spawn`. **Do not call
`qwen_reload_extensions` after any of these; there's nothing left for it to
do.** That tool still exists for the one case none of the five cover: the
operator hand-edited `~/.qwen/extensions/extension-enablement.json` outside
any supervisor tool.

The `/qwen-stack:extensions` skill wraps all of this with table/key-value
rendering and the same error-code handling — use it from the CLI; call the
tools directly from your own application.

---

## Recipe: the inkling-mac slot (off by default)

`scripts/ops/keepalive-mac.sh` can hold a fourth Mac server next to vision-mac,
reason-mac and coder-mac: `inkling-mac` on `:8086`, Inkling-2-Mini Q4_K_M served
by the self-built phlegethon engine (`phlegethon serve-openai`, RDR-017). It is **off
by default**: with `INKLING_ENABLED` unset or `0` the keepalive never probes
`:8086`, never looks for an engine process and never reaps one. Nothing about
it changes the other slots.

Turn it on only when all of these hold:

1. `models/MANIFEST.json` has a verified `phlegethon@<commit12>` entry (from
   `provenance.py add-source-build`), and the binary sits at its install path,
   `~/.qwen-coprocessor-stack/runtimes/phlegethon-<binsha12>/phlegethon` (the first 12
   hex of the binary's own sha256, not the commit).
2. `INKLING_MANIFEST_ID` in the plist's `EnvironmentVariables` names that entry.
   The default, `phlegethon@unset`, matches nothing: an enabled slot with no entry
   logs `REFUSING to launch inkling-mac` once and spawns nothing.
3. `INKLING_ENABLED=1` is set in the same dictionary, and the keepalive is
   reloaded through `launchctl` (never by running the script by hand: it reaps
   MLX servers at start).

**New binary path: grant Full Disk Access first.** Every new
`runtimes/phlegethon-<binsha12>/phlegethon` is a new unsigned binary to macOS, and
launchd cannot start it against `/Volumes/SanHell` until it has Full Disk Access
(System Settings > Privacy & Security > Full Disk Access, add the binary). Do
this before the keepalive's first spawn of the new path, that is before the
reload that points `INKLING_MANIFEST_ID` at it. Without it the engine hangs
silently before it opens the GGUF (47 min on 2026-11-29; about 20 min on
`erisinky-aacedf738229`, before the rename), and vision-mac, which reads the same volume, stalls
behind it. The keepalive now catches this: if the engine has not opened the
GGUF, and is not listening, `INKLING_FIRST_OPEN_S` seconds (default 90; 0
disables the check) after a spawn, it kills that one pid, logs
`ALERT inkling-mac: pid N (<binary>) has not opened <GGUF> ... a macOS TCC
block` naming the binary, posts a macOS notification (`QWEN_KEEPALIVE_NOTIFY=0`
mutes it) and refuses that path with `REFUSING to launch inkling-mac` for an
hour. A different path is spawned at once; the same path is tried once more
after the hour. **After granting Full Disk Access, `touch` then `rm`
`~/.qwen-coprocessor-stack/inkling-mac.off` (leave a tick, about 20 s, between
the two), or wait the hour:** removing the off-file lifts the block, logs
`the TCC block on <binary> is lifted`, and the next tick spawns that path again. An engine that is reading the model is never touched: the
existing 900 s load budget still applies to it.

What the slot does:

- **Gate before every spawn.** The binary is hashed against the manifest
  (`check-path --verify-sha256`, so a same-size changed byte is refused), the GGUF
  is checked by manifested size only (never hashed at spawn), and both must pass.
  A missing file, a wrong size, a changed byte or an unknown id logs `REFUSING`
  and leaves the slot down. `QWEN_PROVENANCE_ENFORCE=0` logs `PROVENANCE BYPASS`
  and launches anyway, but not when there is no binary or GGUF to run, or the
  binary is outside a `phlegethon-<hex>/` directory under `~/.qwen-coprocessor-stack/runtimes`
  (the pattern could not see it).
  If the manifest cannot be read, the install path cannot be derived, so the
  bypass launches nothing unless `INKLING_BIN` is set too.
- **One engine at a time.** While any other `phlegethon` engine process runs (a CLI
  run, a bench out of a build tree) the slot refuses with `REFUSING ... another
  phlegethon engine is running (pid N)`.
- **Reap and adopt by one pattern.** The slot's processes are found by
  `.*/phlegethon-[0-9a-f]+/phlegethon serve-openai .*--port 8086( |$)`: any install
  directory, port 8086 only. A server that outlived the previous keepalive is
  adopted, serving or still loading (`/health` 200 or 503), when the pattern
  recognises its process **and the adopt gate passes**. The command line is read
  the way the engine reads it (`-m` and `--model` are aliases and the last one
  wins, so the gate counts them together) and must be: the manifested binary as
  `argv0` (by real path), the `serve-openai` subcommand, exactly one model flag
  whose value is the manifested GGUF path, exactly one `--port 8086`, `--host`
  absent (the engine's default is 127.0.0.1) or exactly `--host 127.0.0.1`, and
  `-c`/`--ctx` and `--effort` with values; nothing else (`-m=PATH`, a positional
  argument, another flag, a path with a space are all refused). The binary on
  disk is then hashed and the GGUF size-checked as at spawn, and the binary must
  not have changed after the process started (its change time, `stat -f %c`,
  against `ps -o lstart=`; ctime, not mtime, because `cp -p` and `rsync -t`
  restore the mtime and nothing can set the ctime; a start time or change time
  that cannot be read refuses). A server that fails the gate is not adopted, and the gate
  and the tick's normal path never kill it (the off-file below is the one
  exception). The keepalive logs `ALERT inkling-mac adopt gate: <reason>`, retries after 60 s and then every
  300 s, repeats the alert for the same cause hourly, and does nothing else about
  that server: no duplicate pruning, no probe-failure reap, no respawn, so no
  second engine. A passing pid is re-gated hourly and a new pid at once. Fix the
  cause (or stop the server yourself) and the next retry logs `adopt gate now
  passes`. The off-file is the exception to "never killed": with
  `~/.qwen-coprocessor-stack/inkling-mac.off` present the tick stops any server
  `INKLING_PAT` matches, a refused one included, because that is an operator
  stop. The hash is of the file at the install path; the change-time check is what catches
  a server started from a binary that was replaced afterwards. With `QWEN_PROVENANCE_ENFORCE=0` a
  failed gate logs `PROVENANCE BYPASS` and the server is managed anyway. A
  shutdown reaps the slot's server, but not one the gate refused.
  **After `INKLING_MANIFEST_ID` changes** (a new binary, a new install directory),
  the old server's `argv0` is no longer the manifested binary, so the gate refuses
  it and it is not replaced: the tick leaves it alone. To swap in the new binary,
  `touch ~/.qwen-coprocessor-stack/inkling-mac.off`, wait one tick (the old server
  is stopped), `rm` the file, and the slot respawns from the new entry.
- **A foreign listener.** A process on :8086 that `INKLING_PAT` does not match (a
  hand-run build-tree engine, any other server) is outside what the keepalive
  launches or adopts. It is not gated, not reported up, not signalled, and no
  engine is started beside it. The keepalive logs `ALERT inkling-mac: foreign
  listener on :8086 (pid N, <argv0>) is not gated` at start, again for a new pid,
  and then hourly while it stays.
- **Memory floor.** A respawn is deferred, with a log line, while reclaimable
  RAM is under `INKLING_MIN_FREE_GB` (default 27: 16.3 weights, 4 parked-context
  cap, 1.6 prefill scratch, 4 KV at 128K, 0.5 checkpoints).
- **Not beside coder-mac.** The two are mutually exclusive (bead mnz4). With
  coder-mac loaded next to inkling the Mac read 49 GB reclaimable while swap was
  24.3 of 25.6 GB (RDR-017 G2f), so the memory floor above cannot be what keeps
  them apart. The rules, each logging one `REFUSING` line per state change, and
  neither server is ever stopped by the other's rule:
  1. coder-mac's server is running (or loading, or something listens on `:8085`):
     inkling-mac is never spawned or adopted, and a tick that finds both servers up
     leaves both alone (`REFUSING to run inkling-mac`; stop one with its off file).
  2. an inkling-mac server is running: coder-mac is never started
     (`REFUSING to launch coder-mac — inkling-mac is serving`).
  3. neither is running: a new inkling-mac is refused while coder-mac's slot is
     enabled and `~/.qwen-coprocessor-stack/coder-mac.off` is absent, because coder-mac
     starts on its own tick and takes the memory. It may start when the slot is
     disabled or `coder-mac.off` exists.
  4. an inkling-mac server that is already running stays managed when coder-mac's
     slot is enabled but its server is down (for example the off file was removed
     while inkling served): a wedged one is restarted in place. If it crashes
     instead, rule 3 refuses a new one and **coder-mac starts on the next tick**,
     taking the memory.
  So to run inkling-mac: `touch coder-mac.off`, wait one tick for coder-mac to stop,
  then take `inkling-mac.off` away. To go back: `touch inkling-mac.off`, wait a tick,
  then `rm coder-mac.off`. Adopting a running inkling-mac server at keepalive start
  is refused only under rule 1. `QWEN_PROVENANCE_ENFORCE=0` does not lift any of it.
  With the inkling slot disabled none of this runs and coder-mac is unaffected.
  The repeated "deferring respawn (memory backstop)" line is now logged once per
  streak of deferrals, so a slot held down by this rule no longer fills the log.
- **Ready** means `/health` answers, and, until the first success after a spawn,
  a one-token completion too.
- **Off switch.** `touch ~/.qwen-coprocessor-stack/inkling-mac.off` stops it
  within one tick and holds it down; `rm` starts it again.

Settings: `INKLING_ENABLED` (0), `INKLING_MANIFEST_ID`, `INKLING_EFFORT` (0.9),
`INKLING_MIN_FREE_GB` (27), `INKLING_BIN` (the install path of the manifest
entry, which `provenance.py install-path` prints; an override must still sit in an
`phlegethon-<hex>/` directory under `~/.qwen-coprocessor-stack/runtimes`),
`PROV_MANIFEST` (the manifest the gate reads, default `models/MANIFEST.json`) and
`QWEN_PROV_PY_TIMEOUT` (seconds per gate call, default 20; 0 or a non-number
means 20). When `PROV_MANIFEST`, `INKLING_MANIFEST_ID` or `INKLING_BIN` is set,
the keepalive logs one `override:` line for each at start, because each replaces
an input of the gate. The server
log is `~/.qwen-coprocessor-stack/logs/inkling-mac.log`. The backend entry for
`config.json` is `config/coprocessor-pool-inkling-mac.example.json` (below).

### Backend entry, pinning and pooling

The example entry has `id: inkling-mac`, `url: http://localhost:8086/v1`, tier
`remote`, capacity `heavy`, `ctx_size: 131072`, modality `text`, `no_schema`,
`no_tokenize` and **`pin_only: true`**. `pin_only` keeps it out of every
automatic selection, and it has no `roles`, so a role does not select it
either. It is reached only by `opts.backend: "inkling-mac"` (or a dispatch
provider that pins it). `expected_build` must contain the commit12 of the
manifested build (`phlegethon-<commit12>`; the example holds a placeholder, and the P3 build was `erisinky-9792189fa312`, from before the repo was renamed); change it in the
live `~/.qwen-coprocessor-stack/config.json` whenever `INKLING_MANIFEST_ID`
changes, or the health probe reports the backend unhealthy.

The slot is Inkling 2 Mini on the `Hellblazer/phlegethon` fork (renamed from
`Hellblazer/erisinky`), one engine at a time, on the laptop only (not hellmini).
The P3 build is the published manifest entry `erisinky@9792189fa312` (built before the
rename); new builds are `phlegethon@<commit12>` entries, and the plist's
`INKLING_MANIFEST_ID` names the one to serve. The keepalive serves only the
`phlegethon-<binsha12>/phlegethon` install form.

### Turning it on and off

- Off-file: `touch ~/.qwen-coprocessor-stack/inkling-mac.off` stops the slot
  within one tick and holds it down; `rm` serves it again. This is the normal
  switch. Keep `coder-mac.off` in place while measuring (the slots share
  546 GB/s and memory).
- Plist: `INKLING_ENABLED`, `INKLING_MANIFEST_ID` and `INKLING_EFFORT` live in the
  keepalive LaunchAgent's `EnvironmentVariables`. `INKLING_EFFORT` becomes
  the engine's `--effort` at spawn (`0.9` is the script default; `0.1` was P3
  arm B). Changing any of the three means a reload, which restarts every
  keepalive child.
- A reload (`launchctl bootout` then `bootstrap`) restarts vision-mac, embed and
  rerank as well as inkling-mac (embed and rerank were back in 15 s). A
  `bootstrap` right after `bootout` can fail with rc 5; retry after a few
  seconds.
- Full Disk Access: a new, unsigned binary needs a macOS grant before its first
  launchd spawn, and a missing grant shows no error. On 2026-11-29 the first
  reload hung for 47 minutes: the engine never opened the GGUF on
  `/Volumes/SanHell` and the gate's interpreter lookup timed out, until access
  was granted. It recurred on 2026-11-29 for the P3 binary
  `runtimes/erisinky-aacedf738229/inkling` (the pre-rename path): the first spawn stalled about 20
  minutes and vision-mac stalled with it, until a grant cleared it (bead gj36.4.4
  note). Observed: both new install directories stalled at their first spawn
  until a grant was made. Whether the grant attaches to the path, the hash or
  the job was not separated, so grant Full Disk Access to each new
  `runtimes/phlegethon-<binsha12>/phlegethon` path before the first spawn. While the engine is blocked, other
  keepalive children that read the same volume stall too (vision-mac sat
  at 0% CPU and was respawned every 900 s).

### P3 results and the pooling decision (RDR-017)

Battery (`extensions/qwen-toolkit/battery/run_battery.py`, 3 tasks x 3 repeats,
serial, coder-mac off, `max_output_tokens` 16,384, the runner pins
`inkling-mac`), build `erisinky@9792189fa312`, Q4_K_M GGUF, M4 fallback prefill
path, with the pinned shared head:

| Arm | `--effort` | Pass | Median wall |
|-----|-----------|------|-------------|
| A | 0.9 | 9/9 | 53.1 s |
| B | 0.1 | 9/9 | 31.57 s |

B is the counting arm (the faster passing arm, bead z33i). G3a and G3b are met
(31.57 s against 134 s) and G3c is triggered (at or under 67 s). The median is
a cheap-task statistic: the three `001-interval-debug` dispatches are the
slowest in both arms and never touch it, and the pinned head saves about 10 s
per dispatch. Results are in
`extensions/qwen-toolkit/battery/results/run-inkling-mac-arm-{A,B}-2026-11-29*.json`
(with `.metrics.json`); the critique (T2
`qwen-coprocessor-stack/critique-41f08ee-qwen-coprocessor-stack-gj36.4.6-2026-11-29`)
found the gate call stands.

SWE-bench Verified gold-clean 25 (bead gj36.4.8, mini-swe-agent, network off),
served config Q4_K_M at effort 0.1 on the fallback prefill path: 15/25
resolved, the same count as `gajx` (15/25), in 3.36 h against 16.2 h, with one
context overflow (sphinx-9229). One run per arm; runtime, quant, effort and
prefix cache all differ from `gajx`, so the difference is not attributable.

Pooling (Sam, 2026-11-29, "keep it off, close 4.7"): not pooled. His reason,
recorded on bead gj36.4.7 on 2026-11-30, is coexistence with coder-mac (the two
are mutually exclusive, see above). inkling-mac
stays `pin_only` and was turned off after P3 with `inkling-mac.off`;
`INKLING_EFFORT` is reset to 0.9 in the plist. To use it, `rm` the off-file and
pin `opts.backend`; to measure at 0.1 again, set `INKLING_EFFORT=0.1` and
reload.

Tests (offline, no server started): `bash scripts/ops/tests/test-keepalive-mac-inkling.sh`.

---

## Troubleshooting

Start with `/qwen-stack:status` — it shows process state, build freshness,
per-backend health, and env overrides in one shot. The error codes are
self-describing; these are the few cases where the cause isn't obvious from the
message:

- **A session went `idle` and seems hung.** It isn't stuck — the model asked a
  clarifying question (as plain text; the inner Qwen has no question tool). Read
  the last assistant message and reply with `qwen_send`.
- **`ECONNRESET` mid-task.** The context overran and crashed the backend before
  the budget abort fired. Lower `max_context_tokens` so the clean
  `context_exceeded` abort wins, and make sure the backend declares `ctx_size`.
- **A config edit did nothing.** Either an env var is overriding the file
  (`/qwen-stack:status` flags this), or you're looking at an in-flight session —
  edits only apply to new spawns.
- **`codeIntel: true` but the agent can't navigate / no `mcp__agent-lsp__*`
  tools.** `uvx` or `agent-lsp` is missing on the coprocessor host. The spawn
  itself starts fine (the supervisor does not health-probe MCP servers); only the
  agent-lsp tools are absent. Install on that host (`uvx agent-lsp`) and verify
  with `agent-lsp doctor`. Confirm the session started and the backend is healthy
  to rule out a routing/credential issue — those fail the spawn, this does not.
