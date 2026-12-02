# qwen_embed, qwen_rerank and qwen_tokenize

These three MCP tools call llama.cpp servers for embeddings, reranking and
tokenizing. They were added in v0.11 (PR #9).
They do not use `@qwen-code/sdk`, which handles text chat only. They send HTTP
requests straight to the server, as `qwen_oneshot_vision` does.

| Tool | Endpoint | Which backend it uses |
|---|---|---|
| `qwen_embed` | `POST /v1/embeddings` | A backend with `modality: "embedding"` |
| `qwen_rerank` | `POST /v1/rerank` | A backend with `modality: "rerank"` |
| `qwen_tokenize` | `POST /tokenize` | Any healthy backend with `modality` `text` or `multimodal` |

## How the tools pick a backend

A backend is a model server that the supervisor can call. The supervisor keeps
a list of them, the backend pool. Each backend has a `modality`:

- `text` (the default when unset)
- `multimodal`
- `embedding`
- `rerank`

The operator sets `modality` for each backend in `~/.qwen-coprocessor-stack/config.json`.
The supervisor re-reads this file before each new qwen session and before each
direct call of `qwen_chat`, `qwen_embed`, `qwen_rerank` or `qwen_tokenize`. You do
not need to restart it after you add or change a backend. A running qwen session
keeps the backend it started with.

A tool with no pin picks one healthy backend that matches its modality. It picks
by weighted round robin. A backend marked `pin_only` is never picked this way.
To use a specific backend, pass `opts.backend` with its id. A pin to a backend
with the wrong modality returns `wrong_modality`.

## Remote backends with credentials

A backend can also call a remote server that uses the OpenAI request format.
Examples are OpenRouter, Together and Fireworks. Such a backend can carry
credentials:

```json
{
  "id": "openrouter-remote",
  "url": "https://openrouter.ai/api/v1",
  "model": "<provider model id>",
  "tier": "remote",
  "capacity": "heavy",
  "modality": "multimodal",
  "api_key_env": "OPENROUTER_API_KEY",
  "headers": {
    "HTTP-Referer": "https://github.com/your/repo",
    "X-Title": "your-app-name"
  }
}
```

| Field | Meaning |
|---|---|
| `api_key_env` (preferred) | The name of an environment variable. The value is read on each call, so a key change applies on the next call without a reload. |
| `api_key` (a literal value, not recommended) | The key is kept in the config file. Avoid this for production secrets. |
| `headers` | Extra request headers, sent after `Authorization`. Use them for attribution headers that a provider requires, such as OpenRouter's `HTTP-Referer` and `X-Title`. |

If both `api_key` and `api_key_env` are set, `api_key` wins. Credentials are
never written to the log.

## Setup

### 1. Get the llama.cpp runtime and the model files

The servers run the manifested macOS release of llama.cpp, entry
`llama.cpp@b12649-macos-arm64`, not a local build. Install it once. The tool
checks the archive and every file in it against the manifest, and refuses
anything else:

```bash
python3 scripts/ops/provenance/provenance.py install-runtime \
  --id llama.cpp@b12649-macos-arm64
```

It installs under `~/.qwen-coprocessor-stack/runtimes/llama.cpp-b12649-macos-arm64/`
and prints the path of `llama-server`. On a machine where the keepalive already
runs, install first, then pull the change that gates it, then reload the keepalive
promptly; the order is in
[Reload a keepalive](../DEVELOPMENT.md#reload-a-keepalive). `runtime-path --id <id>` prints the same
path without installing. A source build is still possible (set `LLAMA_DIR`, or
`LLAMA_BIN` for one binary), but the Mac keepalive refuses to start or adopt a
server that runs it, because it is not in the manifest.

Both files have manifest entries: `bge-m3-gguf-q8_0@2d48f173` and
`bge-reranker-v2-m3-gguf-q8_0@3093af03`. Acquire and record any other copy only
through the provenance tool, as described in
[Add a model](../MODEL_PROVENANCE.md#add-a-model). The Mac keepalive checks the
file's sha256 before it starts each server. See
[Mac models with manifest entries](../MODEL_PROVENANCE.md#mac-models-with-manifest-entries).

Do not download these files with a raw download command. The start scripts
print a download hint when a file is missing. Do not follow the hint. The guard
hook denies such commands, and the file would not be recorded.

The embed model is `bge-m3`. The rerank model is `bge-reranker-v2-m3`. The
scripts use these defaults. Set `EMBED_FILE` or `RERANK_FILE` to use another file.

| Script | Default file | Port | Location |
|---|---|---|---|
| `scripts/start-embed-server.sh` | `bge-m3-Q8_0.gguf` (override with `EMBED_FILE`) | 8081 (`EMBED_PORT`) | `$MODELS_DIR`, default `~/.qwen-coprocessor-stack/models` |
| `scripts/start-rerank-server.sh` | `bge-reranker-v2-m3-Q8_0.gguf` (override with `RERANK_FILE`) | 8082 (`RERANK_PORT`) | The same folder |

Set `MODELS_DIR` to use another folder.

Both servers listen on `127.0.0.1`. They have no authentication. Set
`MAC_BIND_HOST=0.0.0.0` (in the keepalive plist, or in the environment of a
manual run) to reach them from another machine. Only `127.0.0.1`, `localhost`
and `0.0.0.0` are accepted; the scripts print a message and exit with status 1
for any other value. `localhost` binds the IPv6 loopback (`::1`) only on this
Mac, so clients that use `127.0.0.1` are refused: use `127.0.0.1`.

A normal keepalive reload (SIGTERM) stops both servers, and the keepalive starts
them again with the bind in force. A keepalive that dies without its trap
(SIGKILL) leaves them running, and they are adopted with the bind they have.

When the Mac keepalive starts these servers, it first checks the `llama-server`
binary and every dylib beside it (sha256 against the manifest), and the GGUF
file that the start script will load. It then passes the two paths in
`QWEN_GATED_LLAMA_BIN` and `QWEN_GATED_GGUF`. The start script runs and loads
only those paths. A server that is already running when the keepalive starts is
adopted only if it runs the gated binary. Otherwise the keepalive logs an
`ALERT` and leaves the server running; stop it yourself, and the keepalive
starts the new one. With `QWEN_PROVENANCE_ENFORCE=0` set, nothing is checked and no path is passed. If `.env`, `MODELS_DIR` or the file name
resolves to a different path, the script prints
`the keepalive gated ... but this script would load ...` and exits. `.env`,
`LLAMA_BIN` or `LLAMA_DIR` that resolves to a different `llama-server` gives
`... but this script would run ...`. A manual run does not set
`QWEN_GATED_GGUF` or `QWEN_GATED_LLAMA_BIN`, so the script runs and loads what
it resolves and no check runs.

### 2. Start the servers

For a manual run:

```bash
scripts/start-embed-server.sh    # port 8081
scripts/start-rerank-server.sh   # port 8082
```

On the Mac, `scripts/ops/keepalive-mac.sh` starts these two servers, restarts
them when they stop, and checks that they answer. Do not start them by hand
while the keepalive runs. Each server runs as its own process. Their logs are
`embed-mac.log` and `rerank-mac.log` in `~/.qwen-coprocessor-stack/logs`. See
the [keepalive runbook](../DEVELOPMENT.md#keepalive-runbook).

### 3. Declare the backends

Add the two backends to the `backends` array in `~/.qwen-coprocessor-stack/config.json`:

```json
{
  "backends": [
    {
      "id": "embed-local",
      "url": "http://localhost:8081/v1",
      "model": "bge-m3",
      "tier": "local",
      "capacity": "fast",
      "modality": "embedding"
    },
    {
      "id": "rerank-local",
      "url": "http://localhost:8082/v1",
      "model": "bge-reranker-v2-m3",
      "tier": "local",
      "capacity": "fast",
      "modality": "rerank"
    }
  ]
}
```

The supervisor re-reads the file before the next new qwen session or direct call,
so no restart is needed.

### 4. Check the pool

Call `qwen_backends` from any MCP client. Each backend should show its
`modality` and `healthy: true`.

## Direct smoke tests

If the supervisor tools fail, call the servers directly. This shows whether the
fault is in the server or in the supervisor.

```bash
# Embeddings. The result is 1024 for bge-m3.
curl -s http://localhost:8081/v1/embeddings \
  -H 'Content-Type: application/json' \
  -d '{"model":"bge-m3","input":"hello world"}' \
  | jq '.data[0].embedding | length'

# Reranking. The scores should fall from the first document to the last.
curl -s http://localhost:8082/v1/rerank \
  -H 'Content-Type: application/json' \
  -d '{
    "model":"bge-reranker-v2-m3",
    "query":"what is a panda?",
    "documents":["pancakes are fluffy","the giant panda is a bear"]
  }' | jq

# Tokenize. Use the URL of a llama.cpp text backend, without the /v1 suffix.
curl -s http://<host>:<port>/tokenize \
  -H 'Content-Type: application/json' \
  -d '{"content":"hello world"}' \
  | jq '.tokens | length'
```

Tokenize goes to a llama.cpp server. MLX servers do not implement `/tokenize`.
A backend that does not implement it must be marked `no_tokenize`. An unpinned
`qwen_tokenize` call then skips that backend. A pinned call still reaches it,
and the request fails with that server's own 404.

## Calling the tools

### `qwen_embed`

```json
{
  "texts": ["the quick brown fox", "jumps over the lazy dog"],
  "opts": { "timeout_ms": 30000 }
}
```

Returns `embeddings: number[][]`, in the order of the input. The tool picks a
healthy `embedding` backend as described above. Pass `opts.backend` to choose one.

### `qwen_rerank`

```json
{
  "query": "what is a panda?",
  "documents": [
    "the giant panda is a bear",
    "pancakes are a breakfast food",
    "panda diplomacy is China's practice of gifting pandas"
  ],
  "opts": { "top_n": 2, "return_documents": true }
}
```

Returns `results`, sorted by `relevance_score` in descending order. Each result
has the document's original `index`. With `return_documents: true`, each result
also has the document text.

### `qwen_tokenize`

```json
{
  "content": "The quick brown fox jumps over the lazy dog.",
  "opts": { "add_special": false }
}
```

Returns `tokens: number[]` and `count: number`. An unpinned call picks a healthy
`text` or `multimodal` backend. It skips backends marked `no_tokenize`, and
embedding and rerank servers. The tokenizer belongs to the loaded model, and an
embedding or rerank server may have its tokenize endpoint disabled, depending
on how llama.cpp was built.

## Failure codes

Each tool returns an envelope with `ok` and, on failure, `error.code` and
`error.message`. The tool does not throw.

| Tool | Code | Meaning |
|---|---|---|
| All three | `backend_error` | HTTP status other than 2xx, a network error, or no matching backend in the pool. |
| All three | `timeout` | The request passed `opts.timeout_ms`. |
| `qwen_embed` | `no_data` | The response had no `data` array, or the count did not match the input. |
| `qwen_embed`, `qwen_rerank` | `wrong_modality` | The pinned backend has a different `modality`. `qwen_oneshot_vision` also returns this code when its pinned backend is not `multimodal`. |
| `qwen_rerank` | `no_results` | The response had an empty `results` array. |
| `qwen_tokenize` | `no_tokens` | The response had no `tokens` field. |

## Progress notifications

`qwen_oneshot`, `qwen_oneshot_vision` and `qwen_dispatch` send MCP
`notifications/progress` events, if the client sends `_meta.progressToken` with
the request. The contract is in
[the dispatch operator contract](../contracts/qwen-dispatch-operator-contract.md#progress-notifications-how-the-caller-sees-a-long-run).

- `qwen_oneshot` sends one event for each retry attempt. The event has
  `progress=N-1`, `total=max_attempts` and `message="attempt N/M: spawning"`.
- `qwen_oneshot_vision` sends a start event and an end event. The start event
  is `progress=0/1: dispatching to <backend>`. The end event is `progress=1/1: done`,
  or `…error: <code>` on failure.

A client that sends no `progressToken` sees no change.

## Performance

These figures come from the original version of this page. The date of the
measurements was not recorded. Measure again before you rely on them.

- `bge-m3` Q8 on an M4 Max with Metal: about 300 documents per second in
  batches, and about 2 ms for a single input.
- `bge-reranker-v2-m3` Q8: about 200 query-document pairs per second in batches.

Both models are small. At Q8 the files are about 1.1 GB for `bge-m3` and about
600 MB for the reranker. The original page gives the context window as 8K tokens.
