# Architecture

This document describes how the qwen-coprocessor-stack is built. It gives the
overview and points to the detail. The design records in [`docs/rdr/`](rdr/)
explain why each choice was made. The source in
[`mcp-bridges/qwen-agent-server/src/`](../mcp-bridges/qwen-agent-server/src/)
is the final reference. When this document and the code disagree, the code is
right and this document needs a fix.

For task recipes, see the [User Guide](USER_GUIDE.md). For build, test, and
operations, see the [Development guide](DEVELOPMENT.md).

---

## Terms used in this document

| Term | Meaning in this repository |
|------|----------------------------|
| Claude Code session | One run of the Claude Code process. |
| Supervisor | The Node.js MCP server in `mcp-bridges/qwen-agent-server/`. Claude Code starts it. |
| Backend | One inference server that the supervisor can call. Each has an id, such as `coder-box`. Backends are declared in `~/.qwen-coprocessor-stack/config.json`. |
| Pool | The set of backends that the router chooses from. |
| Router | The code in `backends.ts` that picks one backend for a request. |
| Qwen session | One multi-turn task started by `qwen_spawn`. The supervisor keeps qwen sessions in memory, up to a cap. |
| Dispatch | One agentic task that runs in a git worktree. `qwen_dispatch` starts it. |
| Manifest | `models/MANIFEST.json`. It records each model and runtime file, where it came from, and its hash. |
| Keepalive | A script that starts a server, watches it, and restarts it when it fails. There are two: `keepalive-mac.sh` and `keepalive-coprocessor.sh`. |
| Slot | One server that `keepalive-mac.sh` holds on a fixed port. |
| Check-path | A `provenance.py check-path` call. The keepalive runs it before it starts a server. |
| Adopt | The keepalive takes over a server that is already running. It does not start a new one. |
| State file | `C:\claude-coordination\qwen-server-state.json` on the box. The box keepalive writes it on every launch. |
| Pin | A request names one backend by id (`opts.backend`). The router does not choose. |

---

## Overview: what the system is

```mermaid
flowchart LR
  CC["Claude Code<br/>(unmodified)"]
  SUP["Supervisor<br/>qwen-agent-server (Node, MCP)"]
  BOX["coder-box<br/>llama.cpp Vulkan, box :1235"]
  MAC["vision-mac, embed-local,<br/>rerank-local, coder-mac<br/>(Mac, :8081 to :8086)"]
  REM["Remote OpenAI-compatible APIs<br/>(for example OpenRouter)"]

  CC -->|"MCP stdio, qwen_* tools"| SUP
  SUP --> BOX
  SUP --> MAC
  SUP --> REM
```

Claude Code runs as usual. It gains a set of `qwen_*` tools. When Claude calls
one of them, the supervisor sends the work to a backend. The supervisor also
manages the state around that work. It tracks which backend each qwen session
uses, how long a qwen session lives, how much context it has used, and when to
stop a run that has gone too far.

The use case is delegation. Claude stays in charge of the task. Local Qwen
models handle work that is high in volume or sensitive to cost. Examples are
bulk extraction, schema-bound synthesis, OCR, and long coding runs.

Users install the supervisor as a plugin. The plugin runs the published npm
package `qwen-agent-server` through `npx`. Users do not need to build it.

---

## What the supervisor adds

A thin proxy would only forward requests. The supervisor does four more things.
Each one is covered by a design record.

1. **Qwen sessions with fixed backend affinity.** A `qwen_spawn` call creates
   a qwen session. The qwen session stays on the same backend for its whole
   life. The backend's prefix cache therefore stays warm from one turn to the
   next. The supervisor ends idle qwen sessions and removes the least recently
   used ones when the cap is reached.
   ([RDR-001](rdr/RDR-001-qwen-coprocessor-mcp-server.md))
2. **Routing from one config file.** The pool is declared as data. It can mix
   a chat model, an embedder, a reranker, and a remote API. Routing filters
   by modality, tier, capacity, and health. Then it balances the load. To add
   a backend, edit the JSON. The supervisor applies the change before the next
   new qwen session or direct call.
3. **A typed contract for dispatch.** A dispatch returns an `Artifact[]` list.
   The TypeScript and Python conformance suites both check the same golden
   fixture. A downstream orchestrator, such as
   [nexus](https://github.com/Hellblazer/nexus), can build against that shape.
   ([RDR-007](rdr/RDR-007-unified-agent-dispatch-contract.md) to
   [RDR-011](rdr/RDR-011-entity-tier-producer-contract.md))
4. **Tools for one spawn.** A `qwen_spawn` or `qwen_oneshot` call can carry
   its own MCP servers and subagent definitions (`opts.mcpServers` and
   `opts.agents`). They apply to that one spawn only. Nothing has to be
   installed on the host. `codeIntel: true` is a packaged case of this. It is
   described in [codeIntel](#who-owns-the-language-server-under-codeintel) below.
   ([RDR-013](rdr/RDR-013-per-spawn-mcp-forwarding.md),
   [RDR-014](rdr/RDR-014-agent-lsp-codeintel-optin.md))

The evaluation harness is a separate tool. It measures the supervisor path.
See [How the evaluation harness compares three arms](#how-the-evaluation-harness-compares-three-arms).

---

## Component map: every file in src/

The supervisor is one Node.js process. It has four groups of code, plus shared
modules. The diagram shows the groups. The table after it lists every file in
`src/`.

```mermaid
flowchart TB
  CC["Claude Code"] -->|"MCP stdio"| SRV["server.ts<br/>21 qwen_* tools"]
  SRV --> POOLG["Pooled qwen sessions<br/>pool.ts, session.ts,<br/>serialize.ts, threads.ts"]
  SRV --> DIRECT["Direct calls<br/>chat.ts, vision.ts, embed.ts,<br/>rerank.ts, tokenize.ts, openai-compat.ts"]
  SRV --> DISP["Dispatch<br/>dispatch-tool.ts, dispatch.ts,<br/>dispatch-registry.ts, worktree.ts"]
  SRV --> OPS["Operate<br/>extensions.ts, settings-page.ts,<br/>session-settings.ts, shutdown.ts"]
  POOLG --> ROUTE["Router<br/>backends.ts, pin-only.ts"]
  DIRECT --> ROUTE
  POOLG --> PERM["permissions.ts"]
  ROUTE -->|HTTP| BK["Backends"]
```

| File | Role |
|------|------|
| `backends.ts` | Backend pool, the router (`chooseBackend` and two other selectors), the health probe, and the config reader. |
| `chat.ts` | The direct path for `qwen_chat`. |
| `dispatch-registry.ts` | A map from dispatcher kind to dispatch code. This is the plugin seam from RDR-008. |
| `dispatch-tool.ts` | The `qwen_dispatch` tool. It checks input, picks a dispatcher, and returns the artifacts. |
| `dispatch.ts` | The agentic dispatch interface and run logic (RDR-007). |
| `embed.ts` | The direct path for `qwen_embed`. |
| `extensions.ts` | Per-spawn extension loadout helpers (RDR-002) and the extension tools. Remote installs are gated. |
| `log.ts` | The shared structured logger factory. |
| `openai-compat.ts` | Shared request code for OpenAI-compatible endpoints. |
| `permissions.ts` | The permission callback given to the SDK (`makeCanUseTool`). |
| `pin-only.ts` | Error text for backends marked `pin_only`. It is kept apart from `backends.ts` so other modules can import it. |
| `pool.ts` | The qwen session pool. It enforces the cap (`QWEN_SUPERVISOR_MAX_SESSIONS`, default 3). At the cap it removes a complete or error qwen session first. If there is none, it evicts the qwen session that was polled least recently, even if that session is running. It also ends idle qwen sessions (`QWEN_SUPERVISOR_IDLE_TTL_MS`, default 30 minutes). |
| `rerank.ts` | The direct path for `qwen_rerank`. |
| `serialize.ts` | A queue that runs tasks one at a time for each key. |
| `server.ts` | The MCP entry point. It registers the tools. |
| `session-settings.ts` | Settings for each qwen session, from the settings page. |
| `session.ts` | One qwen session. It is a state machine that wraps one SDK query. |
| `settings-page.ts` | A local settings page for a person to use. It is served on the loopback address. |
| `shutdown.ts` | Graceful shutdown of the MCP server. |
| `threads.ts` | In-memory threads for the one-shot tools, so a follow-up can continue an earlier call. |
| `tokenize.ts` | The direct path for `qwen_tokenize`. |
| `types.ts` | Shared types: the `Backend` fields, `SpawnOpts`, `SessionState`, and the `Artifact` union. |
| `version.ts` | The one place that holds the version string. It is reported on the wire. |
| `vision.ts` | The direct path for `qwen_oneshot_vision`. |
| `worktree.ts` | The worktree strategy for dispatch. It decides who owns each worktree. |

The tool surface has 21 `qwen_*` tools. They fall into five groups:

| Group | Tools |
|-------|-------|
| Pooled qwen sessions | `qwen_spawn`, `qwen_poll`, `qwen_send`, `qwen_stop`, `qwen_sessions`, `qwen_oneshot` |
| Direct calls | `qwen_oneshot_vision`, `qwen_chat`, `qwen_embed`, `qwen_rerank`, `qwen_tokenize` |
| Dispatch | `qwen_dispatch` |
| Operate | `qwen_backends`, `qwen_extensions`, `qwen_reload_extensions`, `qwen_settings` |
| Extension management | `qwen_extension_install`, `qwen_extension_remove`, `qwen_extension_enable`, `qwen_extension_disable`, `qwen_extension_update` |

---

## How a qwen session moves between states

A pooled qwen session is driven by four tools. `qwen_spawn` starts it.
`qwen_poll` reads its state. `qwen_send` adds a turn. `qwen_stop` ends it. The
supervisor does not wait for the model. `qwen_spawn` returns a `task_id` at
once. The model runs in the background, and the caller polls for the result.

```mermaid
stateDiagram-v2
  [*] --> running: qwen_spawn
  running --> idle: turn finishes,<br/>awaiting input
  running --> error: backend fault or<br/>budget exceeded
  idle --> running: qwen_send (next turn)
  running --> complete: qwen_stop
  idle --> complete: qwen_stop
  error --> [*]: qwen_stop (state stays error)
  complete --> [*]
```

The four states are `running`, `idle`, `complete`, and `error`. They are the
values of `SessionState` in `types.ts`.

- **Turn done.** When a turn finishes, the qwen session becomes `idle`. Its
  result and its last assistant message are then set. A caller polls until the
  state is `idle` or `error`.
- **Complete.** `complete` follows `qwen_stop`. The supervisor does not set it
  when a turn ends.
- **Error.** `error` means a backend fault or a budget limit. `qwen_stop` does
  not change an `error` state to `complete`.
- **One-shot calls.** `qwen_oneshot` waits for `idle`, then stops the qwen
  session.

The inner model cannot ask a question through the usual tool. The supervisor
removes `ask_user_question` from its tool list. A question therefore appears
as plain text in the reply. The caller answers it with `qwen_send`. See
[RDR-001 §Q1](rdr/RDR-001-qwen-coprocessor-mcp-server.md).

**Multi-turn input.** Each qwen session has one `streamInput` generator.
`qwen_send` puts a message in a queue and wakes the generator. Messages wait in
the queue. A wake-up is only a signal, so two quick sends do not merge into one
turn.

**Backend affinity.** A qwen session stays on the backend it got at spawn. This
keeps the prefix cache warm across turns. If the qwen session moved to another
server, the cache would start cold on every turn.

### How the qwen session budget stops a run

The inner model does not compact its context during a run. A long run can add
tool results until the context is full. The HTTP layer then fails with
`ECONNRESET`. The budget stops the run before that happens.

```mermaid
flowchart LR
  A["accumulate tool_result<br/>(chars / 4 estimate)"] --> P50{"at least 50%?"}
  P50 -->|yes, once| W["context_pressure: warn"]
  P50 --> P75{"at least 75%?"}
  P75 -->|yes, once| H["context_pressure: high"]
  P75 --> P90{"at least 90%?"}
  P90 -->|yes, once| C["context_pressure: critical"]
  P90 --> P100{"at least 100%?"}
  P100 -->|yes| ERR["state=error<br/>code=context_exceeded"]
```

There are two limits per qwen session. `max_context_tokens` defaults to
`111000`. If the chosen backend declares a context size, the default is
`floor(0.85 × ctx_size)`. `max_tool_calls` defaults to `0`, which means no
limit. Each `qwen_poll` returns a live `budget` counter. A caller can slow down
between thresholds. Each pressure event fires once. A caller that only reads
events still gets the early warning.
([RDR-002 §Session budget](rdr/RDR-002-extension-management.md))

---

## How the router picks a backend

`chooseBackend` in `backends.ts` is a fixed sequence of filters. Each step
narrows the list of candidates. The last step picks one backend. The steps run
in this order.

```mermaid
flowchart TD
  REQ["Request for a backend"] --> PIN{"opts.backend set?"}
  PIN -->|yes| RET["Return the named backend.<br/>No other step runs."]
  PIN -->|no| CF["Chat pool filter<br/>drop vision_only, no_agentic, pin_only;<br/>keep modality text or multimodal"]
  CF --> TIER["Tier filter (opts.tier)<br/>no match: keep the whole chat pool"]
  TIER --> CAP["Capacity filter (fast or heavy)<br/>no match: keep all tier candidates"]
  CAP --> SPINE["Shared step: kind exclusions,<br/>health (drop only explicit false),<br/>weighted round-robin"]
  SPINE -->|"one chosen"| OUT["Backend chosen"]
  SPINE -->|"no healthy candidate"| LOC["Same spine over the chat pool,<br/>tier local only"]
  LOC --> OUT
```

The steps for `chooseBackend`, in order:

1. **Pin.** If `opts.backend` is set, the router returns that backend. No
   other filter runs. A pin can reach any backend, including a `pin_only` one.
2. **Chat pool filter.** The router drops these backends:
   - `vision_only` multimodal backends. These serve only `qwen_oneshot_vision`.
   - `no_agentic` backends. These are not used by `qwen_spawn` or `qwen_oneshot`.
   - `pin_only` backends. Only a pin, a provider pin, or an explicit role can reach them.

   The router then keeps backends whose modality is `text` or `multimodal`. An
   unset modality counts as `text`.
3. **Tier.** If `opts.tier` is set, the router keeps the backends with that
   tier. If none match, it keeps the whole chat pool.
4. **Capacity.** The router uses `opts.capacity` if set. Otherwise it
   classifies the prompt. A prompt is `heavy` when its estimated token count
   is at least `ROUTER_HEAVY_THRESHOLD_TOKENS` (default 2000). A prompt is also
   `heavy` when it contains a word from `ROUTER_HEAVY_KEYWORDS` (default
   `prove,derive,architect,design`). Any other prompt is `fast`. The router
   keeps the backends with that capacity. If no candidate has that capacity,
   the router keeps every candidate from the tier step. A capacity mismatch
   does not fail the request.
5. **Shared step.** The step runs three checks in this order:
   - Kind exclusions. A backend that sets `no_schema` is dropped for requests
     that carry a JSON schema. No other kind exclusion is set in the current
     code.
   - Health. A backend is dropped only when its health probe returned an
     explicit `false`. An unprobed backend counts as healthy. See
     [Health probe and expected build](#health-probe-and-expected-build).
   - Weighted round-robin across the survivors. A `weight` of zero or less is
     set to 1.
6. **Local fallback.** If the shared step finds no healthy candidate, the
   router runs the same step again. This time the candidates are the chat-pool
   backends with tier `local`. The fallback runs only in that case.

### Health probe and expected build

The probe checks `/health` at the host root. If that fails, it checks
`/v1/models`. Each URL has a 2 second timeout. When a backend sets
`expected_build`, the probe also reads `/props` from llama-server. The
`build_info` field must contain the expected string. If it does not, the
backend is marked unhealthy. This stops a different llama-server build on the
same port from receiving traffic. The router logs one warning for each
mismatch episode. Without `expected_build`, the probe does not call `/props`.

Results are kept for 30 seconds.

- A backend with no cached result is probed inline before the router chooses.
  A probe that times out counts as unhealthy. That result is kept for 30
  seconds.
- A stale result, older than 30 seconds, is returned at once. A background
  refresh then starts.
- A null result is stored only when the probe throws. Null counts as healthy.

### The other two selectors

The chat pool is not the only selector. Three selectors exist. Each one serves
a different set of tools.

| Selector | Used by | Pin handling | Filter before choice | Excludes `pin_only`? |
|----------|---------|--------------|----------------------|----------------------|
| `chooseBackend` (above) | `qwen_spawn`, `qwen_oneshot`, and the pooled path | `opts.backend` returns at once | tier, then capacity, after the chat pool filter | Yes |
| `chooseBackendByModality` | `qwen_embed` (`embedding`), `qwen_rerank` (`rerank`), `qwen_tokenize` (`text`), `qwen_oneshot_vision` (`multimodal`), and `qwen_chat` | A pinned id returns at once. The caller checks the modality. | modality only; no tier or capacity | Yes. Only a pin reaches it. |
| `chooseBackendByRole` | `qwen_chat` when `opts.role` is set | A pinned id returns at once | `roles` contains the role. It does not check modality. | No. A `pin_only` backend is reachable when its own `roles` list names the role. |

Notes on these selectors:

- `qwen_chat` with no role and no pin uses the modality selector with `text`.
  If no text backend survives, it tries `multimodal`. This fallback can reach
  `vision-mac`.
- The role selector is a soft hint. It does not check modality or kind
  exclusions. An operator who tags a backend with a role gets that backend for
  the role, even if the backend cannot serve the request. The error then comes
  from the caller.
- The role selector is the only selector that reaches a `pin_only` backend
  without a pin. Give a `pin_only` backend its own role. Do not share a role
  with pooled backends, or the role will rotate through the `pin_only` backend
  too.

### Control flags

| Field | Effect |
|-------|--------|
| `vision_only` | Keeps a multimodal backend out of the text chat pool. It is used by `qwen_oneshot_vision`. |
| `no_agentic` | Keeps a backend out of `qwen_spawn` and `qwen_oneshot`. It still serves direct calls. |
| `pin_only` | Keeps a backend out of every automatic choice. It is reached by a pin, a dispatch provider that pins it, or an explicit role that the backend lists. Use it for paid remote backends. |
| `no_tokenize` | Keeps a backend out of `qwen_tokenize`. |
| `no_schema` | Keeps a backend out of schema-constrained chat. MLX backends are marked this way. |
| `expected_build` | Requires the llama-server build string in `/props` (see the health probe above). |
| `roles` | Soft role tags. They are used only by the role selector. |
| `weight` | Share of the round-robin. Zero or less is set to 1. |

### Remote backends with credentials

A backend can set `api_key` or `api_key_env`, and `headers`. The
[RDR-012](rdr/RDR-012-agentic-path-remote-credentials.md) record explains the
design. The credential is sent on both the direct path and the agentic path.
The `headers` field is sent on the direct HTTP tools and, through a per-spawn
qwen-code system settings file, on the agentic path (bead yrv7; see
USER_GUIDE, "Choose the OpenRouter provider"). That file is written for every
agentic spawn and the spawn fails closed when it cannot carry what the backend
declares (a `$` in provider, model or url; an existing admin settings file that
is not `$version: 3`). qwen-code overwrites `HTTP-Referer` on openrouter.ai
(read from source); the supervisor logs a warning once per such backend
(`agentic_headers_not_forwarded`). The file also means a
`model.generationConfig` in user, project or admin settings no longer applies to
agentic spawns.

The capacity heuristic does not suit a large remote endpoint. Pin that backend
with `opts.backend`, or route it by role.

### Config file

The router reads `~/.qwen-coprocessor-stack/config.json`. The supervisor
re-reads the file before each new qwen session, before `qwen_backends`, before
the settings page shows its backend list, and before each direct call of
`qwen_chat`, `qwen_embed`, `qwen_rerank`, or `qwen_tokenize`. The parsed file
is cached by modification time, so an unchanged file is not parsed again. A
running qwen session keeps the backend it started with. Config edits therefore
affect new qwen sessions and direct calls only.

---

## Three call paths

The supervisor has three call paths. They differ in how state is kept. Pick the
path that fits the work.

```mermaid
flowchart TB
  subgraph pooled["Pooled qwen sessions (fixed backend, multi-turn)"]
    SPAWN["qwen_spawn, qwen_poll, qwen_send, qwen_stop"]
    ONESHOT["qwen_oneshot (spawn, wait, stop,<br/>optional JSON-schema retry)"]
  end
  subgraph direct["Direct calls (one HTTP request each)"]
    VIS["qwen_oneshot_vision"]
    EMB["qwen_embed"]
    RR["qwen_rerank"]
    TOK["qwen_tokenize"]
    CHAT["qwen_chat"]
  end
  subgraph exec["Dispatch (agentic, worktree, Artifact[] result)"]
    DISP["qwen_dispatch"]
  end
```

| Path | Tools | State kept | Notes |
|------|-------|------------|-------|
| Pooled qwen sessions | `qwen_spawn`, `qwen_poll`, `qwen_send`, `qwen_stop`, `qwen_oneshot` | Qwen session in memory, with backend affinity and the budget | Goes through the SDK. |
| Direct calls | `qwen_oneshot_vision`, `qwen_chat`, `qwen_embed`, `qwen_rerank`, `qwen_tokenize` | None | Posts OpenAI-compatible requests straight to a backend. The SDK accepts only text, so vision must use this path. |
| Dispatch | `qwen_dispatch` | One run in one worktree | Returns a typed `Artifact[]`. This is the contract that an orchestrator calls. |

---

## Who owns the language server under codeIntel

When `codeIntel: true` is set on a spawn, the supervisor adds an `agent-lsp`
entry to `opts.mcpServers`. It also adds a short guidance block to the system
prompt. If the caller did not set `max_tool_calls`, the default becomes 12. A
caller value of 0 still means no limit. The tool list is ten read-only
navigation tools. The list is enforced when the MCP tools are found, so the
model cannot use tools outside it. The supervisor does not start the language
server. It forwards the entry to the inner agent through the SDK control
protocol.

- **Caller wins.** If the caller supplies its own `agent-lsp` key, that entry
  is kept. The supervisor logs `codeintel_lsp_key_present` and does not add the
  guidance block.
- **Missing binary.** If `uvx agent-lsp` is not installed on the host, only that
  spawn lacks the language tools. The spawn itself does not fail.
- **Process ownership.** The supervisor never touches the language server's
  process tree, neither at spawn nor at teardown. Ending a qwen session closes
  the SDK client only. The language server's lifecycle belongs to `agent-lsp`.
  This is the contract from RDR-013, reaffirmed by
  [RDR-015](rdr/RDR-015-codeintel-agent-lsp-daemon-lifecycle.md). No supervisor
  or keepalive code manages language server lifecycle.
- **TypeScript and Go.** `agent-lsp` runs one daemon broker for each root and
  language. The brokers are registered under `~/.cache/agent-lsp/daemons/`.
  A broker survives supervisor teardown. It stops after about 30 minutes idle.
  A warm `tsserver` uses about 88 MB for each root (RDR-015, Finding 2).
- **Java.** `jdtls` runs as a child of each spawn's `uvx agent-lsp`. One
  instance serves all Java roots of that spawn. It stops at qwen session teardown.
  It is not registered as a broker, so the registry stays empty for Java
  (RDR-015, Finding 4). Each concurrent `jdtls` uses about 0.8 to 2 GB
  (Finding 3). No cap exists for it in the supervisor. An operator limits
  parallel Java use by hand. The [User Guide](USER_GUIDE.md) gives the sizing
  rule.

```mermaid
flowchart TB
  SUP["Supervisor"]
  SUP --> SPAWN["spawn: uvx agent-lsp"]
  SPAWN --> BROKER["TypeScript and Go daemon broker<br/>(owned by agent-lsp, survives teardown)"]
  SPAWN --> JDTLS["jdtls<br/>(child of the spawn, stops at teardown)"]
```

---

## How the dispatch contract is built in layers

A downstream system dispatches an agentic task to Claude or to Qwen. It then
needs one typed result that it can record. Five design records build this
contract in layers. The canonical downstream user is
[nexus](https://github.com/Hellblazer/nexus).

```mermaid
flowchart TB
  R7["RDR-007: Unified dispatch contract<br/>one AgentProvider registry and one dispatch() call"]
  R8["RDR-008: Agentic dispatch executor<br/>dispatch() as an MCP operator (qwen_dispatch)"]
  R9["RDR-009: Harvest envelope<br/>dispatch returns Artifact[] (push and pull), not a bare patch"]
  R10["RDR-010: Value harvest<br/>the leaf's structured final message becomes a value artifact"]
  R11["RDR-011: Producer contract<br/>what an orchestrator emits for entity and tier"]
  R7 --> R8 --> R9 --> R10 --> R11
```

The payload is an `Artifact` union with exactly four kinds. A fifth kind needs
a real consumer before it is added.

```mermaid
flowchart LR
  ART["Artifact"] --> P["patch<br/>git diff (pull: read from the worktree)"]
  ART --> V["value<br/>the leaf's structured final message (pull)"]
  ART --> E["entity<br/>bead, link, or rdr created or updated (push)"]
  ART --> T["tier<br/>T1, T2, or T3 store write (push)"]
```

- **The executor emits only `patch` and `value`.** It reads the git diff from
  the worktree (pull). It parses the leaf's final message (pull). It never
  produces `entity` or `tier`.
- **`entity` and `tier` belong to the orchestrator.** The orchestrator emits
  them when it creates a bead or writes to a store. That producer lives in the
  downstream orchestrator, nexus. This repository publishes the contract for it
  in [`docs/contracts/harvest-producer-contract.md`](contracts/harvest-producer-contract.md).
  It does not publish the producer.

### Conformance check across languages

One golden fixture,
[`docs/contracts/fixtures/agent-shapes.json`](contracts/fixtures/agent-shapes.json),
defines the artifact shapes. A TypeScript suite and a Python suite both check
against it. If the supervisor and a Python host disagree on the wire shape, one
suite fails. This lets two languages share one contract without a shared
schema compiler. The [Development guide](DEVELOPMENT.md#the-contract-and-conformance-discipline)
explains how to change the fixture safely.

---

## Where each server runs

Two hosts run the inference servers. The Mac runs the supervisor and Claude
Code. It also runs both keepalives. The box runs one llama-server. The box
keepalive, which runs on the Mac, starts that server over SSH. Strix Halo is the
AMD name for the Ryzen AI Max platform that the box uses.

```mermaid
flowchart LR
  subgraph mac["Mac: M4 Max, 128 GB unified memory"]
    SUP["Supervisor<br/>(inside Claude Code)"]
    KM["keepalive-mac.sh<br/>(LaunchAgent, one loop)"]
    KC["keepalive-coprocessor.sh<br/>(LaunchAgent, box keepalive)"]
    V["slot: vision-mac :8083<br/>mlx_vlm, Qwen2.5-VL-7B 4-bit"]
    E["slot: embed-local :8081<br/>llama.cpp, bge-m3"]
    R["slot: rerank-local :8082<br/>llama.cpp, bge-reranker-v2-m3"]
    C["slot: coder-mac :8085<br/>mlx_lm, Qwen3-Coder-Next 4-bit"]
    I["slot: inkling-mac :8086<br/>phlegethon, off by default"]
    RS["slot: reason-mac :8084<br/>mlx_lm, off by default"]
    KM --> V
    KM --> E
    KM --> R
    KM --> C
    KM --> I
    KM --> RS
    PROV["provenance.py check-path<br/>(before each launch)"]
    KM -.-> PROV
    KC -.-> PROV
  end
  subgraph box["qwentescence: Windows, AMD Strix Halo, 128 GB"]
    LS["llama-server :1235<br/>coder-box, Qwen3-Coder-Next UD-Q4_K_XL"]
    ST["C:\claude-coordination\qwen-server-state.json"]
  end
  SUP -->|HTTP| V
  SUP -->|HTTP| C
  SUP -->|HTTP| LS
  KC -->|"ssh -n"| LS
  KC -->|"writes on every launch"| ST
```

### The Mac host

The Mac runs `keepalive-mac.sh` as a LaunchAgent. It holds the slots. A slot
is one server on one port. The keepalive restarts a server that stops.
`reason-mac` and `inkling-mac` are disabled by default. `coder-mac` is enabled
by default. The keepalive does not run `coder-mac` and `inkling-mac` at the same
time. Free-memory figures do not show the swap pressure that memory-mapped model
weights cause, so the two models do not share memory safely. `inkling-mac` is
`pin_only`, so the router reaches it only through a pin. The slot table, the
switches, and the full rules are in
[Mac: model slots](DEVELOPMENT.md#mac-model-slots).

### The box host

The box runs one llama-server. It is the `coder-box` backend on port 1235. The
box keepalive starts the server over SSH (`ssh -n`), because a server started
from an SSH session would end with that session. The keepalive runs a preflight
check, a provenance check, and a GPU residency check around each launch. It
restarts the server when it fails. It writes the state file on every launch.
The launch steps, the switches, the state fields, and the memory limits are in
[The box: keepalive](DEVELOPMENT.md#the-box-keepalive) and
[Box GPU memory](DEVELOPMENT.md#box-gpu-memory).

---

## Provenance: how a model or runtime gets onto a host

Nothing is served unless it is in `models/MANIFEST.json`. The Mac and box
keepalives enforce this. The supervisor has no provenance code. It sends
requests to whatever server the keepalives hold. The rule comes from
[RDR-016](rdr/RDR-016-model-binary-provenance.md). Acquisition uses
`scripts/ops/provenance/provenance.py`.

```mermaid
flowchart TD
  AL["allowlist.json<br/>origin, packager, and runtime repos"] --> F["provenance.py fetch<br/>(origin, or packager with --derived-from)"]
  F --> PIN["Revision must resolve to a 40-character commit sha.<br/>Branch and tag names are refused."]
  PIN --> UP["Upstream sha256 for each file<br/>(from the model host's metadata)"]
  UP --> DL["Download the pinned files.<br/>Only .gguf and .safetensors are accepted."]
  DL --> RB["Read the stored file back and hash it.<br/>Hash must equal the bytes received."]
  RB --> CMP{"Hash equals upstream?"}
  CMP -->|no| REF["Refuse. Delete the file."]
  CMP -->|yes| MAN["models/MANIFEST.json entry"]
  MAN --> VER["verify on each host<br/>verify --root (Mac), verify --listing --host box"]
  VER --> CP["Keepalives run check-path before each launch and at each adopt<br/>name and size; the Mac inkling binary and the bge GGUFs are also hashed"]
  CP -->|pass| SERVE["Server starts"]
  CP -->|fail| HOLD["Server does not start.<br/>The refusal is logged."]
```

In short:

1. **Allowlist.** The origin is one of the model authors listed in
   `allowlist.json`. A packager is accepted only with `--allow-packager` and
   `--derived-from`.
2. **Pinned fetch.** The revision must be a 40-character commit sha. Pickle
   formats, archives, and `.py` files are refused.
3. **Hash check.** The upstream sha256 is compared with the local copy.
4. **Manifest entry.** The entry records the files, their hashes, and the
   hosts that verified them.
5. **Check-path at launch and at adopt.** Before a server starts, the keepalive
   runs `provenance.py check-path`. A refusal stops the launch. A server that is
   already running is checked too. A refusal there logs an alert and leaves the
   server running.

The full runbook is in [Model and runtime provenance](MODEL_PROVENANCE.md). The
gaps that remain in the gate are listed in
[Gaps in the provenance gate](MODEL_PROVENANCE.md#gaps-in-the-provenance-gate).

---

## How the evaluation harness compares three arms

The harness lives in [`scripts/coding-eval/`](../scripts/coding-eval/). It
answers two questions. Does routing a coding agent through the supervisor
reduce the resolve rate? How does local Qwen compare with Claude? It runs three
arms on one shared fairness base.

```mermaid
flowchart TB
  subgraph spine["Shared fairness base (run_arm.py)"]
    PR["verbatim prompt"]
    PE["patch extraction (git diff against base_commit)"]
    TO["wall-clock timeout and process-group kill"]
    OC["outcome classification"]
    PW["prediction writer"]
  end
  A["Arm A: Qwen through the MCP supervisor<br/>(the main test: the real hand-off path)"]
  B["Arm B: raw qwen-code CLI, same model<br/>(control: isolates the supervisor wrapper)"]
  C["Arm C: claude -p (sonnet)<br/>(baseline)"]
  spine --> A
  spine --> B
  spine --> C
```

Only the invocation flags differ between the arms. The prompt, the patch
extraction, the timeout, and the scoring are the same for all three. Arm A
minus Arm B measures the supervisor's overhead. Arms A and B minus Arm C
measures the gap between models.

Scoring, best-of-k, and reporting live in `score.py`, `bestofk.py`, and
`report.py`. Scores from before 2026-11-22 came from locally built images.
Later scores use the prebuilt `swebench/` images. Each report records its
namespace. The rules for reading these numbers are in the
[Development guide](DEVELOPMENT.md#evaluation-methodology). The scorecard is in
[`qwen-coding-agent-eval.md`](qwen-coding-agent-eval.md).

---

## Links to design records, contracts, and code

- **Decision records.** [`docs/rdr/`](rdr/). RDR-001 is the main design record.
  RDR-002 covers extensions and the budget. RDR-013 to RDR-015 cover per-spawn
  tools and codeIntel. RDR-007 to RDR-011 cover the dispatch contract.
  RDR-016 covers provenance. RDR-017 covers the Inkling backend.
- **Published contracts.** [`docs/contracts/`](contracts/). The executor
  contract, the producer contract, and the golden fixtures.
- **Downstream integration.** [`docs/integrations/`](integrations/). The nexus
  dispatch design and the bench results.
- **The code.** [`mcp-bridges/qwen-agent-server/src/`](../mcp-bridges/qwen-agent-server/src/).
  Start with `server.ts` for the tool surface and `backends.ts` for the router.
