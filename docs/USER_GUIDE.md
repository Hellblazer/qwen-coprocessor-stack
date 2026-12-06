# User Guide

This guide gives recipes for each kind of task. Each recipe shows the call and
what comes back. The guide assumes that the stack is installed and that at
least one backend is healthy. The stack needs the Qwen Code CLI (`qwen`) on
`PATH`, or `QWEN_REAL_BIN` set to its path. If something is missing, follow the
[install steps in the README](../README.md#install). Then check with
`/qwen-stack:status`.

For the design, read the [Architecture](ARCHITECTURE.md). For building,
testing, and releasing, read [Development and operations](DEVELOPMENT.md).

## Terms

These terms have one meaning each in this guide.

| Term | Meaning |
|---|---|
| Claude Code session | One running Claude Code process. Each one starts its own supervisor. |
| qwen session | One run started by `qwen_spawn`. It has a `task_id`. |
| Supervisor | The `qwen-agent-server` process. Claude Code starts it as an MCP server. It exposes the `qwen_*` tools. |
| Backend | One OpenAI-compatible endpoint with one model. You set it in `config.json`. |
| Pool | The backends that the supervisor can choose from for an unpinned call. |
| Pin | A caller names one backend by its `id`. The supervisor uses that backend. |
| `pin_only` | A backend flag. The router never chooses such a backend by itself. Only a pin, a role, or a dispatch provider reaches it. |
| Role | A label in a backend's `roles` list. A caller can ask for a role, and the router picks a healthy backend that has it. |
| Tier | A label on each backend: `local` or `remote`. The router uses it to choose. The examples use `remote` for hosted APIs. |
| Modality | The kind of call a backend serves: `text`, `multimodal`, `embedding`, or `rerank`. |
| Capacity | A label on each backend: `fast` or `heavy`. The router uses it to match a task's size. |
| Dispatch | An agent run on a repo, started by `qwen_dispatch`. It is off until a Claude Code session enables it. |
| Provider | A dispatch setting that says how a dispatch run starts. It can pin a backend. |
| Worktree | A separate working copy of a git repository. A dispatch run edits files in one. |
| Manifest | `models/MANIFEST.json`. It lists every model file and runtime that a backend may serve. |
| Coprocessor | Not used in this guide. The word appears only in file and repository names. |

## Choose a shape of work

The `qwen_*` tools come in four shapes. Choose by the shape of the task.

| Shape | Tools | Use when |
|---|---|---|
| Stateful qwen session | `qwen_spawn` · `qwen_poll` · `qwen_send` · `qwen_stop` | Many turns, and the context must stay. For example, a coding task that you watch. |
| One-shot | `qwen_oneshot` · `qwen_oneshot_vision` | One request and one answer, optionally with a JSON schema. For example, extraction, classification, or OCR. |
| Direct modality | `qwen_chat` · `qwen_embed` · `qwen_rerank` · `qwen_tokenize` | One call to a named endpoint. No agent loop. |
| Agentic dispatch | `qwen_dispatch` | A one-shot agent run that edits a repo. It is off until a Claude Code session enables it. |

In Claude Code you seldom call these tools by hand. You ask Claude to delegate
the work, and Claude picks the tool. The recipes below show the underlying call,
so you know what to ask for.

The operate tools (`qwen_backends`, `qwen_sessions`, `qwen_settings`,
`qwen_extensions`, and the extension tools) are described in
[Read the operate tools](#read-the-operate-tools).

## Delegate a multi-turn task

A qwen session runs in the background. `qwen_spawn` returns a `task_id` at once.
Poll until the state is `idle` (the turn is done) or `error`. Read the result.
Send a follow-up with `qwen_send` if you need one. When the work is done, stop
the qwen session with `qwen_stop`. That moves it to `complete`.

The diagram shows one qwen session from start to stop.

```mermaid
sequenceDiagram
  participant You as Caller (Claude)
  participant Sup as Supervisor
  participant Qwen as Backend
  You->>Sup: qwen_spawn({task})
  Sup-->>You: {task_id, chosen_backend}
  loop until state is idle or error
    You->>Sup: qwen_poll({task_id, opts:{since}})
    Sup->>Qwen: (inference runs)
    Sup-->>You: {state, recent_events, latest_event_id, budget}
  end
  opt you send a follow-up
    You->>Sup: qwen_send({task_id, message})
  end
  You->>Sup: qwen_stop({task_id})
```

A qwen session has one of four states:

| State | Meaning |
|---|---|
| `running` | The model is working on a turn. |
| `idle` | The turn is done. The result and `last_message` are set. The qwen session can continue with `qwen_send`. |
| `complete` | The state after `qwen_stop`. This is a final state. |
| `error` | The qwen session failed. This is a final state. |

Practical notes:

1. Poll with the last `latest_event_id` as `opts.since`. Each poll then returns
   only new events.
2. An `idle` qwen session has finished its turn. It has not finished its task.
   The model often asks a question in plain text. Read the `last_message`, and
   reply with `qwen_send`. The supervisor does not give the inner model a
   question tool.
3. Each poll returns `budget: { est_tokens, max_tokens, tool_calls,
   max_tool_calls }`. If `est_tokens` nears `max_tokens`, ask the model to finish.
   See [Set a budget for qwen sessions](#set-a-budget-for-qwen-sessions).
4. `qwen_stop` is safe to repeat. Stopping an unknown `task_id` returns
   `{ ack: false }`. It does not return an error.

To see every live qwen session, call `qwen_sessions`. See
[Read the operate tools](#read-the-operate-tools).

## Get structured JSON from one call

Use `qwen_oneshot` with a JSON schema for bulk extraction. The call starts a
qwen session, waits for the answer, parses it, retries if the parse fails, and
stops the qwen session. From the caller's side it is one call.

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

- `parsed` is the object that passed the schema. `result` is the raw model text.
- If every attempt fails to parse, the call returns `ok: false` with
  `error.code = "validation_failed"`.
- Markdown code fences around the JSON are removed before the parse. Models
  often add them.
- To continue a conversation, pass `opts.continuation_id` from an earlier call.
  The conversation is kept for 3 hours and 20 turns, in this process. The same
  works for `qwen_oneshot_vision` and `qwen_chat`. If the thread has expired, the
  response has `continuation_reset: true`, so you know that earlier context is gone.

## Read images (vision)

`qwen_oneshot_vision` sends an image and a prompt to a backend with
`modality: "multimodal"`. It posts an OpenAI-compatible content list straight to
that backend.

```jsonc
qwen_oneshot_vision({
  task: "Transcribe all text in this screenshot, preserving layout.",
  images: [{ path: "/Users/me/Desktop/shot.png" }],   // or {url} or {base64, mime}
  opts: { backend: "vision-mac" }                      // optional pin
})
```

On the Mac, the `vision-mac` slot serves Qwen2.5-VL through MLX. The box model
is text only, so vision goes to `vision-mac`. If you run your own backend, the
model must have a vision projector loaded. The projector is a separate model
file, called an mmproj file. It lets the model read images. Check that
`GET /v1/models` lists `multimodal` in `capabilities`. A `llama-server` backend
needs `--mmproj <file>`. The file comes from the same repository as the model
weights.

Rules for image inputs:

- **Path inputs are checked.** `{path}` is resolved with `realpath`. The call is
  refused if the real path is outside the allowed roots. The default roots are
  `$HOME` and the temp directory. Add roots with
  `QWEN_VISION_IMAGE_PATHS=/extra/dir1:/extra/dir2`. A symlink that leaves the
  roots is refused, because `realpath` runs first.
- **URL inputs** may use `http://`, `https://`, or `data:`. Other schemes, such as
  `file:`, are refused by the supervisor.
- If you pin a backend that is not multimodal, the call returns
  `error.code = "wrong_modality"`. If the backend has no projector, the call
  returns `"backend_no_mmproj"`. Both are clean errors.

## Embeddings, rerank, tokenize, and chat

These are direct calls with no agent loop. The wire details of the embed,
rerank, and tokenize calls are in
[embed, rerank, and tokenize](integrations/embed-rerank-tokenize.md).

```jsonc
qwen_embed({ texts: ["first chunk", "second chunk"] })
// → one vector per input

qwen_rerank({ query: "how does routing work?", documents: ["doc a", "doc b", "doc c"] })
// → each document with a score for the query

qwen_tokenize({ content: "count my tokens" })
// → { tokens, count }   (does not use a generation slot)

qwen_chat({
  task: "Classify this ticket as bug, question, or request.",
  opts: { system, timeout_ms, max_tokens, temperature, no_think, json_schema, grammar,
          backend, role, continuation_id, model }
})
// → text, or parsed JSON when json_schema is set
```

- `qwen_embed` and `qwen_rerank` need a backend with `modality: "embedding"` or
  `"rerank"`. If you pin a backend of another modality, the call returns
  `error.code = "wrong_modality"`.
- `qwen_tokenize` works with any text or multimodal backend. A backend can opt
  out with `no_tokenize`, and the unpinned call then skips it.
- `qwen_chat` is a direct POST to `/v1/chat/completions`. It does not start the
  agent loop, so it is fast for plain requests. Its options:
  - `max_tokens` (default 2048), `temperature` (default 0.3), `timeout_ms`
    (default 120000), `system`: the usual generation controls.
  - `no_think`: adds `/no_think` to suppress reasoning mode. Default `true`.
  - `json_schema` and `grammar`: constrain the output. With `json_schema`, the
    parsed object is in `result.parsed`.
  - `backend`: pin a backend by `id`.
  - `role`: choose a backend whose `roles` contains this value. See
    [Paid and pin-only backends](#paid-and-pin-only-backends).
  - `continuation_id`: continue a conversation. The rules in
    [Get structured JSON from one call](#get-structured-json-from-one-call) apply.
  - `model`: a per-request model name that replaces the backend's configured model.
- `qwen_spawn` and `qwen_oneshot` take no `role`.

Manifest status of these models: see the [provenance guide](MODEL_PROVENANCE.md) (tracked gap, to be closed).

## Add and pool backends

Backends are data, not code. You add one by editing
`~/.qwen-coprocessor-stack/config.json`. The supervisor health-checks each
backend and includes it in the pool. You do not restart the supervisor.

The supervisor re-reads `config.json` in these cases: before each new qwen
session starts, before each direct call (`qwen_chat`, `qwen_embed`,
`qwen_rerank`, and `qwen_tokenize`), when you call `qwen_backends`, and when you
open the settings page. A qwen session that is already running keeps the backend
it started with. So a config edit affects new qwen sessions only.

The example pool for the Mac and the box is
[`config/coprocessor-pool-coder-mac.example.json`](../config/coprocessor-pool-coder-mac.example.json).
It lists `coder-box`, `vision-mac`, `embed-local`, and `rerank-local`, with their
ids and URLs. Copy the entries you need.

```jsonc
{
  "backends": [
    { "id": "local",       "url": "http://localhost:8080/v1", "model": "your-model-name",
      "tier": "local", "capacity": "fast", "weight": 1, "ctx_size": 32768 },
    { "id": "embed-local", "url": "http://localhost:8081/v1", "model": "your-embedding-model",
      "tier": "local", "capacity": "fast", "modality": "embedding" }
  ]
}
```

You manage the file with slash commands. Each command edits the file in place.

| Command | What it does |
|---|---|
| `/qwen-stack:status` | Shows process state, build freshness, the health of each backend, env overrides, and red flags. |
| `/qwen-stack:backends list \| add \| remove \| test` | Lists, adds, removes, or tests backends. |
| `/qwen-stack:defaults list \| set <a,b,c> \| set --none \| clear` | Sets the default extension list for new qwen sessions. |
| `/qwen-stack:budget list \| set […] \| clear [field]` | Sets the budget caps for qwen sessions. |
| `/qwen-stack:dispatch` | Opens the settings page for this Claude Code session. See [Enable dispatch](#enable-dispatch). |
| `/qwen-stack:extensions` | Lists, installs, removes, enables, disables, or updates Qwen Code extensions. |
| `/qwen-stack:provenance` | Fetches and verifies a model or runtime, and adds it to the manifest. |

The fields that matter most:

| Field | Meaning |
|---|---|
| `id` | The name that a pin uses. It must be unique. |
| `url` | The OpenAI-compatible base URL, ending in `/v1`. |
| `model` | The model name the endpoint expects. |
| `modality` | `text` (default), `multimodal`, `embedding`, or `rerank`. The router uses it to pick the right backend for each kind of call. |
| `tier` | `local` or `remote`. |
| `capacity` | `fast` or `heavy`. The router estimates the size of each task from its prompt and a few keywords. It prefers a backend with the matching capacity. If no backend in the tier has that capacity, the router keeps every backend in the tier. |
| `weight` | The share within a tier and capacity group, used for weighted round-robin. A weight of 0 is set to 1. |
| `ctx_size` | The context window in tokens. Used for the budget. |
| `roles` | Labels for explicit routing, such as `["code"]`. A caller can route by role instead of by pin. |
| `expected_build` | Text that must appear in the server's reported build string (`/props` `build_info`). If it does not, the health check reports the backend unhealthy. Use it when a server build change would silently change behaviour. |

The router has two fallback rules. Both are in `src/backends.ts`.

1. If no backend in the tier has the wanted capacity, the router keeps every
   backend in the tier.
2. If no candidate is healthy after the weighted round-robin step, the router
   retries over the chat pool, limited to the `local` tier. A `pin_only` backend
   is never in the chat pool.

Control flags remove a backend from one path each:

| Flag | Effect |
|---|---|
| `vision_only` | A multimodal backend is kept out of the text pool. It serves only `qwen_oneshot_vision`. |
| `no_agentic` | Kept out of `qwen_spawn` and `qwen_oneshot`. Use it for an endpoint that cannot handle the agent request format. |
| `no_tokenize` | Kept out of unpinned `qwen_tokenize`. |
| `no_schema` | Kept out of schema-bounded `qwen_oneshot` calls. |
| `pin_only` | Never chosen automatically. See [Paid and pin-only backends](#paid-and-pin-only-backends). |

## Remote, authed backends

A backend can point at a hosted provider such as OpenRouter, Together, or
Fireworks. Such a backend needs a key. Set `api_key_env` to the name of an
environment variable. The supervisor reads the variable when it makes a request,
so the key is not in the file. `api_key` takes a literal key. If both are set,
`api_key` wins.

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

- **The supervisor must start with the variable set.** For example,
  `OPENROUTER_API_KEY=…` must be in the environment of the process that starts
  the supervisor. If the variable is unset, the agent path sends no key and logs
  `agentic_api_key_env_unset`. The provider then rejects the request. The direct
  HTTP path leaves out the header.
- **Extra headers reach both paths, with one exception.** `headers` (for example
  the OpenRouter attribution headers `HTTP-Referer` and `X-Title`) are sent by
  the direct HTTP tools and, through the per-spawn settings file, on the agent
  path (`qwen_spawn`, `qwen_oneshot`, `qwen_dispatch`). On a URL containing
  `openrouter.ai` qwen-code overwrites `HTTP-Referer` on the agent path (read
  from its source, not run), and the supervisor logs
  `agentic_headers_not_forwarded` once per such backend. Credential-like header
  names and values containing `$` are left out of the file with a warning. See
  "Choose the OpenRouter provider", which also lists what the per-spawn file
  changes for every agentic backend.
- **Do not rely on the capacity estimate for a remote heavy backend.** The
  estimate is based on prompt size, and it does not fit a remote endpoint. Pin the
  backend with `opts.backend`, or route by `role`.

## Paid and pin-only backends

A text backend with `tier: "remote"` and `capacity: "heavy"` joins the rotation
for unpinned heavy calls. A `weight` of 0 does not remove a backend from the
rotation. It is set to 1. To keep a paid backend out of the rotation, set
`pin_only: true`:

```jsonc
{ "id": "deepseek-pro-openrouter", "url": "https://openrouter.ai/api/v1",
  "model": "deepseek/deepseek-v4-pro-0813", "tier": "remote", "capacity": "heavy",
  "modality": "text", "roles": ["deepseek"], "api_key_env": "OPENROUTER_API_KEY",
  "pin_only": true }
```

The router never picks a `pin_only` backend by itself. This covers unpinned
`qwen_spawn` and `qwen_oneshot`, unpinned `qwen_chat`, embed, rerank, tokenize,
and a dispatch provider that does not pin a backend. The router also never falls
back to a `pin_only` backend. If no other backend is healthy, the call fails with
the usual "no backend available" error. That error names the pin-only backends
and how to select one.

The supervisor still lists the backend in `qwen_backends` and on the settings
page, with `pin_only` shown. It still health-checks the backend. The flag must be
a boolean. A value such as `"pin_only": "true"` is skipped at load, with a
`config_invalid` warning. A typo cannot put a paid backend back into the rotation.

The diagram shows which paths can reach a `pin_only` backend. Automatic selection never does.

```mermaid
flowchart LR
  AUTO["Automatic selection<br/>unpinned spawn, oneshot, chat,<br/>embed, rerank, tokenize"]
  POOL["Healthy backends<br/>that are not pin_only"]
  PIN["Pin: opts.backend"]
  ROLE["Role: qwen_chat opts.role<br/>matches the backend's roles"]
  PROV["Dispatch provider<br/>with a backend pin"]
  PO["pin_only backend"]
  AUTO --> POOL
  AUTO -. never .-> PO
  PIN --> PO
  ROLE --> PO
  PROV --> PO
```

There are three ways to reach a `pin_only` backend:

1. **Pin it.** Set `opts.backend: "deepseek-pro-openrouter"` on `qwen_spawn`,
   `qwen_oneshot`, `qwen_chat`, or a direct HTTP tool. A pin bypasses every
   filter, including the health check.
2. **Route by role.** Call `qwen_chat` with `opts.role: "deepseek"`. The router
   picks a healthy backend whose `roles` contains that value, `pin_only` or not.
   A call with no role never picks a `pin_only` backend. Give a `pin_only`
   backend a role that no pooled backend has. Here the role is `deepseek`, not
   `code`. Two backends that share a role take turns. Pin by `id` to choose one.
   `qwen_spawn` and `qwen_oneshot` take no role.
3. **Make it a dispatch provider.** Pin the provider's `backend` in
   `QWEN_AGENT_PROVIDERS`, or tick the backend on the settings page. See
   [Enable dispatch](#enable-dispatch).

The DeepSeek and GLM entries in
[`config/coprocessor-pool-openrouter.example.json`](../config/coprocessor-pool-openrouter.example.json)
are `pin_only`. They are reasoning models, so set a generous `max_tokens`.

### Choose the OpenRouter provider

OpenRouter serves one model from several providers, and they differ. dottxt
measured OpenRouter's tool calls that failed to parse, per provider, for 48
models in the week of 24-30 November 2026. For the median model, the worst
provider's rate was about 25 times the best's, and the model maker's own
endpoint was usually not the best (blog.dottxt.ai, "Your open model isn't bad
at tool calling"; daily rates at providers.dottxt.ai). Without a choice,
OpenRouter picks a provider for each request.

A backend's `provider` field is OpenRouter's provider routing object. The
supervisor sends it unchanged as the request body's `provider` field:

```json
"provider": { "order": ["friendli/zdr", "wafer", "together"], "allow_fallbacks": true }
```

- `order` lists providers to try first. A base slug (`deepinfra`) matches every
  eligible endpoint of that provider, which for an open-weight model can
  include its priority endpoint; an endpoint slug (`deepinfra/fp8`) matches
  one. `only` and `ignore` take the same slugs.
- `allow_fallbacks: false` fails the request when none of the listed providers
  can serve it. `true` lets OpenRouter go on to the others.
- Any other field OpenRouter accepts (`quantizations`, `sort`, `zdr`, ...)
  passes through. OpenRouter checks the object; the supervisor checks only
  that it is a JSON object.

It works on every path:

- The direct-HTTP tools (`qwen_chat`, `qwen_oneshot_vision`, `qwen_embed`,
  `qwen_rerank`, `qwen_tokenize`) put it in the request body.
- `qwen_spawn`, `qwen_oneshot` and `qwen_dispatch`, where tool calls happen,
  carry it through a per-spawn qwen-code settings file (next section). The
  supervisor logs `agentic_provider_pin` at each spawn, naming the backend and
  the `provider` it sends.

A backend whose `provider` is not a JSON object is logged once
(`config_invalid`) and ignored; an empty object is ignored.

#### How the agentic path carries it

`@qwen-code/sdk` has no way to add a body field or a header, but the qwen-code
CLI it runs reads a system settings file from `QWEN_CODE_SYSTEM_SETTINGS_PATH`.
For every agentic spawn the supervisor writes one in a private temp directory
(`qwen-agentic-<pid>-*`, mode 0700, file 0600) and removes it when the session
ends. The file holds one `modelProviders.openai` entry for the chosen backend:
its model id, URL, `provider` (as `extra_body.provider`) and `headers` (as
`customHeaders`). If an admin system settings file exists, its other entries
stay beside ours. The API key is not written; the entry names `OPENAI_API_KEY`,
which the supervisor puts in the CLI's environment. A supervisor that was
killed leaves its directory behind; the next supervisor removes directories
whose pid is dead at startup. `agentic_provider_pin` (INFO) at each spawn logs
what the written entry carries: the `provider` and the header names.

**The spawn fails rather than run without what the backend declares.** It is
refused, with an error naming the backend and the reason, when:

- `provider`, `model` or `url` contains `$` (qwen-code expands `$VAR` and
  `${VAR}` in every settings string from its own environment, so the value
  would not arrive as declared);
- an admin system settings file exists (`QWEN_CODE_SYSTEM_SETTINGS_PATH`, else
  `/Library/Application Support/QwenCode/settings.json` on macOS) and is not
  `$version: 3` or does not parse. A `$version: 3` admin file is merged into
  the per-spawn copy, with its sibling `system-defaults.json`; any other
  existing admin file refuses the spawn, because qwen-code would migrate it in
  place and its controls would be lost;
- the file cannot be written, or `system-defaults.json` cannot be copied.

Headers are attribution, not a pin, so a refused header is left out with a
warning (`agentic_header_refused`, names only) and the spawn goes ahead: a name
containing `auth`, `key`, `token`, `secret`, `cookie`, `password`,
`credential` or `session` (any case), or a value containing `$`. `X-Title` and
`HTTP-Referer` pass. The credential on the agentic path is the backend's
`api_key`, as before.

What the entry changes for every agentic backend, local ones included:

- The entry is written for every agentic spawn, with or without `provider` or
  `headers`. The system layer wins and its `modelProviders` replaces the user's
  and the project's, so a `.qwen/settings.json` with an entry for the same
  model id can no longer redirect the backend's URL or key.
- qwen-code takes every generation setting from that entry, and the entry
  carries none besides `extra_body` and `customHeaders`. A
  `model.generationConfig` in your user, project or admin settings
  (`samplingParams`, `extra_body`, `timeout`, `maxRetries`, `retryErrorCodes`,
  `contextWindowSize`, `modalities`, `reasoning`, ...) no longer applies to an
  agentic spawn. Measured for `samplingParams` and `extra_body` on qwen-code
  0.15.2 and 0.15.6; read from `applyResolvedModelDefaults` for the rest.
- `contextWindowSize` and `modalities` now come from qwen-code's model-id
  tables. That is unchanged for the ids in the live config (`qwen`,
  `default_model`, `inkling-2-mini`); check a new model id before relying on
  either.
- qwen-code's defaults apply: a 120 s request timeout (`DEFAULT_TIMEOUT`,
  cli.js 0.15.2 line 147120), and rate-limit retries on 429, 503, 1302 and 1305,
  up to 10 times 60 s apart (cli.js 0.15.2 lines 172536 and 174917). With
  `allow_fallbacks: false` an outage of the pinned providers fails after those
  retries. `max_output_tokens` still works.
- There is no per-backend channel for sampling, timeout or retries yet.

Other behavior:

- `HTTP-Referer` does not arrive on a URL containing `openrouter.ai`:
  qwen-code's OpenRouter client sets it after the custom headers. This is read
  from the source (cli.js 0.15.2 lines 156281-156291); it has not been run
  against openrouter.ai. `X-Title` and other custom headers arrive. The
  supervisor logs `agentic_headers_not_forwarded` once per backend that
  declares `HTTP-Referer` on such a URL.
- A subagent (`opts.agents`) inherits the parent's generation config, so a
  subagent on a different model carries this backend's `provider`. With
  `allow_fallbacks: false` that can fail the subagent's request.
- The pin rests on qwen-code internals tested on 0.15.2 (the SDK's bundled
  CLI) and 0.15.6 (Homebrew). At startup the supervisor runs
  `$QWEN_REAL_BIN --version` once and logs `agentic_cli_version_untested` for
  any other version; it never blocks a spawn. If a later qwen-code stops
  honoring the system settings file, the pin goes away without an error.
  `tests/integration/agentic-provider.test.ts` drives the real path against a
  capture server and fails when that happens; run it
  (`npm run test:integration`) when you change the qwen-code version.

The rates move from day to day, so an order is a snapshot. The example's
order is from providers.dottxt.ai's 7-day window ending 2026-12-04. Check the
page for the model before you set one.

## Dispatch a repo task

`qwen_dispatch` runs one agent on a repo. The agent edits files in a worktree.
The call returns the changes as typed artifacts. You can review them and apply
them yourself. The wire shape is in the
[dispatch operator contract](contracts/qwen-dispatch-operator-contract.md).

Dispatch is off by default. A Claude Code session enables it in one of two ways.

### Enable dispatch

The diagram follows one dispatch call. It shows the order of the checks: the
gate, the provider, the backend, the worktree, the run, and the harvest.

```mermaid
flowchart TD
  ENV["Launch env: QWEN_DISPATCH_ENABLE=1"]
  PAGE["Settings page: dispatch enabled<br/>(/qwen-stack:dispatch)"]
  GATE{"Dispatch enabled<br/>for this Claude Code session?"}
  ERR["error: dispatch_not_enabled"]
  PROV{"Provider with a backend pin?"}
  PINNED["Use the pinned backend"]
  RR["Weighted round-robin over<br/>backends that are not pin_only"]
  WT{"worktree or repo?"}
  CALLER["Use the caller's worktree<br/>(caller owns it)"]
  EXEC["Make a worktree at base_commit<br/>(executor owns it)"]
  RUN["Agent run, write authority on by default"]
  HARV["Harvest: patch, value, or both"]
  OUT["Artifact[] in the result"]
  ENV --> GATE
  PAGE --> GATE
  GATE -- no --> ERR
  GATE -- yes --> PROV
  PROV -- yes --> PINNED
  PROV -- no --> RR
  PINNED --> WT
  RR --> WT
  WT -- worktree --> CALLER
  WT -- repo --> EXEC
  CALLER --> RUN
  EXEC --> RUN
  RUN --> HARV
  HARV --> OUT
```

To enable dispatch, use one of these two ways:

1. **Launch environment.** Start Claude Code with the variables set. The
   supervisor inherits the environment of the shell that starts it. Only that
   Claude Code session is affected:

   ```bash
   QWEN_DISPATCH_ENABLE=1 \
     QWEN_AGENT_PROVIDERS='[{"id":"box","agentKind":"qwen-local","backend":"coder-box"}]' \
     claude
   ```

2. **Settings page.** From a running Claude Code session, type
   `/qwen-stack:dispatch`, or ask Claude to call `qwen_settings`. See
   [Use the settings page](#use-the-settings-page).

Other Claude Code sessions on the same machine see `dispatch_not_enabled`.

Rules for providers:

- A provider says how a dispatch run starts. It has an `id`, an `agentKind`
  (for example `qwen-local`), and an optional `backend` pin.
- Pin the backend in the provider. Without a pin, each run takes a turn in the
  weighted round-robin over backends that are not `pin_only`. The supervisor logs
  `dispatch_backend_unpinned` when this happens. A `pin_only` backend is never in
  that rotation, so a paid backend stays out of dispatch unless a provider pins it.
- A pin that names a backend not in the pool fails with `backend_unavailable`.
- For two backends in one Claude Code session, declare two providers. Choose one
  with `provider_id`.
- **Do not put providers in `config.json`.** Every Claude Code session reads that
  file. The dispatch gate is checked before the provider lookup, so a provider in
  the file cannot turn dispatch on anyway. Declare providers in the launch
  environment or on the settings page.
- Dispatch reports `cost: 0` for every backend, pinned or not.

### Inputs

| Input | Required | Default | Meaning |
|---|---|---|---|
| `prompt` | yes | none | The task for the agent. |
| `worktree` | one of two | none | An absolute path to a worktree the caller created. The caller owns its lifecycle. |
| `repo` | one of two | none | An `owner/name` slug. The executor makes a worktree at `base_commit` and removes it after the run. |
| `repo_url` | no | `https://github.com/<repo>.git` | Overrides the clone source in repo mode. Use it for a local path or a non-GitHub URL. |
| `base_commit` | yes | none | The commit to diff against. The diff is always against this commit, never against `HEAD`. |
| `harvest` | no | `patch` | `patch` (the source diff), `value` (the final message of the agent as a value), or `both`. |
| `write_authority` | no | `true` | Lets the agent write in the worktree. Set `false` for a read-only run, such as a planner that returns JSON. |
| `max_turns` | no | 50 | The turn budget. |
| `min_tokens` | no | 16384 | The minimum tokens for each reply. |
| `timeout_ms` | no | 1800000 | The wall-clock limit, in milliseconds. |
| `provider_id` | no | none | Pins one provider. Overrides `agent_kind`. |
| `agent_kind` | no | `qwen-local` | Chooses the provider by its `agentKind`. |

Supply exactly one of `worktree` or `repo`.

### Output and outcomes

The result has `{artifacts: Artifact[], turns, outcome, cost}`. Each artifact has
a `kind`: `patch`, `value`, `entity`, or `tier`.

| `outcome` | Meaning |
|---|---|
| `completed` | The run ended on its own and produced its artifacts. |
| `timeout` | The wall-clock limit (`timeout_ms`) fired before the run ended. |
| `turn_limit` | The run reached `max_turns`. |
| `error` | The run failed. See the rules below. |

The rules for an empty result:

1. A run with write authority that ends with no change in the worktree gets one
   follow-up message.
2. If the worktree is still unchanged, and the reply does not say
   `NO_CHANGES_NEEDED`, the outcome is `error`.
3. A run whose writes were refused and whose patch is empty is `error`, never
   `completed`.

A reply that says `NO_CHANGES_NEEDED` is the way for a run to report that no
change is needed. An unchanged worktree is then a valid result.

### Use the settings page

The launch environment must be set before `claude` starts. The settings page
does the same job from inside a running Claude Code session. Type
`/qwen-stack:dispatch`, or ask Claude to call `qwen_settings`. The call returns a
URL. Open the URL in your browser. On the page you can:

- enable or disable `qwen_dispatch` for this Claude Code session, or leave it to
  the launch environment;
- tick the backends that dispatch may use. Backends marked `pin_only` are labelled
  and can be ticked. Each ticked text backend becomes a provider that pins that
  backend. If you tick none, the providers come from `QWEN_AGENT_PROVIDERS` as
  before;
- choose the default extension loadout for the Claude Code session from the
  installed list, or leave the default. The choice replaces `QWEN_DEFAULT_EXTENSIONS`
  and the `default_extensions` config field for this Claude Code session. It applies to every
  qwen session that does not pass `opts.extensions`, not only to dispatch;
- see the live health of each backend, and what the launch environment says.

What the page is and is not:

- **Per Claude Code session, and in memory.** The settings live in the supervisor
  of this Claude Code session. Nothing is written to `config.json` or to any other
  file. Other Claude Code sessions are not affected. A new `claude` resets the
  settings. When the page has set nothing, the environment variables work as before.
- **Human-operated.** `qwen_settings` is read-only. It returns the page URL and
  the current state. It takes no argument that changes a setting. The only write
  is the page's own `POST`. Claude is told to give you the URL, not to fetch it.
- **Local only.** The page listens on `127.0.0.1` on a port the OS chooses. Each
  request needs a random token in the URL. A new token is made each time the
  supervisor starts. The page removes the token from the address bar after it
  loads. To reload, get a new link from `qwen_settings`. Requests with another
  `Host` or a foreign `Origin` are refused. The token keeps out other web pages
  and casual probes from other users. It does not keep out a process that you
  gave the URL to.
- **Same checks as before.** A provider chosen on the page must still pin a
  backend in the pool. Otherwise the call fails with `backend_unavailable`.

## Give one Claude Code session its own extension loadout

`QWEN_DEFAULT_EXTENSIONS` in the launching shell sets the extensions for one
Claude Code session. The supervisor inherits the shell's environment. `qwen_dispatch`
passes no extension options of its own, so a dispatch run loads the Claude Code session's
default:

```bash
QWEN_DISPATCH_ENABLE=1 \
  QWEN_AGENT_PROVIDERS='[{"id":"box","agentKind":"qwen-local","backend":"coder-box"}]' \
  QWEN_DEFAULT_EXTENSIONS='qwen-toolkit' \
  claude
```

The list is an exact set, not an addition. A Claude Code session that names only
`qwen-toolkit` gets that extension and no other, including no `nx` tools.
Names are checked against the supervisor's list of installed extensions. An
unknown name fails the spawn with `spawn_error`. After you install or remove an
extension during a Claude Code session, call `qwen_reload_extensions`.

**Install an extension default-off.** An installed extension is enabled by default.
Every Claude Code session that sets no list then loads it, including sessions of
other people on the same machine. To keep it installed but off by default, disable
it for all paths after you link it:

```jsonc
// ~/.qwen/extensions/extension-enablement.json
{ "qwen-toolkit": { "overrides": ["!/**"] } }
```

The entries in this file are exceptions for a directory. A plain glob enables
the extension, which the default already does. A glob that starts with `!`
disables it. `qwen extensions disable <name> --scope user` writes only
`!$HOME/*`, so directories outside your home stay enabled. To disable the
extension everywhere, write `!/**` yourself. `qwen extensions link` writes an
enable rule and asks for consent. It has no `--consent` flag. `install` has one.

A qwen session that names an extension explicitly still gets it. An explicit list
overrides the disable rule. This was measured on 2026-09-15 with `qwen-toolkit`
installed under `!/**`. A spawn with no extension options did not see the
toolkit's coding contract. A spawn that named it with `opts.extensions.only` did.
On 2026-09-16 the environment variable alone was tested. A Claude Code session
started with `QWEN_DEFAULT_EXTENSIONS='qwen-toolkit'` saw the contract with no
per-call options, and its spawns had no `nx` tools. This is why a dogfood run can
record a real `toolkit=<version>`.

## Manage extensions

Extensions are plugins for Qwen Code. They are installed on the **supervisor
host**, the machine where `npx qwen-agent-server` runs. They are not installed
on the inference backend. The supervisor runs the `qwen extensions` command for
each operation.

Five tools manage the lifecycle. Each one reloads the supervisor's list of
installed extensions on success. You do not need to call `qwen_reload_extensions`
after them.

**Gate.** A local path is always allowed. A git URL, an npm `@scope/name`, an
`owner/repo` shorthand, or a marketplace `url:name` is refused with
`remote_install_gated`. The refusal applies unless `QWEN_ALLOW_REMOTE_INSTALL=1`
is set in the supervisor's own environment. Set the variable where the
supervisor starts, and restart the supervisor. There is no per-call override.

```jsonc
// Local path. Allowed without any variable.
qwen_extension_install({ source: "/abs/path/to/my-extension" })
// → { argv, stdout, source: { type: "local", value: "/abs/path/to/my-extension" } }

// Git URL. Refused unless QWEN_ALLOW_REMOTE_INSTALL=1 is set on the supervisor.
qwen_extension_install({ source: "https://github.com/example/some-extension.git" })
// → { error: { code: "remote_install_gated", message: "... set QWEN_ALLOW_REMOTE_INSTALL=1 ..." } }

// Enable and disable take a scope: "user" or "workspace".
// The default is "user" for both. "system" and "systemdefaults" are refused.
qwen_extension_enable({ name: "serena" })                       // scope "user"
qwen_extension_enable({ name: "serena", scope: "workspace" })
qwen_extension_disable({ name: "serena", scope: "workspace" })
// → { argv, stdout, scope }

// Remove.
qwen_extension_remove({ name: "serena" })
// → { argv, stdout }

// Update. Omit names to update all installed extensions.
// The supervisor updates each extension one at a time, not with a bulk command.
// It reads each extension's install metadata first. If the metadata is missing
// or not recognised, that extension is refused. The remote gate applies to each one.
qwen_extension_update({})
qwen_extension_update({ names: ["serena"] })
// → { items: [{ name: "serena", status: "updated", argv, stdout }] }
//   or { name, status: "refused", reason }
//   or { name, status: "failed", reason }
```

Errors from the lifecycle tools have this shape:
`{ error: { code, message } }`. The code is `exec_failed` when the command fails
to run. The other codes come from the lifecycle checks, such as
`remote_install_gated`.

Use `qwen_reload_extensions` only when someone edited
`~/.qwen/extensions/extension-enablement.json` by hand, outside the supervisor.
Its result is `{ size, names }`: the number of extensions and their names.

The `/qwen-stack:extensions` skill wraps these tools in a table, with the same
error handling. Use the skill from the CLI. Call the tools directly from your
own application.

## Set a budget for qwen sessions

If a long task fails with `ECONNRESET`, the model overran its context window and
the backend crashed before the budget stopped the run. Set a cap:

```jsonc
{
  "session_budget": {
    "max_context_tokens": 111000,   // estimate: characters / 4. 0 means no cap.
    "max_tool_calls": 0             // 0 means unlimited.
  }
}
```

You can also set the cap for one call with `opts`, or with
`/qwen-stack:budget set --max-context-tokens N --max-tool-calls M`. The value is
taken from the first source that sets it, in this order:

1. The call's `opts`.
2. The environment.
3. The config file.
4. `floor(0.85 × backend.ctx_size)`.
5. The built-in value, 111000.

When a cap is reached, the qwen session goes to `state: "error"` with
`error.code: "context_exceeded"`. The message gives both counters. The events
`context_pressure` fire at 50, 75, and 90 percent. Use them as the signal to ask
the model to finish.

## Give one qwen session its own tools and subagents

`qwen_spawn` and `qwen_oneshot` can give the agent extra MCP servers and subagent
definitions. These apply to one qwen session only. You do not need an extension
installed on the host. The supervisor passes them to the Qwen Code agent when the
qwen session starts.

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

Two rules:

- **`agents` need `allow_subagents: true`.** Without it, the `agent` tool is left
  out, so the definitions have no effect. The supervisor logs
  `agents_without_allow_subagents`.
- **`mcpServers` is trusted input.** A stdio server's `command` starts when the
  qwen session starts in the SDK. That is before any tool call. The permission mode and
  `write_authority` do not apply to it. A read-only qwen session that has a stdio
  server is not read-only. Pass only servers that you trust. The in-process
  `type: "sdk"` form is refused at the tool boundary, because it cannot cross
  MCP. Use stdio, SSE, or HTTP.

`codeIntel` is the ready-made version of this for code navigation.

## Give a qwen session code intelligence (codeIntel)

A model that works across files wastes turns on grep and on whole files. Set
`codeIntel: true`. The agent then gets a symbol graph from a language server:

```jsonc
qwen_spawn({
  task: "Find every caller of chooseBackend and summarize how each uses the result",
  opts: {
    backend: "glm-openrouter",
    cwd: "/abs/path/to/repo",   // the tree that agent-lsp indexes
    codeIntel: true
  }
})
```

Before the qwen session starts, the supervisor adds three things. You write none of them:

1. An **agent-lsp** MCP server, started with `uvx agent-lsp` over stdio, under the
   reserved key `agent-lsp`. It is limited to ten read-only navigation tools:
   `start_lsp`, `list_symbols`, `find_symbol`, `find_references`, `find_callers`,
   `inspect_symbol`, `explore_symbol`, `go_to_definition`, `get_symbol_source`,
   and `get_diagnostics`.
2. A block of guidance in the system prompt. It explains the output format of
   agent-lsp.
3. A `max_tool_calls` of 12, if you did not set one. A value that you set always
   wins, including `0`, which means no limit.

**The tool limit is enforced.** agent-lsp offers about 65 tools. The supervisor
applies the list at discovery time, so the model sees only the ten above. This
was checked against the SDK and a live qwen session (RDR-014 RF-4).

**The output is a symbol graph, not `file:line`.** Each line looks like
`@NNN <kind> <name> SCORE lsp_resolved`. The file paths are on the graph nodes.
The guidance tells the agent to use `find_symbol`, `go_to_definition`, or
`get_symbol_source` for locations. The example in
[`config/coprocessor-pool-codeintel.example.json`](../config/coprocessor-pool-codeintel.example.json)
shows a full payload.

**When to use it.** Use it for TypeScript and other multi-file tasks that need
navigation across files. Leave it off for an edit within one file, or for work
that is not code. It adds a process and ten tools to the surface. A
`max_tool_calls` of 12 is a reasonable default. Raise it for a large refactor.

**Set `cwd` to the project root.** The language server finds the project from a
build manifest: `package.json` with `tsconfig.json`, `go.mod`, `Cargo.toml`,
`pyproject.toml`, and others. In a monorepo whose root has no manifest, set `cwd`
to the subdirectory that has one. The guidance tells the agent to call `start_lsp`
first, with `root_dir` set to the directory of the manifest and a
`ready_timeout_seconds`. If workspace search returns "No Project", the agent
opens one file with `list_symbols` and tries again. A wrong root makes the agent
fall back to grep (RDR-014 follow-up).

**Caller wins.** If you pass your own `agent-lsp` entry in `opts.mcpServers`, the
supervisor keeps your entry. It logs a `codeintel_lsp_key_present` warning and
leaves out its guidance, because the guidance describes the default tools. The
`max_tool_calls` default still applies unless you set one.

**Prerequisite.** `uvx` (from [uv](https://docs.astral.sh/uv/)) and `agent-lsp` must
be on the **coprocessor host**. The supervisor does not install them. Install
with `uvx agent-lsp` or `pip install agent-lsp`. Check the language servers with
`agent-lsp doctor`. If the tools are missing, the spawn still starts, because the
supervisor does not check MCP servers. The SDK reports the failure inside the
qwen session: the `agent-lsp` tools do not appear, and the agent says it cannot
navigate. Other backends and the rest of the spawn are not affected. To tell this
apart from a routing or credential failure, check that the qwen session started and
that only the `mcp__agent-lsp__*` tools are missing.

**Security.** `codeIntel: true` starts `uvx agent-lsp` when the qwen session
starts in the SDK. That is before any tool call, whatever `write_authority` says. Treat it
as trusted input. The supervisor does not sandbox it (inherited RDR-013 trust
model).

### Language server lifecycle across qwen sessions

TypeScript and Go servers can be reused between spawns. Java servers cannot.

- **TypeScript and Go.** agent-lsp keeps one daemon per root and language. The
  daemon outlives the qwen session. A second `codeIntel` spawn on the same root gets
  warm lookups without more setup. A daemon stops itself after about 30 minutes
  idle, so the number of daemons is bounded. One `tsserver` uses about 88 MB per
  root. The supervisor does not touch the agent-lsp process tree. Stopping the
  daemons would remove the reuse. See
  [RDR-015](rdr/RDR-015-codeintel-agent-lsp-daemon-lifecycle.md).
- **Java (jdtls).** There is no reuse. Each spawn starts its own jdtls process.
  It stops at the end of the spawn, and every Java spawn pays a cold index.
- **Java cache.** agent-lsp writes a symbol cache to `.agent-lsp/cache.db.gz` in
  the repository. Run one `codeIntel` spawn against the repository so the cache
  exists. Whether to commit the file is a decision for each repository.
- **Concurrency for Java.** Each concurrent Java spawn holds its own jdtls, about
  0.8 to 2 GB, and about 2 GB on a large Maven repository. The supervisor does not
  cap the number. Keep the count times 2 GB within the memory left after the served
  model. For example, on a 128 GB Mac that serves a model of about 42 GB. No cap
  exists yet. A future decision record may add one.

These numbers come from agent-lsp 0.15.0 and jdtls 1.57.0. They are not a contract.
Measure again after an upgrade.

## Read the operate tools

These tools return state. They do not change it, except for the extension tools
and the settings page.

### qwen_backends

Returns one entry per backend in the pool, as a JSON array.

```jsonc
[{
  "id": "coder-box",
  "url": "http://qwentescence:1235/v1",
  "model": "…",
  "tier": "local",
  "capacity": "heavy",
  "healthy": true,                  // true, false, or null
  "active_sessions": 0,             // qwen sessions in the pool that use this backend
  "modality": "text",               // only when set in the config
  "pin_only": false,                // only when set in the config
  "expected_build": "b11541"        // only when set in the config
}]
```

Use it to check that a new backend is in the pool, and to see which backend is
unhealthy. The router does not pick a backend whose `healthy` is `false`.

### qwen_sessions

Returns one entry per live qwen session in the pool, as a JSON array:

```jsonc
[{
  "task_id": "…",
  "backend_id": "coder-box",
  "state": "running",               // running, idle, complete, or error
  "last_polled_at": 1764460800000,  // milliseconds since the epoch
  "turns_completed": 4,
  "budget": { "est_tokens": 1200, "max_tokens": 111000, "tool_calls": 3, "max_tool_calls": 0 }
}]
```

A qwen session whose `last_polled_at` is old may have been left without a poll.
Stop it with `qwen_stop`.

### qwen_settings

Returns `{ url, state }`. The `url` opens the settings page. The `state` holds the
effective settings. Among them are `dispatchEnabled`, `providers`,
`defaultExtensions`, and `backends`. The call changes nothing. See
[Use the settings page](#use-the-settings-page).

### qwen_extensions

Returns one entry per installed extension, as a JSON array. It returns `[]`
when the Qwen Code binary is not set, or when the list command fails.

```jsonc
[{
  "name": "qwen-toolkit",
  "version": "…",
  "enabled_workspace": true,        // ✓ gives true, ✗ gives false, absent gives neither
  "enabled_user": true,
  "path": "…",
  "source": "…",
  "context_files": ["QWEN.md"],
  "commands": [],
  "skills": [],
  "agents": [],
  "mcp_servers": []
}]
```

Fields that the list output does not show are left out. Use this tool to check
which extensions a qwen session can load. For the operations, see
[Manage extensions](#manage-extensions).

## Use the stack from your own application

The supervisor is the one place where the router runs. Your application can use
it in two ways.

1. **Hot path, direct to the backend.** For schema-bounded calls and long
   extraction, you can skip the supervisor. POST an OpenAI-compatible request
   to the backend's `/v1` URL from your own HTTP client. This is the lowest
   latency. You give up pooling and cache affinity. A stateless call does not
   need either.
2. **Agentic path, through `qwen_dispatch`.** Dispatch is off until a Claude Code
   Claude Code session enables it. See [Dispatch a repo task](#dispatch-a-repo-task). Call the
   MCP tool with a `prompt`, a `worktree` or a `repo`, and a `base_commit`. You get
   back `Artifact[]` with `patch` or `value` kinds. The wire shape is published
   and tested. See the [dispatch operator contract](contracts/qwen-dispatch-operator-contract.md)
   and [Architecture](ARCHITECTURE.md#how-the-dispatch-contract-is-built-in-layers).

> **Raw MCP over stdio.** The supervisor writes its logs to **stderr**. Stdout
> carries only JSON-RPC frames. A client that rejects any other text on stdout,
> such as the strict Python MCP SDK, works with every published build.

## Troubleshooting

Start with `/qwen-stack:status`. It shows process state, build freshness, the
health of each backend, and the environment overrides in one view. The error
codes say what failed. The cases below are the ones where the cause is not clear
from the message.

- **Supervisor exits at start, or no `qwen_*` tools appear.** Claude Code lists
  the qwen-stack MCP server as failed. The supervisor's stderr shows
  `QWEN_REAL_BIN unset and 'qwen' not on PATH — install Qwen Code or set QWEN_REAL_BIN`.
  Fix it in one of two ways:
  1. Install the CLI with `npm install -g @qwen-code/qwen-code`.
  2. Or set `QWEN_REAL_BIN` to the absolute path of the `qwen` binary, in the
     environment that starts Claude Code.

  Then restart Claude Code. The [install steps](../README.md#install) cover the
  same check.
- **A qwen session is `idle` and looks stuck.** It is not stuck. The turn is done,
  and the model often asked a question in plain text. Read the `last_message` and
  reply with `qwen_send`.
- **`ECONNRESET` in the middle of a task.** The context overran and the backend
  crashed before the budget stopped the run. Lower `max_context_tokens` so that
  the clean `context_exceeded` error comes first. Also make sure the backend sets
  `ctx_size`.
- **A config edit has no effect.** Either an environment variable overrides the
  file (`/qwen-stack:status` shows this), or the edit applies only to new qwen
  sessions. The qwen session you are watching may have started earlier, and it
  keeps its backend.
- **A backend is `healthy: false` after a server change.** If the backend sets
  `expected_build`, the health check fails when the server reports a different
  build. Update `expected_build` in `config.json` to the new build, or revert the
  server.
- **`dispatch_not_enabled`.** Dispatch is off in this Claude Code session. Start
  Claude Code with `QWEN_DISPATCH_ENABLE=1`, or enable it on the settings page
  (`/qwen-stack:dispatch`).
- **`backend_unavailable` on a dispatch or pinned call.** The pinned backend is
  not in the pool. Check the `id` against `qwen_backends`.
- **"No backend available" for an unpinned call.** Every backend that the router
  may use is unhealthy or excluded. If the error names `pin_only` backends, pin
  one with `opts.backend`, or use a role.
- **`remote_install_gated`.** The extension source is remote. Set
  `QWEN_ALLOW_REMOTE_INSTALL=1` on the supervisor, or install from a local path.
- **`codeIntel: true` but no `mcp__agent-lsp__*` tools.** `uvx` or `agent-lsp` is
  missing on the coprocessor host. The spawn still starts. Install with
  `uvx agent-lsp` and check with `agent-lsp doctor`. If the qwen session did not
  start, the cause is routing or credentials, not agent-lsp.

---

## For operators of our own hosts

The recipes in this part apply to the hosts that the project operators run. They
need local access, services, or keys that a typical user does not have. Each one
names the host or the tool it depends on. The operating notes for the box and the
Mac keepalives are in [Development and operations](DEVELOPMENT.md).

The project uses `bd` (beads), an issue tracker, for its work items. A bead is one
`bd` issue.

### Record a dispatched task

The battery measures the toolkit on fixed tasks. This record shows how dispatch
does on real work, so that the evidence is kept.

1. **Label.** Give any `bd` issue whose work was done by a dispatch (`qwen_dispatch`,
   or the `qwen-relay` agent) the label `qwen-dogfood`:
   `bd label add <id> qwen-dogfood`. List them with `bd list --label qwen-dogfood`.
2. **Outcome.** When the work is complete, the orchestrating Claude Code session
   adds one line with `bd note <id> "<line>"`. The orchestrating Claude Code
   session is Claude, not Qwen and not the relay. The format is:

   ```text
   qwen-dogfood: family=<debug|implement-tdd|docs-explain|other> outcome=<accepted-as-is|accepted-with-edits|rejected> toolkit=<version|none> backend=<backend id> wall=<minutes> turns=<n|?> wrong=<what went wrong>
   ```

   `wrong=` is the last field and runs to the end of the line. It is required.
   For `accepted-with-edits` or `rejected`, it must say what was edited or what
   failed. `wrong=none` is allowed only with `accepted-as-is`. `turns` comes from
   the dispatch result. Write `?` when the relay did not report it.
3. **Toolkit version.** `toolkit=` is the `version` in the qwen-toolkit manifest
   (`qwen-extension.json`) that the dispatch loaded, or `none`. Do not assume the
   version from `main`. Run `qwen extensions list` in the dispatch's worktree.
   Check that `qwen-toolkit` is listed and enabled. The file
   `~/.qwen/extensions/extension-enablement.json` shows enablement, but it does
   not show the scope. A link install loads whatever its linked checkout holds.
   A link that points at the wrong checkout gives no toolkit, and gives no error.
4. **Feedback.** When the same cause appears in `wrong=` on two or more records,
   fix it in the toolkit's `QWEN.md` contract or its agents. Any change to those
   files is a toolkit revision. Bump `version` in
   `extensions/qwen-toolkit/qwen-extension.json` in the same commit. Then run the
   battery (`extensions/qwen-toolkit/battery/`, see its README) before relying on
   the new revision.

This is manual on purpose. Automate a step only when enough records show that the
manual step is the bottleneck.

### Recipe: hand a coding task to DeepSeek in DeepSeek Harness (dsh)

Routing DeepSeek coding work through DeepSeek Harness (`dsh`) was suspended on
2026-11-15. Use this recipe only when you want dsh by name.

The routing rested on one battery. Its dsh arm had fetched the merged solutions
from GitHub. In that battery, four merged tasks were replayed from their base
commit and scored with the tests that their PRs added. The battery had 20 runs:
one per task and arm, except one task, which had two. DeepSeek v4.1-flash in dsh
gained a mean of 7.4 tests over the no-op floor. The same model in Claude Code
gained 0.4 to 1.4. Most of the gap came from two of the four tasks. On one of
those tasks the Claude Code arms also broke tests that already passed. The two dsh
runs on the other task scored +5 and +0. dsh sends no reasoning-effort setting
and used about three times as much thinking per run, so the harness and the
reasoning budget were not separated. dsh cost 1.5 to 2 times as much per run
(USD 0.02 to 0.05). DeepSeek through `qwen_dispatch` was not measured.

The battery was run again on 2026-11-15, with every arm in an allow-list sandbox.
The network reached only the local proxy. There were 32 runs, two per task
and arm. dsh gained -0.50 tests over the floor. The best Claude Code arm gained
+0.50. dsh tried to fetch from upstream in 7 of 8 runs. Do not run dsh against
a repository whose answers are online, unless the network is isolated. The
supervisor's DeepSeek backends remain available for `qwen_chat` and for pinned
calls.

Running a dsh run:

`scripts/dsh/dsh-run.sh WORKTREE TASK_FILE [OUTDIR]` runs one headless dsh
run in a linked worktree. It prints one JSON line with `turns`, `is_error`,
`usage` (with `cost` in USD), `result`, and `outdir`. It exits with 1 when
`is_error` is true. It needs DeepSeek Harness in `/Applications` (or `DSH_BIN`)
and `timeout` from coreutils.

- The model is reached through `scripts/dsh/dsh-pin-proxy.py`. That is a loopback
  proxy to OpenRouter's Anthropic-format endpoint. It pins routing to
  `DSH_PROVIDER` (default `DeepInfra`, no fallbacks). It forces the model to
  `DSH_MODEL`. It forwards only `POST /v1/messages` and `GET /v1/models`, so
  nothing reaches a model or account endpoint that is not pinned. It writes the
  usage, cost, and serving provider of each request to `OUTDIR/usage.jsonl`. It
  never writes request bodies or keys.
- The OpenRouter key goes only to the proxy, on stdin. dsh gets a dummy key. The
  run's shell has no OpenRouter variable (checked 2026-10-19). That does not
  keep the key from the run. The run executes as you. If the key is in the
  Keychain item `ds-openrouter`, a command in the run can probably read it
  with `security`, as the launcher does. Use a key with a spending limit.
- The launcher runs dsh in `workspace-write` mode, whatever the caller's
  environment says. It uses a private `TMPDIR` and telemetry is off. Writes go
  only to the worktree, `/tmp`, and that temp directory. Reads and network are
  not restricted. Whatever dsh reads goes to OpenRouter and to the pinned
  provider. In headless mode, an escalation request fails closed (checked
  2026-10-19).
- The launcher refuses the main checkout. It also refuses an `OUTDIR` inside the
  worktree or in a temp directory. The default `OUTDIR` is under
  `~/.cache/dsh-run`.
- When a run ends or times out, the launcher kills dsh's process group. Then
  `scripts/dsh/reap.py` kills orphaned processes. These are jobs that started
  during the run and whose working directory is in the worktree or dsh's temp
  directory. The JSON lists them under `reaped`, and `reap_error` if the check
  failed. A job that changed its working directory elsewhere is not found. Nothing
  is reaped if the launcher itself is killed with SIGKILL. Shells and editors
  that you open in the worktree have a live parent, and are left alone.
- The key comes from `OPENROUTER_API_KEY` or from the Keychain item `ds-openrouter`.
  `DSH_MODEL` picks the model (default `deepseek/deepseek-v4.1-flash-1017`).
  `DSH_TIMEOUT` sets the wall limit in seconds (default 1500).

From a Claude Code session, the `dsh-relay` agent wraps the launcher, the way
`qwen-relay` wraps `qwen_dispatch`. The caller creates the worktree outside
`/tmp`. The agent runs one dsh run. `scripts/dsh/relay-check.py` builds the patch,
checks its scope, and runs an optional test command. The caller reviews the
patch and applies it. The test command runs under `scripts/dsh/test-sandbox.sb`.
That sandbox writes only to the worktree, temp, and the tool caches. The key is
not given to the command. The command still runs model-written code before
review. The agent caps a run at 570 s. For longer work, run `dsh-run.sh`
directly. Offline tests: `/bin/bash scripts/dsh/tests/test-dsh-run.sh`.

### Recipe: run Claude Code on Kimi K3.1 Pro

`scripts/kimi/kimi` runs the `claude` CLI against OpenRouter's Anthropic-format
endpoint. Every model role (opus, sonnet, fable, haiku, and subagents) is set to
`moonshotai/kimi-k3.1-pro`. Arguments go to `claude` unchanged. So `kimi`,
`kimi -c`, and `kimi -p "task"` work as they do with `claude`. Link it onto your
PATH once: `ln -sf "$PWD/scripts/kimi/kimi" ~/.local/bin/kimi`.

The Claude Code session uses your normal `~/.claude`: settings, plugins, hooks,
memory, and the mailbox. Like the `claude` shell function, the launcher adds
`--channels plugin:conexus@nexus-plugins`. It names the Claude Code session
`kimi_<dir>_<hex>`. The name has no hyphen, so the close gates do not read it as
an issue id. The launcher does this unless you pass `-n` or `-p`. To move an
existing Claude Code session onto Kimi, resume it with `kimi --resume <id>`.
Resuming it with `claude` sends the Kimi model name to Anthropic, and that fails.
The OpenRouter token takes precedence over the claude.ai login, so the claude.ai
connectors are off in this Claude Code session. On 2026-10-23 a headless run with an Explore
subagent sent all of its requests to Kimi, and none went to Anthropic.

- Moonshot is the only provider. It serves mxfp4 weights at USD 2 and 10 per
  million input and output tokens. The `highspeed` tier costs twice that. The
  context window is 1M. The script adds the `[1m]` suffix, which tells Claude
  Code to use the full 1M. `KIMI_CONTEXT_1M=0` leaves it out. Auto-compact runs at
  250K tokens, not near 1M. The script sets `CLAUDE_CODE_AUTO_COMPACT_WINDOW`
  from `KIMI_COMPACT_WINDOW` (default `250000`, range 100k to 1M). On 2026-10-23
  a Claude Code session that grew to 330 to 580K tokens cost about USD 0.12 per request, with
  97% cache reads. It spent USD 37 in six hours.
- Kimi works only in a Claude Code session that `kimi` started. The endpoint is
  fixed at launch. Choosing the Kimi model with `/model` in a Claude Code session
  that `claude` started sends the request to Anthropic, and that fails with
  `model_not_found`. `/model` also saves the choice as the default in the shared
  `~/.claude/settings.json`. A Kimi name there breaks new Claude Code sessions
  started with `claude`. In a Claude Code session that `kimi` started there is
  nothing to choose, because every role is already Kimi.
- Claude Code's `total_cost_usd` is an estimate for models other than Claude. Read
  the real cost on the OpenRouter activity page.
- The key comes from `OPENROUTER_API_KEY`. If that is not set, from the Keychain
  item `kimi-openrouter`. If that is not set, from `ds-openrouter`. Give Kimi its
  own key. One turn at about 380K prompt tokens costs about USD 0.76 uncached. On
  the shared `ds-openrouter` key, a long Claude Code session spent the limit that
  dsh and the supervisor's OpenRouter backends depend on. That happened on
  2026-10-23. Add a key with `security add-generic-password -a "$USER" -s kimi-openrouter -w`.
  The key is in the Claude Code session's environment as `ANTHROPIC_AUTH_TOKEN`,
  so the shell of that Claude Code session can read it (checked 2026-10-23). Use a key with a spending limit.
- Kimi has not been run through the bead-replay battery. Its quality in this
  harness is not measured.

### Recipe: the inkling-mac slot (off by default)

The inkling-mac slot is an optional model server on the Mac. It serves Inkling 2
Mini on port 8086 through the phlegethon engine. It is `pin_only` and off by
default. The full runbook is in
[The inkling-mac slot](DEVELOPMENT.md#the-inkling-mac-slot).
