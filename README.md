# qwen-coprocessor-stack

This project lets Claude Code send its bulk work to other models. The work
is extraction, JSON output, OCR, embeddings, reranking, and long coding
tasks. Claude keeps the hard parts: judgment, design, and difficult debugging.

The stack has three parts:

- A **supervisor**: a Node process, `qwen-agent-server`, that Claude Code starts
  as an MCP server. It exposes the `qwen_*` tools.
- A **pool** of **backends**. A backend is one OpenAI-compatible endpoint: a
  llama.cpp or MLX model on your own hardware, or a remote API such as
  OpenRouter. The supervisor picks a backend for each call.
- A **plugin**, `qwen-stack`, that installs the supervisor into Claude Code and
  adds the `/qwen-stack:*` commands.

## Host layout

The diagram shows one Claude Code session and the backends it can reach. Each
Claude Code session starts its own supervisor. The Mac slots are held by
launchd services. The box runs one llama.cpp server.

```mermaid
flowchart LR
  CC["Claude Code session"]
  SUP["supervisor<br/>(qwen-agent-server)"]
  CC -->|"qwen_* tools"| SUP
  subgraph MAC["Mac (keepalive-mac.sh)"]
    VM["vision-mac :8083<br/>MLX, Qwen2.5-VL"]
    EL["embed-local :8081<br/>llama.cpp, bge-m3"]
    RL["rerank-local :8082<br/>llama.cpp, bge-reranker-v2-m3"]
    CM["coder-mac :8085<br/>MLX, Qwen3-Coder-Next"]
    IM["inkling-mac :8086<br/>phlegethon, pin_only"]
  end
  subgraph BOX["GPU box (keepalive-coprocessor.sh)"]
    CB["coder-box :1235<br/>llama.cpp, Qwen3-Coder-Next"]
  end
  OR["OpenRouter<br/>(remote, OpenAI-compatible)"]
  SUP --> VM
  SUP --> EL
  SUP --> RL
  SUP --> CM
  SUP --> IM
  SUP --> CB
  SUP --> OR
```

`pin_only` means a backend is never picked automatically. Only an explicit
pin, a role, or a dispatch provider can reach it. See the
[User Guide](docs/USER_GUIDE.md#paid-and-pin-only-backends).

## Install

This path was tested on 2026-11-30. You need Claude Code and Node 20 or
later on the machine where Claude Code runs. The plugin starts the published
npm package `qwen-agent-server@0.14.0` with `npx`. You do not build anything.

1. Add the marketplace:

   ```bash
   claude plugin marketplace add https://github.com/Hellblazer/qwen-coprocessor-stack.git
   ```

2. Install the plugin:

   ```bash
   claude plugin install qwen-stack@qwen-stack
   ```

3. Start Claude Code. The `qwen_*` tools are now available.

4. Add at least one backend to `~/.qwen-coprocessor-stack/config.json`. See
   the next section.

5. Check the stack with `/qwen-stack:status`.

## Minimal config

The supervisor reads backends from `~/.qwen-coprocessor-stack/config.json`.
This file has one local backend. Replace the URL and model with your own.

```json
{
  "backends": [
    {
      "id": "local",
      "url": "http://localhost:8080/v1",
      "model": "your-model-name",
      "tier": "local",
      "capacity": "fast",
      "weight": 1,
      "ctx_size": 32768,
      "modality": "text"
    }
  ]
}
```

For a remote API, set `api_key_env` to the name of an environment variable.
Do not write the key in the file. The example files in
[`config/`](config/) show complete pools. The
[User Guide](docs/USER_GUIDE.md#add-and-pool-backends) explains each field.

To run local models, see [Development and operations](docs/DEVELOPMENT.md)
and [Model provenance](docs/MODEL_PROVENANCE.md). Every model file that a
backend serves must be in the manifest. Use `provenance.py` to add one.

## Tools

The supervisor registers 21 tools. Claude usually picks them for you. You
only need to ask Claude to delegate work.

| Group | Tools |
|---|---|
| Stateful session | `qwen_spawn` · `qwen_poll` · `qwen_send` · `qwen_stop` · `qwen_sessions` |
| One-shot | `qwen_oneshot` · `qwen_oneshot_vision` |
| Agentic dispatch (opt-in per session) | `qwen_dispatch` |
| Direct modality | `qwen_chat` · `qwen_embed` · `qwen_rerank` · `qwen_tokenize` |
| Operate | `qwen_backends` · `qwen_extensions` · `qwen_reload_extensions` · `qwen_settings` |
| Extension lifecycle | `qwen_extension_install` · `qwen_extension_remove` · `qwen_extension_enable` · `qwen_extension_disable` · `qwen_extension_update` |

The [User Guide](docs/USER_GUIDE.md) shows the inputs and the output of each
group.

## Documents

- [User Guide](docs/USER_GUIDE.md): recipes for each kind of task, backend
  setup, dispatch, extensions, and troubleshooting.
- [Architecture](docs/ARCHITECTURE.md): how the router chooses a backend and how
  the dispatch path works.
- [Development and operations](docs/DEVELOPMENT.md): build, test, release, and
  the operating notes for our hosts.
- [Model provenance](docs/MODEL_PROVENANCE.md): how a model or runtime enters
  the manifest.
- [Dispatch operator contract](docs/contracts/qwen-dispatch-operator-contract.md):
  the wire shape of `qwen_dispatch`.
- [Decision records](docs/rdr/): the reasons for each decision.
- [History](docs/history/README.md): dated records that are no longer current.
