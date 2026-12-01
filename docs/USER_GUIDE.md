# User Guide

This guide gives recipes for each kind of task. Each recipe shows the call and
what comes back. The guide assumes that the stack is installed and that at
least one backend is healthy. If not, follow the [install steps in the
README](../README.md#install) and check with `/qwen-stack:status`.

For the design, read the [Architecture](ARCHITECTURE.md). For building,
testing, and releasing, read [Development and operations](DEVELOPMENT.md).

## Terms

These terms have one meaning each in this guide.

| Term | Meaning |
|---|---|
| Supervisor | The `qwen-agent-server` process. Claude Code starts one per session. It exposes the `qwen_*` tools. |
| Backend | One OpenAI-compatible endpoint with one model. Set in `config.json`. |
| Pool | The backends the supervisor can choose from for an unpinned call. |
| Pin | A caller names one backend by `id`. The supervisor uses that backend. |
| Session | A stateful run started by `qwen_spawn`. It has a `task_id`. |
| Dispatch | An agentic run on a repo. Started by `qwen_dispatch`. It is off until a session turns it on. |
| Provider | A dispatch setting that says how a dispatch run starts. It can pin a backend. |
| Manifest | `models/MANIFEST.json`. It lists every model file and runtime that a backend may serve. |

## Choose a shape of work

The `qwen_*` tools come in four shapes. Choose by the shape of the task.

| Shape | Tools | Use when |
|---|---|---|
| Stateful session | `qwen_spawn` · `qwen_poll` · `qwen_send` · `qwen_stop` | Many turns, and the context must stay. For example, a coding task you watch. |
| One-shot | `qwen_oneshot` · `qwen_oneshot_vision` | One request and one answer, optionally with a JSON schema. For example, extraction, classification, or OCR. |
| Direct modality | `qwen_chat` · `qwen_embed` · `qwen_rerank` · `qwen_tokenize` | One call to a named endpoint. No agent loop. |
| Agentic dispatch | `qwen_dispatch` | A one-shot agent run that edits a repo. Off until the session turns it on. |

In Claude Code you seldom call these tools by hand. You ask Claude to delegate
the work, and Claude picks the tool. The recipes below show the underlying call,
so you know what to ask for.

The operate tools (`qwen_backends`, `qwen_sessions`, `qwen_settings`,
`qwen_extensions`, and the extension tools) are described in
[Read the operate tools](#read-the-operate-tools).

## Delegate a multi-turn task

A session runs in the background. `qwen_spawn` returns a `task_id` at once. Poll
until the session is finished. Answer a question with `qwen_send`. Then stop the
session.

```mermaid
sequenceDiagram
  participant You as Caller (Claude)
  participant Sup as Supervisor
  participant Qwen as Backend
  You->>Sup: qwen_spawn({task})
  Sup-->>You: {task_id, chosen_backend}
  loop until state is complete or error
    You->>Sup: qwen_poll({task_id, opts:{since}})
    Sup->>Qwen: (inference runs)
    Sup-->>You: {state, recent_events, latest_event_id, budget}
  end
  opt state is idle (model asked a question)
    You->>Sup: qwen_send({task_id, message})
  end
  You->>Sup: qwen_stop({task_id})
```

A session has one of four states:

| State | Meaning |
|---|---|
| `running` | The model is working. |
| `idle` | The model ended a turn and waits for input. This is not the end. |
| `complete` | The task is done. This is a final state. |
| `error` | The session failed. This is a final state. |

Practical notes:

1. Poll with the last `latest_event_id` as `opts.since`. Each poll then returns
   only new events.
2. An `idle` session is not finished. The model often asks a question in plain
   text. The supervisor does not give the inner model a question tool. Read the
   last message and reply with `qwen_send`.
3. Each poll returns `budget: { est_tokens, max_tokens, tool_calls,
   max_tool_calls }`. If `est_tokens` nears `max_tokens`, ask the model to finish.
   See [Set a session budget](#set-a-session-budget).
4. `qwen_stop` is safe to repeat. Stopping an unknown `task_id` returns
   `{ ack: false }`. It does not return an error.

To see every live session, call `qwen_sessions`. See
[Read the operate tools](#read-the-operate-tools).

## Get structured JSON from one call

Use `qwen_oneshot` with a JSON schema for bulk extraction. The call starts a
session, waits for the answer, parses it, retries if the parse fails, and stops
the session. From the caller's side it is one call.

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
model must have a vision projector loaded. Check that `GET /v1/models` lists
`multimodal` in `capabilities`. A `llama-server` backend needs `--mmproj <file>`.
The file comes from the same repository as the model weights.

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

These are direct calls with no agent loop.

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

## Add and pool backends

Backends are data, not code. You add one by editing
`~/.qwen-coprocessor-stack/config.json`. The supervisor health-checks each
backend and includes it in the pool. You do not restart the supervisor. The
change applies to the next spawn.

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

Manage the file with the slash commands. Each command edits the file in place.

| Command | Does |
|---|---|
| `/qwen-stack:status` | Shows process state, build freshness, the health of each backend, env overrides, and red flags. |
| `/qwen-stack:backends list \| add \| remove \| test` | Lists, adds, removes, or tests backends. |
| `/qwen-stack:defaults list \| set <a,b,c> \| set --none \| clear` | Sets the default extension list for new sessions. |
| `/qwen-stack:budget list \| set […] \| clear [field]` | Sets the session budget caps. |
| `/qwen-stack:dispatch` | Opens this session's settings page. See [Turn dispatch on](#turn-dispatch-on). |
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
| `capacity` | `fast` or `heavy`. The router estimates the size of each task from its prompt and a few keywords, and prefers a backend with the matching capacity. If no backend of that kind is healthy, it falls back to local. |
| `weight` | The share within a tier and capacity group, used for weighted round-robin. A weight of 0 is set to 1. |
| `ctx_size` | The context window in tokens. Used for the budget. |
| `roles` | Labels for explicit routing, such as `["code"]`. A caller can route by role instead of by pin. |
| `expected_build` | Text that must appear in the server's reported build string (`/props` `build_info`). If it does not, the health check reports the backend unhealthy. Use it when a server build change would silently change behaviour. |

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
- **Extra headers work only on direct HTTP tools.** `headers` (for example the
  OpenRouter attribution headers `HTTP-Referer` and `X-Title`) are sent by
  `qwen_chat`, `qwen_oneshot_vision`, `qwen_embed`, `qwen_rerank`, and
  `qwen_tokenize`. They are not sent on the agent path (`qwen_spawn` and
  `qwen_oneshot`). The SDK has no channel for request headers, so the supervisor
  logs `agentic_headers_not_forwarded` once per backend. OpenRouter works without
  the headers.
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
   backend a role that no pooled backend has, here `deepseek` and not `code`.
   Two backends that share a role take turns. Pin by `id` to choose one.
   `qwen_spawn` and `qwen_oneshot` take no role.
3. **Make it a dispatch provider.** Pin the provider's `backend` in
   `QWEN_AGENT_PROVIDERS`, or tick the backend on the settings page. See
   [Turn dispatch on](#turn-dispatch-on).

The DeepSeek and GLM entries in
[`config/coprocessor-pool-openrouter.example.json`](../config/coprocessor-pool-openrouter.example.json)
are `pin_only`. They are reasoning models, so set a generous `max_tokens`.

## Dispatch a repo task

`qwen_dispatch` runs one agent on a repo. The agent edits files in a worktree.
The call returns the changes as typed artifacts. You can review them and apply
them yourself. The wire shape is in the
[dispatch operator contract](contracts/qwen-dispatch-operator-contract.md).

Dispatch is off by default. A session turns it on in one of two ways.

### Turn dispatch on

```mermaid
flowchart TD
  ENV["Launch env: QWEN_DISPATCH_ENABLE=1"]
  PAGE["Settings page: dispatch on<br/>(/qwen-stack:dispatch)"]
  GATE{"Dispatch enabled<br/>for this session?"}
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

The diagram follows one dispatch call. The steps are checked in this order: the
gate, the provider, the backend, the worktree, the run, and the harvest.

1. **Launch env.** Start Claude Code with the variables set. The supervisor
   inherits the environment of the shell that starts it. Only that session is
   affected:

   ```bash
   QWEN_DISPATCH_ENABLE=1 \
     QWEN_AGENT_PROVIDERS='[{"id":"box","agentKind":"qwen-local","backend":"coder-box"}]' \
     claude
   ```

2. **Settings page.** From a running session, type `/qwen-stack:dispatch`, or ask
   Claude to call `qwen_settings`. See [Use the settings page](#use-the-settings-page).

Other sessions on the same machine see `dispatch_not_enabled`.

Rules for providers:

- A provider says how a dispatch run starts. It has an `id`, an `agentKind`
  (for example `qwen-local`), and an optional `backend` pin.
- Pin the backend in the provider. Without a pin, each run takes a turn in the
  weighted round-robin over backends that are not `pin_only`. The supervisor logs
  `dispatch_backend_unpinned` when this happens. A `pin_only` backend is never in
  that rotation, so a paid backend stays out of dispatch unless a provider pins it.
- A pin that names a backend not in the pool fails with `backend_unavailable`.
- For two backends in one session, declare two providers. Choose one with
  `provider_id`.
- **Do not put providers in `config.json`.** Every session reads that file. The
  dispatch gate is checked before the provider lookup, so a provider in the file
  cannot turn dispatch on anyway. Declare providers in the launch environment or
  on the settings page.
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
| `completed` | The run ended and produced its artifacts. |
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
does the same job from inside a running session. Type `/qwen-stack:dispatch`, or
ask Claude to call `qwen_settings`. The call returns a URL. Open the URL in your
browser. On the page you can:

- turn `qwen_dispatch` on or off for this session, or leave it to the launch
  environment;
- tick the backends that dispatch may use. Backends marked `pin_only` are labelled
  and can be ticked. Each ticked text backend becomes a provider that pins that
  backend. If you tick none, the providers come from `QWEN_AGENT_PROVIDERS` as
  before;
- choose the default extension loadout for the session from the installed list,
  or leave the default. The choice replaces `QWEN_DEFAULT_EXTENSIONS` and the
  `default_extensions` config field for this session. It applies to every spawn
  that does not pass `opts.extensions`, not only to dispatch;
- see the live health of each backend, and what the launch environment says.

What the page is and is not:

- **Per session and in memory.** The settings live in this session's
  supervisor. Nothing is written to `config.json` or to any other file. Other
  sessions are not affected. A new `claude` resets the settings. When the page
  has set nothing, the environment variables work as before.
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

### Record a dispatched task

The battery measures the toolkit on fixed tasks. This record shows how dispatch
does on real work, so that the evidence is kept.

1. **Label.** Give any bead whose work was done by a dispatch (`qwen_dispatch`,
   or the `qwen-relay` agent) the label `qwen-dogfood`:
   `bd label add <id> qwen-dogfood`. List them with `bd list --label qwen-dogfood`.
2. **Outcome.** When the work is complete, the orchestrating Claude session adds
   one line with `bd note <id> "<line>"`. The session is Claude, not Qwen and
   not the relay. The format is:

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

## Give one session its own extension loadout

`QWEN_DEFAULT_EXTENSIONS` in the launching shell sets the extensions for one
session. The supervisor inherits the shell's environment. `qwen_dispatch` passes
no extension options of its own, so a dispatch run loads the session's default:

```bash
QWEN_DISPATCH_ENABLE=1 \
  QWEN_AGENT_PROVIDERS='[{"id":"box","agentKind":"qwen-local","backend":"coder-box"}]' \
  QWEN_DEFAULT_EXTENSIONS='qwen-toolkit' \
  claude
```

The list is an exact set, not an addition. A session that names only
`qwen-toolkit` gets that extension and no other, including no `nx` tools.
Names are checked against the supervisor's list of installed extensions. An
unknown name fails the spawn with `spawn_error`. After you install or remove an
extension during a session, call `qwen_reload_extensions`.

**Install an extension default-off.** An installed extension is enabled by default.
Every session that sets no list then loads it, including sessions of other
people on the same machine. To keep it installed but off by default, disable it
for all paths after you link it:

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

A session that names an extension explicitly still gets it. An explicit list
overrides the disable rule. This was measured on 2026-09-15 with `qwen-toolkit`
installed under `!/**`. A spawn with no extension options did not see the
toolkit's coding contract. A spawn that named it with `opts.extensions.only` did.
On 2026-09-16 the environment variable alone was tested. A session started with
`QWEN_DEFAULT_EXTENSIONS='qwen-toolkit'` saw the contract with no per-call
options, and its spawns had no `nx` tools. This is why a dogfood run can record
a real `toolkit=<version>`.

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

## Set a session budget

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

When a cap is reached, the session goes to `state: "error"` with
`error.code: "context_exceeded"`. The message gives both counters. The events
`context_pressure` fire at 50, 75, and 90 percent. Use them as the signal to ask
the model to finish.

## Give a spawn its own tools and subagents

`qwen_spawn` and `qwen_oneshot` can give the agent extra MCP servers and subagent
definitions. These apply to one spawn only. You do not need an extension installed
on the host. The supervisor passes them to the Qwen Code agent when the session
starts.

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
  SDK session starts. That is before any tool call. The permission mode and
  `write_authority` do not apply to it. A read-only spawn that has a stdio server
  is not read-only. Pass only servers that you trust. The in-process
  `type: "sdk"` form is refused at the tool boundary, because it cannot cross
  MCP. Use stdio, SSE, or HTTP.

`codeIntel` is the ready-made version of this for code navigation.

## Give a coprocessor code intelligence (codeIntel)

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

Before the session starts, the supervisor adds three things. You write none of them:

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
was checked against the SDK and a live spawn (RDR-014 RF-4).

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
fall back to grep (RDR-014 follow-up, bead `14t`).

**Caller wins.** If you pass your own `agent-lsp` entry in `opts.mcpServers`, the
supervisor keeps your entry. It logs a `codeintel_lsp_key_present` warning and
leaves out its guidance, because the guidance describes the default tools. The
`max_tool_calls` default still applies unless you set one.

**Prerequisite.** `uvx` (from [uv](https://docs.astral.sh/uv/)) and `agent-lsp` must
be on the **coprocessor host**. The supervisor does not install them. Install
with `uvx agent-lsp` or `pip install agent-lsp`. Check the language servers with
`agent-lsp doctor`. If the tools are missing, the spawn still starts, because the
supervisor does not check MCP servers. The SDK reports the failure inside the
session: the `agent-lsp` tools do not appear, and the agent says it cannot
navigate. Other backends and the rest of the spawn are not affected. To tell this
apart from a routing or credential failure, check that the session started and
that only the `mcp__agent-lsp__*` tools are missing.

**Security.** `codeIntel: true` starts `uvx agent-lsp` when the SDK session
starts. That is before any tool call, whatever `write_authority` says. Treat it
as trusted input. The supervisor does not sandbox it (inherited RDR-013 trust
model).

### Language server lifecycle across spawns

TypeScript and Go servers can be reused between spawns. Java servers cannot.

- **TypeScript and Go.** agent-lsp keeps one daemon per root and language. The
  daemon outlives the session. A second `codeIntel` spawn on the same root gets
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
  "active_sessions": 0,             // sessions in the pool that use this backend
  "modality": "text",               // only when set in the config
  "pin_only": false,                // only when set in the config
  "expected_build": "b11541"        // only when set in the config
}]
```

Use it to check that a new backend is in the pool, and to see which backend is
unhealthy. The router does not pick a backend whose `healthy` is `false`.

### qwen_sessions

Returns one entry per live session in the pool, as a JSON array:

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

A session whose `last_polled_at` is old may have been left without a poll.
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
which extensions a spawn can load. For the operations, see
[Manage extensions](#manage-extensions).

## Use the stack from your own application

The supervisor is the one place where the router runs. Your application can use
it in two ways.

1. **Hot path, direct to the backend.** For schema-bounded calls and long
   extraction, you can skip the supervisor. POST an OpenAI-compatible request
   to the backend's `/v1` URL from your own HTTP client. This is the lowest
   latency. You give up pooling and cache affinity. A stateless call does not
   need either.
2. **Agentic path, through `qwen_dispatch`.** Dispatch is off until the session
   turns it on. See [Dispatch a repo task](#dispatch-a-repo-task). Call the MCP
   tool with a `prompt`, a `worktree` or a `repo`, and a `base_commit`. You get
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

- **A session is `idle` and looks stuck.** It is not stuck. The model asked a
  question in plain text. Read the last assistant message and reply with `qwen_send`.
- **`ECONNRESET` in the middle of a task.** The context overran and the backend
  crashed before the budget stopped the run. Lower `max_context_tokens` so that
  the clean `context_exceeded` error comes first. Also make sure the backend sets
  `ctx_size`.
- **A config edit has no effect.** Either an environment variable overrides the
  file (`/qwen-stack:status` shows this), or the edit applies only to new spawns,
  and the session you are watching started earlier.
- **A backend is `healthy: false` after a server change.** If the backend sets
  `expected_build`, the health check fails when the server reports a different
  build. Update `expected_build` in `config.json` to the new build, or revert the
  server.
- **`dispatch_not_enabled`.** Dispatch is off in this session. Start the session
  with `QWEN_DISPATCH_ENABLE=1`, or turn it on in the settings page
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
  `uvx agent-lsp` and check with `agent-lsp doctor`. If the session did not start,
  the cause is routing or credentials, not agent-lsp.

---

## For operators of our own hosts

The recipes in this part apply to the hosts that the project operators run. They
need local access, services, or keys that a typical user does not have. Each one
names the host or the tool it depends on. The operating notes for the box and the
Mac keepalives are in [Development and operations](DEVELOPMENT.md).

### Recipe: hand a coding task to DeepSeek in DeepSeek Harness (dsh)

Routing DeepSeek coding work through DeepSeek Harness (`dsh`) is suspended (bead
73bg, 2026-11-15). Use this recipe only when you want dsh by name.

The routing rested on one battery. Its dsh arm had fetched the merged solutions
from GitHub (T2 `ab-iso1-dsh-contamination-github-fetch-2026-10-29`). In that
battery, four merged beads were replayed from their base commit and scored with
the tests that their PRs added. The run had 20 sessions: one session per bead and
arm, except bpv, which had two. DeepSeek v4.1-flash in dsh gained a mean of 7.4
tests over the no-op floor. The same model in Claude Code gained 0.4 to 1.4. Most
of the gap came from two beads (55q and q5mj). On q5mj the Claude Code arms also
broke tests that already passed. The two bpv sessions in dsh scored +5 and +0. dsh
sends no reasoning-effort setting and used about three times as much thinking per
session, so the harness and the reasoning budget were not separated. dsh cost 1.5
to 2 times as much per session (USD 0.02 to 0.05). DeepSeek through `qwen_dispatch`
was not measured. Records: T2 `deepseek-bead-replay-isolated-2026-10-18` and
`deepseek-harness-headless-bead-replay-2026-10-18`.

The battery was run again on 2026-11-15, with every arm in an allow-list sandbox.
The network reached only the local proxy. There were 32 sessions, two per bead
and arm. dsh gained -0.50 tests over the floor. The best Claude Code arm gained
+0.50. dsh tried to fetch from upstream in 7 of 8 sessions (T2
`dsh-remeasure-results-2026-11-15`). Do not run dsh against a repository whose
answers are online, unless the network is isolated. The supervisor's DeepSeek
backends remain available for `qwen_chat` and for pinned calls.

Running a session:

`scripts/dsh/dsh-run.sh WORKTREE TASK_FILE [OUTDIR]` runs one headless dsh
session in a linked worktree. It prints one JSON line with `turns`, `is_error`,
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
  session's shell has no OpenRouter variable (checked 2026-10-19). That does not
  keep the key from the session. The session runs as you. If the key is in the
  Keychain item `ds-openrouter`, a command in the session can probably read it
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
- When a session ends or times out, the launcher kills dsh's process group. Then
  `scripts/dsh/reap.py` kills orphaned processes. These are jobs that started
  during the run and whose working directory is in the worktree or dsh's temp
  directory. The JSON lists them under `reaped`, and `reap_error` if the check
  failed. A job that changed its working directory elsewhere is not found. Nothing
  is reaped if the launcher itself is killed with SIGKILL. Shells and editors
  that you open in the worktree have a live parent, and are left alone.
- The key comes from `OPENROUTER_API_KEY` or from the Keychain item `ds-openrouter`.
  `DSH_MODEL` picks the model (default `deepseek/deepseek-v4.1-flash-1017`).
  `DSH_TIMEOUT` sets the wall limit in seconds (default 1500).

From a Claude session, the `dsh-relay` agent wraps the launcher, the way
`qwen-relay` wraps `qwen_dispatch`. The caller creates the worktree outside
`/tmp`. The agent runs one session. `scripts/dsh/relay-check.py` builds the patch,
checks its scope, and runs an optional test command. The caller reviews the
patch and applies it. The test command runs under `scripts/dsh/test-sandbox.sb`.
That sandbox writes only to the worktree, temp, and the tool caches. The key is
not given to the command. The command still runs model-written code before
review. The agent caps a session at 570 s. For longer work, run `dsh-run.sh`
directly. Offline tests: `/bin/bash scripts/dsh/tests/test-dsh-run.sh`.

### Recipe: run Claude Code on Kimi K3.1 Pro

`scripts/kimi/kimi` runs the `claude` CLI against OpenRouter's Anthropic-format
endpoint. Every model role (opus, sonnet, fable, haiku, and subagents) is set to
`moonshotai/kimi-k3.1-pro`. Arguments go to `claude` unchanged. So `kimi`,
`kimi -c`, and `kimi -p "task"` work as they do with `claude`. Link it onto your
PATH once: `ln -sf "$PWD/scripts/kimi/kimi" ~/.local/bin/kimi`.

The session uses your normal `~/.claude`: settings, plugins, hooks, memory, and
the mailbox. Like the `claude` shell function, the launcher adds
`--channels plugin:conexus@nexus-plugins`. It names the session
`kimi_<dir>_<hex>`. The name has no hyphen, so the close gates do not read it as
a bead id. The launcher does this unless you pass `-n` or `-p`. To move an
existing session onto Kimi, resume it with `kimi --resume <id>`. Resuming it with
`claude` sends the Kimi model name to Anthropic, and that fails. The OpenRouter
token takes precedence over the claude.ai login, so the claude.ai connectors are
off in this session. On 2026-10-23 a headless run with an Explore subagent sent
all of its requests to Kimi, and none went to Anthropic.

- Moonshot is the only provider. It serves mxfp4 weights at USD 2 and 10 per
  million input and output tokens. The `highspeed` tier costs twice that. The
  context window is 1M. The script adds the `[1m]` suffix, which tells Claude
  Code to use the full 1M. `KIMI_CONTEXT_1M=0` leaves it out. Auto-compact runs at
  250K tokens, not near 1M. The script sets `CLAUDE_CODE_AUTO_COMPACT_WINDOW`
  from `KIMI_COMPACT_WINDOW` (default `250000`, range 100k to 1M). On 2026-10-23
  a session that grew to 330 to 580K tokens cost about USD 0.12 per request, with
  97% cache reads. It spent USD 37 in six hours.
- Kimi works only in a session that `kimi` started. The endpoint is fixed at
  launch. Choosing the Kimi model with `/model` in a `claude` session sends the
  request to Anthropic, and that fails with `model_not_found`. `/model` also
  saves the choice as the default in the shared `~/.claude/settings.json`. A Kimi
  name there breaks new `claude` sessions. In a `kimi` session there is nothing to
  choose, because every role is already Kimi.
- Claude Code's `total_cost_usd` is an estimate for models other than Claude. Read
  the real cost on the OpenRouter activity page.
- The key comes from `OPENROUTER_API_KEY`. If that is not set, from the Keychain
  item `kimi-openrouter`. If that is not set, from `ds-openrouter`. Give Kimi its
  own key. One turn at about 380K prompt tokens costs about USD 0.76 uncached. On
  the shared `ds-openrouter` key, a long session spent the limit that dsh and the
  supervisor's OpenRouter backends depend on. That happened on 2026-10-23. Add a
  key with `security add-generic-password -a "$USER" -s kimi-openrouter -w`. The
  key is in the session's environment as `ANTHROPIC_AUTH_TOKEN`, so the session's
  shell can read it (checked 2026-10-23). Use a key with a spending limit.
- Kimi has not been run through the bead-replay battery (bead zmp7). Its quality
  in this harness is not measured.

### Recipe: the inkling-mac slot (off by default)

`scripts/ops/keepalive-mac.sh` can hold an Inkling slot on the Mac, `inkling-mac`.
It serves Inkling-2-Mini Q4_K_M on `:8086`. The engine is the self-built
phlegethon program (`phlegethon serve-openai`, RDR-017). The slot is **off by
default**. With `INKLING_ENABLED` unset or `0`, the keepalive never probes `:8086`,
never looks for an engine process, and never stops one. The other slots are not
changed by it.

Turn the slot on only when all of these are true:

1. `models/MANIFEST.json` has a verified `phlegethon@<commit12>` entry. It comes
   from `provenance.py add-source-build`. The binary is at its install path,
   `~/.qwen-coprocessor-stack/runtimes/phlegethon-<binsha12>/phlegethon`. The 12
   hex digits are the first 12 of the binary's own sha256, not of the commit.
2. `INKLING_MANIFEST_ID` in the launch agent's `EnvironmentVariables` names that
   entry. The default, `phlegethon@unset`, matches nothing. A slot that is on
   with no matching entry logs `REFUSING to launch inkling-mac` once and starts
   nothing.
3. `INKLING_ENABLED=1` is set in the same dictionary. Reload the keepalive with
   `launchctl`. Do not run the script by hand, because it stops MLX servers when it
   starts.

**Grant Full Disk Access first.** Each new
`runtimes/phlegethon-<binsha12>/phlegethon` is a new, unsigned binary for macOS.
launchd cannot start it against `/Volumes/SanHell` until it has Full Disk Access.
Grant the access before the reload that points `INKLING_MANIFEST_ID` at the new
path. Without the grant, the engine hangs before it opens the GGUF. This took 47
minutes on 2026-11-29. A second new binary the same day took about 20 minutes.
The vision slot reads the same volume, so it stalls too.

The keepalive now detects this. If the engine has not opened the GGUF, and is not
listening, `INKLING_FIRST_OPEN_S` seconds after a spawn (default 90, 0 turns the
check off), the keepalive does the following:

1. Kills that one process.
2. Logs `ALERT inkling-mac: pid N (<binary>) has not opened <GGUF> ... a macOS TCC
   block`, which names the binary.
3. Posts a macOS notification. `QWEN_KEEPALIVE_NOTIFY=0` turns it off.
4. Refuses that path with `REFUSING to launch inkling-mac` for one hour.

A different path starts at once. The same path is tried again after the hour.
After you grant Full Disk Access, run `touch` and then `rm` on
`~/.qwen-coprocessor-stack/inkling-mac.off`, with about 20 seconds between them.
You can also wait the hour. Removing the off-file lifts the block. The log
records `the TCC block on <binary> is lifted`. The next tick starts that path.
An engine that is loading the model is never stopped. The 900-second load budget
still applies to it.

What the slot does:

- **Gate before each spawn.** The binary is hashed against the manifest with
  `check-path --verify-sha256`, so a changed byte is refused even when the size
  is the same. The GGUF is checked by its manifested size only. It is not hashed
  at spawn. Both checks must pass. A missing file, a wrong size, a changed byte,
  or an unknown id logs `REFUSING`, and the slot stays down. `QWEN_PROVENANCE_ENFORCE=0`
  logs `PROVENANCE BYPASS` and starts anyway. It does not start when there is no
  binary or no GGUF to run, or when the binary is outside a `phlegethon-<hex>/`
  directory under `~/.qwen-coprocessor-stack/runtimes`. If the manifest cannot be
  read, the install path cannot be found. The bypass then starts nothing, unless
  `INKLING_BIN` is also set.
- **One engine at a time.** While another `phlegethon` engine runs (a CLI run, or
  a benchmark from a build directory), the slot refuses with
  `REFUSING ... another phlegethon engine is running (pid N)`.
- **Reap and adopt by one pattern.** The slot finds its processes with
  `.*/phlegethon-[0-9a-f]+/phlegethon serve-openai .*--port 8086( |$)`. That matches
  any install directory, but only port 8086. A server that outlived the previous
  keepalive is adopted if the pattern matches it and the adopt gate passes. The
  server may be serving or still loading (`/health` returns 200 or 503). The gate
  reads the command line the way the engine does. `-m` and `--model` are aliases,
  and the last one wins. The gate counts them together. The command line must be:
  - the manifested binary as `argv0`, by real path;
  - the `serve-openai` subcommand;
  - exactly one model flag, whose value is the manifested GGUF path;
  - exactly one `--port 8086`;
  - `--host` absent, or exactly `--host 127.0.0.1`;
  - `-c` or `--ctx`, and `--effort`, each with a value.

  Nothing else is allowed. `-m=PATH`, a positional argument, another flag, and a
  path with a space are all refused. The binary on disk is hashed and the GGUF
  size is checked, as at spawn. The binary must not have changed since the process
  started. The check compares the change time (`stat -f %c`) with the start time
  (`ps -o lstart=`). It uses the change time, not the modification time, because
  `cp -p` and `rsync -t` restore the modification time. A start time or change
  time that cannot be read is a refusal.

  A server that fails the gate is not adopted. The gate and the normal path never
  stop it. The off-file is the one exception. The keepalive logs
  `ALERT inkling-mac adopt gate: <reason>`. It retries after 60 seconds, then every
  300 seconds. It repeats the alert for the same cause once an hour. It does
  nothing else with that server. It does not prune duplicates, reap after a
  probe failure, or start a second engine. A passing process ID is checked again
  each hour, and at once when the ID changes. Fix the cause, or stop the server
  yourself. The next retry logs `adopt gate now passes`.

  The off-file is the exception to "never stopped". When
  `~/.qwen-coprocessor-stack/inkling-mac.off` exists, each tick stops any server
  that `INKLING_PAT` matches. A refused server is stopped too, because the off-file
  is an operator stop. The hash is taken from the file at the install path. The
  change-time check catches a server started from a binary that was replaced
  later. With `QWEN_PROVENANCE_ENFORCE=0`, a failed gate logs `PROVENANCE BYPASS`,
  and the server is managed anyway. A shutdown stops the slot's server, but not
  one that the gate refused.

  After `INKLING_MANIFEST_ID` changes, the running server's `argv0` no longer
  matches the manifested binary. The gate refuses it, and it is not replaced. To
  swap in the new binary, run `touch ~/.qwen-coprocessor-stack/inkling-mac.off`.
  Wait one tick, so that the old server stops. Then run `rm` on the file. The slot
  starts again from the new entry.
- **A foreign listener.** A process on `:8086` that `INKLING_PAT` does not match
  (a hand-run engine from a build directory, or another server) is outside the
  keepalive. It is not gated, not reported, and not signalled. No engine starts
  beside it. The keepalive logs `ALERT inkling-mac: foreign listener on :8086
  (pid N, <argv0>) is not gated` at start, again for each new process ID, and
  then hourly while it stays.
- **Memory floor.** A restart is deferred, with a log line, while reclaimable RAM
  is below `INKLING_MIN_FREE_GB` (default 27). The default is made of 16.3 GB of
  weights, a 4 GB parked-context cap, 1.6 GB of prefill scratch, 4 GB of KV cache at
  128K, and 0.5 GB of checkpoints. The deferral is logged once per run of deferrals.
- **Not at the same time as coder-mac.** The two slots cannot run together (bead
  mnz4). With coder-mac loaded next to inkling, the Mac had 49 GB reclaimable but
  only 24.3 of 25.6 GB of swap free (RDR-017 G2f). So the memory floor cannot keep
  them apart. These rules apply. Each logs one `REFUSING` line per change of state.
  Neither server is ever stopped by the other's rule.
  1. If the coder-mac server is running, loading, or something listens on `:8085`,
     inkling-mac is never started or adopted. A tick that finds both servers up
     leaves both alone (`REFUSING to run inkling-mac`). Stop one with its off-file.
  2. If an inkling-mac server is running, coder-mac is never started
     (`REFUSING to launch coder-mac, inkling-mac is serving`).
  3. If neither is running, a new inkling-mac is refused while the coder-mac slot
     is enabled and `~/.qwen-coprocessor-stack/coder-mac.off` is absent. The reason:
     coder-mac starts on its own tick and takes the memory. inkling-mac may start
     when the coder-mac slot is disabled, or when `coder-mac.off` exists.
  4. An inkling-mac server that is already running stays managed when the coder-mac
     slot is enabled but its server is down. For example, the off-file was removed
     while inkling served. A stalled server is restarted in place. If it crashes
     instead, rule 3 refuses a new one, and coder-mac starts on the next tick. It
     takes the memory.

  To run inkling-mac: run `touch coder-mac.off`, wait one tick for coder-mac to
  stop, then remove `inkling-mac.off`. To go back: run `touch inkling-mac.off`, wait
  one tick, then remove `coder-mac.off`. Adopting a running inkling-mac server at
  keepalive start is refused only under rule 1. `QWEN_PROVENANCE_ENFORCE=0` does
  not lift any of these rules. When the inkling slot is disabled, none of this runs,
  and coder-mac is not affected.
- **Ready.** The slot is ready when `/health` answers. Until the first success
  after a start, it also needs a one-token completion to succeed.
- **Off switch.** `touch ~/.qwen-coprocessor-stack/inkling-mac.off` stops the slot
  within one tick and keeps it down. `rm` starts it again.

Settings:

| Setting | Default | Meaning |
|---|---|---|
| `INKLING_ENABLED` | `0` | Turns the slot on. |
| `INKLING_MANIFEST_ID` | `phlegethon@unset` | The manifest entry to serve. |
| `INKLING_EFFORT` | `0.9` | The engine's `--effort` at spawn. |
| `INKLING_MIN_FREE_GB` | `27` | The memory floor. |
| `INKLING_BIN` | the install path of the entry | An override. It must still be in a `phlegethon-<hex>/` directory under `~/.qwen-coprocessor-stack/runtimes`. `provenance.py install-path` prints the default. |
| `PROV_MANIFEST` | `models/MANIFEST.json` | The manifest the gate reads. |
| `QWEN_PROV_PY_TIMEOUT` | `20` | Seconds per gate call. 0 or a non-number means 20. |

When `PROV_MANIFEST`, `INKLING_MANIFEST_ID`, or `INKLING_BIN` is set, the
keepalive logs one `override:` line for each at start. Each one replaces an input
of the gate. The server log is `~/.qwen-coprocessor-stack/logs/inkling-mac.log`.
The backend entry for `config.json` is
`config/coprocessor-pool-inkling-mac.example.json`.

**Backend entry.** The example has `id: inkling-mac`, `url: http://localhost:8086/v1`,
`tier: remote`, `capacity: heavy`, `ctx_size: 131072`, `modality: text`,
`no_schema`, `no_tokenize`, and `pin_only: true`. The `pin_only` flag keeps the
backend out of every automatic choice. It has no `roles`, so a role does not
choose it either. Only `opts.backend: "inkling-mac"`, or a dispatch provider that
pins it, reaches it. `expected_build` must contain the commit12 of the manifested
build. For the current entry, that is `phlegethon-dd2ebf9c3525`. The example holds
a placeholder. When `INKLING_MANIFEST_ID` changes, change `expected_build` in the
live `~/.qwen-coprocessor-stack/config.json` as well. Otherwise the health check
reports the backend unhealthy.

The slot serves Inkling 2 Mini from the `Hellblazer/phlegethon` fork. It runs one
engine at a time, on the laptop only, not on hellmini. The current build is the
manifest entry `phlegethon@dd2ebf9c3525`. The launch agent's `INKLING_MANIFEST_ID`
names that entry. The keepalive serves only the
`phlegethon-<binsha12>/phlegethon` install form.

**Turn it on and off.**

- The off-file, `touch ~/.qwen-coprocessor-stack/inkling-mac.off`, is the normal
  switch. It stops the slot within one tick. `rm` serves it again. Keep
  `coder-mac.off` in place while you measure, because the two slots share memory
  and bandwidth (546 GB/s).
- The launch agent's `INKLING_ENABLED`, `INKLING_MANIFEST_ID`, and `INKLING_EFFORT`
  are in its `EnvironmentVariables`. `INKLING_EFFORT` becomes the engine's
  `--effort` at spawn. `0.9` is the script default. `0.1` was the P3 arm B. A change
  to any of the three needs a reload, and a reload restarts every keepalive child.
- A reload (`launchctl bootout`, then `bootstrap`) restarts vision-mac, embed, and
  rerank as well as inkling-mac. Embed and rerank were back within 15 seconds. A
  `bootstrap` right after `bootout` can fail with rc 5. Retry after a few seconds.
- Full Disk Access. A new unsigned binary needs the grant before its first launchd
  start. A missing grant shows no error. On 2026-11-29 the first reload hung for 47
  minutes. The engine did not open the GGUF on `/Volumes/SanHell`, and the gate's
  interpreter lookup timed out, until the grant was made. The same thing happened
  on 2026-11-29 for the P3 binary, a pre-rename build (bead gj36.4.4). The first
  spawn stalled for about 20 minutes, and vision-mac stalled with it. Both new
  install directories stalled at their first spawn until a grant was made. It is
  not known whether the grant applies to the path, the hash, or the job. So grant
  Full Disk Access to each new `runtimes/phlegethon-<binsha12>/phlegethon` before
  its first spawn. While the engine is blocked, other keepalive children that read
  the same volume stall too. Vision-mac sat at 0% CPU and was restarted every 900
  seconds.

**P3 results and the pooling decision (RDR-017).**

Battery: `extensions/qwen-toolkit/battery/run_battery.py`, 3 tasks with 3 repeats,
run in series, coder-mac off, `max_output_tokens` 16,384. The runner pins
`inkling-mac`. Build 9792189fa312 (pre-rename), Q4_K_M GGUF, M4 fallback prefill
path, with the pinned shared head.

| Arm | `--effort` | Pass | Median wall |
|-----|-----------|------|-------------|
| A | 0.9 | 9/9 | 53.1 s |
| B | 0.1 | 9/9 | 31.57 s |

Arm B is the counting arm, the faster arm that passed (bead z33i). Goals G3a and
G3b are met (31.57 s against 134 s). G3c is triggered (at or under 67 s). The median
is a statistic for cheap tasks. The three `001-interval-debug` dispatches are the
slowest in both arms and do not affect it. The pinned head saves about 10 seconds
per dispatch. Results are in
`extensions/qwen-toolkit/battery/results/run-inkling-mac-arm-{A,B}-2026-11-29*.json`,
with `.metrics.json` files. The critique (T2
`qwen-coprocessor-stack/critique-41f08ee-qwen-coprocessor-stack-gj36.4.6-2026-11-29`)
found that the gate call stands.

SWE-bench Verified gold-clean 25 (bead gj36.4.8, mini-swe-agent, network off).
The served config was Q4_K_M at effort 0.1, on the fallback prefill path. Result:
15 of 25 resolved. That is the same count as `gajx` (15/25). It took 3.36 hours,
against 16.2 hours for `gajx`. One context overflow happened (sphinx-9229). Each
arm ran once. The runtime, quantization, effort, and prefix cache all differ from
`gajx`, so the difference cannot be attributed to one of them.

Pooling (Sam, 2026-11-29, "keep it off, close 4.7"): not pooled. Sam's reason,
recorded on bead gj36.4.7 on 2026-11-30, is coexistence with coder-mac. inkling-mac
stays `pin_only`. It was turned off after P3 with `inkling-mac.off`.
`INKLING_EFFORT` is reset to 0.9 in the plist. To use the slot, remove the off-file
and pin `opts.backend`. To measure at effort 0.1 again, set `INKLING_EFFORT=0.1`
and reload.

Tests (offline, no server started): `bash scripts/ops/tests/test-keepalive-mac-inkling.sh`.
