---
title: "Inkling 2 Mini on erisinky — an OpenAI-compatible endpoint in the Hellblazer fork, a source-built runtime under RDR-016, a keepalive-mac slot, and content-addressed .ikv segment reuse behind the supervisor (P4 stopped at the design by Exp 0, 2026-11-30; not built)"
id: RDR-017
type: Design
status: closed
closed_date: 2026-11-30
accepted_date: 2026-11-28
priority: medium
author: hal
reviewed-by: self
created: 2026-11-28
related_issues: [qwen-coprocessor-stack-ijzg, qwen-coprocessor-stack-gajx, qwen-coprocessor-stack-gj36]
---

# RDR-017: Inkling 2 Mini on erisinky, as a backend and with .ikv reuse

> Revise during planning; lock at implementation.
> If wrong, abandon code and iterate the RDR.

## Status

**Accepted (2026-11-28); P1, P2 and P3 closed (2026-11-29).** Sam asked for a plan before any code, covering the
backend and `.ikv` reuse together. Bead `ijzg` recorded the measurement that
starts this: erisinky `4be5bed` with the LM Studio Q4_K_M
(`inkling-2-mini-gguf@23c938b0`, verified on mac) decodes at 79-80 tok/s on the
M4 Max at 2.4K context and 53.7 tok/s at 28.5K, against 20 tok/s for the
Unsloth llama.cpp fork with the dspark drafter that bead `gajx` served. Prefill
is 1068 tok/s at 2.4K and 762 at 28.5K. The M4 Max has no M5 neural
accelerators, so the engine falls back to its slower prefill path; upstream's
2,200 tok/s is an M5 Pro figure (`erisinky/README.md:55`, `:148`). When the RDR
was written nothing was built. Sam's decisions on the open questions are recorded
under Decisions (2026-11-28); the RDR passed the gate and was accepted that day.
P1 closed on 2026-11-29 (see Phase 1). P2 closed the same day (see Phase 2): items 2 to 4 are merged, G2a, G2b, G2d and G2e met, G2c falsified at the first spawn of each new binary path (silent hang until a manual Full Disk Access grant: 47 min on 2026-11-29, about 20 min for the P3 binary; an unattended restart of an already-granted path passes), and G2f is a recorded measurement. A keepalive fail-fast for the hang is PR #199 (merged d5665e5; live after an approved reload). P3 closed the same day (see Phase 3): G3a and G3b met, G3c triggered, the SWE-bench rerun resolved 15/25, and Sam decided not to pool inkling-mac. On 2026-11-28, after gate round 1, Sam deferred P4 (`.ikv` reuse) within this RDR; see Decision 10 and the Deferred section. P4's entry conditions were met on 2026-11-30, Exp 0 (offline, bead gj36.5.1) fired the stop rule, and Sam stopped P4 at the design the same day; nothing for P4 was built (see Deferred).

## Problem Statement

erisinky is fast on this Mac, and nothing in the stack can use it:

- It has no OpenAI-compatible endpoint. `inkling serve` is the 7-channel
  multistream web UI with custom `/api/*` routes (`erisinky/src/main.rs:683`,
  `:1096-1106`; `erisinky/src/webui.rs:490-672`). The supervisor's agentic path
  (`qwen_spawn`/`qwen_oneshot`, `qwen_dispatch`) and the battery both drive
  qwen-code, which speaks `/v1/chat/completions` with streamed tool calls.
- RDR-016 has no way to admit a runtime we compile from source. `add-runtime`
  accepts GitHub release assets from `runtime_repos` only
  (`scripts/ops/provenance/provenance.py:1456-1462`); `overlay_repos` covers one
  patched file inside an official release zip (`:1240-1300`); `register --kind
  runtime` requires Hugging Face `derived_from` lineage (`:1590-1599`). A binary
  built from `Hellblazer/erisinky` at a pinned commit fits none of them.
- keepalive-mac has no slot for it, and its reap and singleton patterns are
  port-specific by design (`scripts/ops/keepalive-mac.sh:40-42`).
- The `.ikv` cartridge speedup (14x-99x on file ingestion, `erisinky/README.md:15`)
  is implemented only inside `inkling-ikv`'s own TUI harness, which runs its own
  tool loop. Our agents read files through qwen-code tools and send the text
  back as plain message content, so the harness's interception point does not
  exist on our path. Disposition (2026-11-30): not solved. P4 stopped at the
  design on mini-swe-agent evidence; qwen-code-shaped traffic was not measured at
  content level, and several spawns reading the same tree were not measured at all
  (see Deferred).

## Context

Sources, by short name used below:

- **E**: `Hellblazer/erisinky` (Sam's fork of `Eriskii/erisinky`, GPL-3.0-or-later)
  at `4be5bed685e937e4cb6f0143bb17afa5cb51a763`, checked out at
  `/Volumes/SanHell/git/erisinky`.
- **I**: `Eriskii/inkling-ikv` at `ab18bc6`, `/Volumes/SanHell/git/inkling-ikv`.
  Sam's fork `Hellblazer/inkling-ikv` was created on 2026-11-28 (Decision 2); in the local clone `origin` is the fork and `upstream` is Eriskii's.
- **Q**: qwen-code 0.15.6, `/opt/homebrew/lib/node_modules/@qwen-code/qwen-code/cli.js`
  (the globally installed CLI; P1 re-checks against the binary the SDK spawns).
- **T**: the GGUF's own `tokenizer.chat_template` (6,868 bytes, read from the
  header of the manifested `Inkling-2-Mini-Q4_K_M.gguf`; line numbers are lines
  of that template).

What the engine is:

- One `Engine` owns the GPU buffers through `RefCell`/`Cell` fields
  (`E src/engine.rs:395-405`), so it is not `Sync`: one thread must own it. The
  web UI already uses the shape a server needs: a listener thread spawning a
  thread per connection, the engine loop on its own thread, shared state behind
  `Mutex`/`Condvar` (`E src/webui.rs:826-839`). It binds `127.0.0.1` only (`:825`).
- `Session` is single-stream. `prefill` appends tokens at `n_past`
  (`E src/session.rs:39-68`), `generate` decodes until EOS or a callback returns
  false, and after a stop the context is exactly "everything emitted so far"
  (`:70-75`). `Session::resume` restarts at a given `n_past` (`:32-35`).
  `prefill` asserts on a full context (`:45`) and the release profile is
  `panic = "abort"` (`E Cargo.toml`), so an oversized request kills the process
  unless the server checks first.
- Rollback is possible. Full-attention KV at positions below `n_past` is never
  rewritten, so truncating it is free. The rest of the state is the width-4 conv
  state and the 1,024-token SWA ring, and `Engine::snapshot`/`restore` copy
  exactly those two buffers (`E src/engine.rs:1021-1031`). Sizes from the
  allocation (`:538-540`) and constants (`:9-23`): SWA ring 40 slots x 2 x 8
  heads x 1024 x 128 x 2 B = 160 MiB; conv state 48 x 6656 x 3 x 4 B = 3.7 MiB.
  Dense FP16 full-attention KV is 8 slots x 2 x 8 x 128 x 2 B = 32 KiB per token:
  4 GiB at 128K, 8 GiB at 256K (matches `E README.md:33`).
- `batch.rs` is a paged multi-sequence engine with continuous batching and
  shared-prefix attention (`E src/batch.rs:1-7`, `:1828`), built for batch
  generation from fixed prompts. It is the long-run route to concurrent decode
  and is not used here.
- Metal shaders are compiled at load time from source embedded with
  `include_str!` (`E src/engine.rs:514`, `src/metal.rs:30`). The binary's hash
  therefore covers the shader source; the Metal compiler is the OS's.
- At `4be5bed` there was no `rust-toolchain` file, the `rustc` on PATH was 1.61.0,
  and the bead `ijzg` bench used 1.95. The erisinky commit G2a built
  (`234938483af0`) pins channel 1.95.0 in `rust-toolchain.toml`. `Cargo.lock` (v4) pins the five direct dependencies, nine third-party
  packages in all, with checksums.
- The default model path is LM Studio's (`E src/main.rs:12`; same in
  `I src/main.rs:8-9`), so every launch must pass `-m` explicitly.
- Upstream's own guidance: one engine process at a time, about 16.3 GiB resident
  (`E README.md:49`); native sampling temp 1.0 / top_p 0.95 / top_k 64, and greedy
  scored worse in agent loops (`:46`); dense beats sparse below about 70K
  context without `.ikv` (`:32`).

The chat template (T):

- Tools render first as `<|message_system|>tool_declare<|content_xml|>` plus the
  tool specs as compact JSON in which every object, at any depth, has its keys
  sorted (T:23-38; the sort is T:36).
- A `Thinking effort level: X` system message goes before the first non-system
  message; the default is 0.9 (T:4-21, T:45-47). The CLI maps `none`..`xhigh` the
  same way (`E src/main.rs:138-144`).
- Assistant turns render reasoning as `<|message_model|><|content_thinking|>...`,
  text as `<|content_text|>`, and each tool call as
  `<|message_model|>NAME<|content_invoke_tool_json|>{"name":NAME,"args":{...}}<|end_message|>`
  with `args` re-serialized compact and with only its top-level keys sorted, by
  case-sensitive code point (T:116-117). Nested objects keep the order they were
  written in. A repeated key keeps its first position and its last value. A
  JSON-string `arguments` is rejected (T:71-120). An assistant message's `name`
  labels its header and must equal the name of each of its calls (T:65, T:103).
  Every assistant turn ends with `<|content_model_end_sampling|>` (T:124-125),
  which is also the EOS token (id 200006 in the GGUF vocab).
- Tool results render as `<|message_tool|>NAME<|content_text|>...`. NAME is the
  tool message's own `name` when it has one (T:52). Otherwise it comes from
  `tool_call_id`: the names of every call with that id, across the whole
  conversation, are joined in message order, then call order (T:55-63). An id
  that matches no call gives an empty name (Decision 12).
- JSON numbers keep their source text and print as Python prints them, so tool
  schemas and arguments render exactly as T renders them: `1.0` stays `1.0`, and
  an integer of any size keeps all its digits.
- There is no generation prompt: the model emits `<|message_model|>` itself,
  which the CLI renderer swallows (`E src/session.rs:152`).
- The server cuts the rendered prompt into template text and message text. It
  tokenizes template text with special-token parsing on, and message text
  (content, reasoning, tool-result text, names, call arguments, tool
  declarations) with it off. A control marker such as `<|end_message|>` inside
  content therefore stays plain text. llama.cpp's server parses special tokens
  in the whole prompt, so the two differ here (Decision 11).

What qwen-code sends (Q):

- `stream: true` with `stream_options: {include_usage: true}`, and `tools` when
  any are declared (Q:156816-156821).
- `max_tokens` from `QWEN_CODE_MAX_OUTPUT_TOKENS` when set, otherwise
  min(model limit, 8K) (Q:155911-155936). The supervisor forwards
  `max_output_tokens` into that variable (`mcp-bridges/qwen-agent-server/src/session.ts:266-269`);
  the battery sets 16,384 (`extensions/qwen-toolkit/battery/run_battery.py:92`).
- It reads `delta.reasoning_content` (or `reasoning`) (Q:145919) and echoes it
  back on the assistant message of the next request (Q:145617-145619). It never
  sends `reasoning_effort` (no occurrence in cli.js), so the template default 0.9
  applies unless the server overrides it.
- `read_file` does not return raw file bytes. Each line is `trimEnd()`-ed
  (Q:84712), reads stop at 1,000 lines by default (Q:291450) or at a character
  threshold, and a truncated read is prefixed with `Showing lines A-B of N total
  lines.\n\n---\n\n` (Q:142951-142957).

What the supervisor needs from a backend: `/health` at the host root or
`/v1/models` for liveness, and `/props` with a `build_info` string when
`expected_build` is set (`src/backends.ts:526-600`). The agentic path sets
`OPENAI_BASE_URL` and `QWEN_MODEL` from the backend entry (`src/session.ts:245-252`).
`pin_only` keeps a backend out of every automatic selection (`src/types.ts:107`).
A server that answers those three routes needs no supervisor code change.

What inkling-ikv does today:

- Cartridges are keyed by FNV-1a 64 over the harness's own document framing,
  `// === FILE: <rel_path> ===\n<text>\n\n` (`I src/ikv.rs:578-587`,
  `src/harness/shadow.rs:136-160`). The harness re-hashes the file on disk before
  every mount and never mounts a stale cartridge (`shadow.rs:563-591`).
- The `IKV1` header carries `content_hash` (u64), vocab size and slot layout; it
  carries no model identity (`I src/ikv.rs:605-640`, layout check `:916`). A
  cartridge packed under a different quant of the same architecture would mount.
- On a `read_file`, the harness prefills the envelope tokens live, stitches the
  cartridge at the current position, and prefills the closing tokens
  (`I src/harness/worker.rs:1425-1470`).
- `DESIGN.md` describes an OpenAI proxy that matches tool-result text to
  cartridges by content hash ("Tier A", `I DESIGN.md:141-155`), with the rule that
  a mount is never keyed by path or mtime (`:223-226`), as its Phase 2
  (`:281-286`). None of it is implemented: `I src/` has no `/v1/chat/completions`.
- The crate depends on the engine by path, `inkling = { path = "../inkling-engine" }`
  (`I Cargo.toml:9`), so it cannot be consumed as a git dependency without
  editing that line.
- Measured upstream (M5 Pro, its own harness): whole-file and slice stitching at
  mean KL 0.014-0.020 with 16/16 argmax (write-up "Hybrid slicing";
  `I README.md:74`); blind multi-file stitching KL 0.015 after the 8-token sink
  strip (write-up, attention-sinks section); WHT-KV4 on disk and in the live
  pool removed cross-file attribution blur that K3V2 showed (`E README.md:39-41`).

Prior Inkling numbers on this Mac (bead `gajx`, T2
`inkling-2-mini-mac-trial-RESULT-2026-11-21`): Unsloth llama.cpp fork b12588-mix
with the dspark drafter, UD-Q8_K_XL, ctx 131072. Battery control, 3 repeats:
9/9, median 153 s, median 5 tool calls
(`extensions/qwen-toolkit/battery/results/run-013-2026-11-20-inkling-2-mini-q8-m4max-control.json`).
SWE-bench Verified gold-clean 25 (bead `gajx` plus the `hbjw` re-score; run-013
itself is battery only): 15/25, three empty patches from context
overflow past 131072, about 39 minutes per instance. Coder-Next MLX on the same
Mac: battery median 31.6 s (run-010).

## Decision

Serve Inkling 2 Mini from an OpenAI-compatible server written into the
Hellblazer fork of erisinky, admit the binary under RDR-016 as a reproducible
source build, hold it in a new keepalive-mac slot as a `pin_only` backend, and
measure it on the battery before any `.ikv` work. The `.ikv` segment cache was deferred within this RDR
(Decision 10) and then stopped at the design by Exp 0 on 2026-11-30; nothing for it was built. Its entry
conditions, the Exp 0 result and the unrun gates are under Deferred: .ikv segment
reuse (P4).

### In scope

1. **`inkling serve-openai`** in `Hellblazer/erisinky` (the module `src/openai/`,
   exported from `lib.rs`; a new subcommand so the existing `serve` is untouched).
   Reviewed P1 code: erisinky `132edf5` (beads gj36.2.12 to gj36.2.16). The
   build the slot serves since P3 is `9792189fa312` (manifest `erisinky@9792189fa312`),
   which adds erisinky PR #8 (the pinned head, item 4) and PR #9 (a one-token
   prefill fix, Phase 1 below) to the reviewed code.
   - Routes: `POST /v1/chat/completions` (streaming and not), `GET /v1/models`,
     `GET /health`, `GET /props` with `build_info` = `erisinky-<12-hex commit>`.
     Binds `127.0.0.1` by default; the supervisor is on the same Mac. `--host`
     takes another address and warns, since the server has no authentication.
   - `/health`, `/v1/models` and `/props` are answered on the connection thread
     from atomics and static state, never through the engine thread or the
     queue, so a probe is answered during a long prefill. `/health` and
     `/v1/models` return 503 until the model has loaded; `/props` always
     answers. `/health` also reports the queue depth, whether the engine is
     busy, its heartbeat age, the committed length, the prefix counters and the
     parked-context counters (`parks`, `swaps`, `evictions`, `park_skips`,
     `parked_bytes`, `parked_entries`; item 4), and from `9792189fa312` the pinned-head
     counters `pin_restores` and `pin_bytes` (item 4). erisinky main after P3 adds
     `malformed_tool_calls` (PR #14) and `cancelled_prefills` (PR #20); neither is in the
     served build.
   - Threading as in `webui.rs`: accept thread, a thread per connection for
     HTTP parsing, one engine thread that owns `Engine` and the session, a FIFO
     job queue. The `Tokenizer` is not on the engine thread: it is one
     read-only `Arc` shared by the connection threads, which render and
     tokenize each prompt for the length guard (bead gj36.2.12). A streaming
     response gets `200` and `text/event-stream` as soon as its job is admitted,
     and while the job waits or prefills it sends `: ping` comments every 10 s,
     so a client timer does not see a dead connection.
   - HTTP limits: request body 8 MiB (413 above it; 411 with no
     `Content-Length`, 501 for chunked), request head 16 KiB and 64 headers
     (431), 64 connections (503 with `Retry-After` beyond), a queue of 16 jobs
     (503 with `Retry-After`), and 2 parse-render-tokenize steps at once (503
     after a 5 s wait). The source is `src/openai/server.rs`.
   - Source layout: the server is the module `src/openai/` (`request`,
     `render`, `convert`, `parse`, `sse`, `guard`, `prefix`, `engine_api`,
     `server`, `reqlog`, `launch`), exported from `lib.rs`.
   - A Rust renderer for exactly T: tool declaration, effort placement, tool
     result headers, assistant reasoning, content, canonical tool-call `args`,
     the closing `<|content_model_end_sampling|>`. Incoming `arguments` strings
     are parsed and re-emitted with their top-level keys sorted, which is what T
     requires (T:106-117). The renderer returns the prompt as template text and
     message text, which the server tokenizes differently (see The chat template
     (T)).
   - Output parsing: thinking becomes `delta.reasoning_content`, text becomes
     `delta.content`, each `<|content_invoke_tool_json|>` block becomes one
     `tool_calls` entry whose `arguments` is the `args` object re-serialized
     exactly as T will render it back, so the next request re-tokenizes to the
     same ids (checked on five real captured turns, `tests/openai_roundtrip.rs`).
     A tool call that does not parse is passed through as content with a logged
     warning. Tool-call ids are `call_<start ms>_<counter>`, both in hex, with a
     process-wide counter, so an id is never issued twice. `finish_reason` is
     `tool_calls`, `stop` or `length`. A plain reply always carries `usage`; a
     stream carries it in its last chunk only when the request sets
     `stream_options.include_usage`. `usage.prompt_tokens_details.cached_tokens`
     is the part of the prompt the engine did not have to prefill.
     `<|content_invoke_tool_text|>` (id 200057) is surfaced as text with a logged
     warning until a sample shows its format.
   - Sampling: request `temperature`/`top_p`/`top_k`/`seed`, defaulting to
     1.0/0.95/64. A temperature below 1e-6 (0, a negative one, NaN) decodes the
     argmax. `top_k` 0 turns the top-k cut off. A request with no `seed` gets
     its own non-zero seed, derived from the server's `--seed` and the request
     number, so two such requests differ and a run repeats from its base seed.
     `max_completion_tokens` is preferred over `max_tokens`; either counts
     thinking tokens. An absent `max_tokens` is lowered to `min(16384, the room
     left in the context)` (an orchestrator policy, bead gj36.2.12; 16,384 is the battery's
     `max_output_tokens`), and only a prompt with no room is refused. An explicit
     `max_tokens` that does not fit stays a 400 (Sam, 2026-11-29; Decision 12).
     Effort: request `reasoning_effort` or `reasoning.effort` when present, else
     the server's `--effort` flag. Request fields the server does not read
     (`stop`, `tool_choice` among them) are ignored.
   - Prefix reuse: the engine thread keeps the committed token list. Each
     request is rendered and tokenized (with the template/message split above), the longest common prefix with the
     committed list is found, and only the suffix is prefilled. Two checkpoints
     per live context hold `Engine::snapshot()` output and the next-token
     logits (about 164 MiB each): one at the end of the current prompt and one
     at the end of the prompt before it (Sam, 2026-11-29, his option 2, in place
     of a checkpoint at the end of the last generation). A request that
     diverges inside the last turn restores the latest checkpoint at or before
     the divergence and prefills from there. Because a checkpoint carries
     logits, an exact retry of the last prompt is a restore alone and prefills
     nothing. A request that diverges before both checkpoints is a full
     re-prefill, counted apart from rollbacks. Each request writes one log line
     of 19 `key=value` fields in fixed order on the served build `9792189fa312`
     (17 at `132edf5`, 18 from `2349384`, erisinky PR #7, which added `swapped`, and 19 from
     `9792189fa312`, PR #8, which added `pinned`; `src/openai/reqlog.rs`): `ts`
     (epoch ms), `req`, `outcome`, `status`, `prompt_tokens`,
     `prefilled_tokens`, `committed`, `lcp`, `rollback` (the depth, or `none`),
     `restore` (`exact` or `none`), `full_reprefill`, `prompt_s`,
     `decode_tokens`, `decode_s`, `decode_tok_s`, `peak_ctx`, `finish_reason`,
     `swapped` (`yes` when a parked context was swapped in for the request, so
     `committed` and `lcp` are that context's; item 4) and `pinned` (last; added
     by erisinky PR #8, bead eza3, item 4). Readers parse the line by key name, so
     a build that appends keys still parses (the metrics extractor does).
     `restore=exact` is not a rollback and does not count in the G1d rate. So a
     template mismatch shows up as a rate, not a silent slowdown. Refused and
     skipped requests are logged too, with `-` for what they cannot know.
   - Guards: the connection thread renders and tokenizes the prompt and checks
     that it plus the request's output budget fits the context; a request that
     does not gets a 400 `context_length_exceeded` before any header and is never
     queued. The engine thread checks again before prefill, and if the check
     fails after a stream has opened, the stream ends with an error frame. A
     client that disconnects, in a stream or in a plain reply, stops generation
     at the next token; a job whose client left while it was queued is skipped.
     Prefill itself is not cancelled on the served build `9792189fa312`; on erisinky
     main it is, between chunks (erisinky PR #20, bead ri8y; item 4, Cancelled prefill).
   - Context `-c 131072` (what `gajx` ran), dense FP16 KV. No `--kv8`, no
     `--kv-disk`, no sparse pool in this cycle; `serve-openai` refuses those
     flags and the run-only sampling flags. `--ctx` is capped at 262080, the
     most the dense cache's 32-bit offsets allow, and a larger value exits
     before the port is bound.
   - Flags: `-m`, `-c`, `--port`, `--host` (default 127.0.0.1), `--effort`
     (default 0.9, used for requests that name none), `--model-name` (default
     `inkling-2-mini`), `--token-log PATH` and `--seed`. `--token-log` appends
     the sampled ids, one request per line, without the end-of-sampling token, in
     `run` and in `serve-openai` alike (G1b compares the two).
   - New dependencies: none. `multistream::parse_json` (already used by
     `webui.rs:11-14`) handles OpenAI request bodies, with changes to
     `src/multistream.rs`; `Cargo.toml` and `Cargo.lock` are unchanged from
     `4be5bed`, so the dependency set item 2 pins is the one it already
     recorded.

2. **Source-build runtime provenance** (RDR-016 extension, in this repo).
   Merged as PRs #171 to #177 (beads gj36.3.2 to gj36.3.7 and tm5w). The commands
   below are documented in `docs/MODEL_PROVENANCE.md`.
   - Allowlist key `source_repos: ["Hellblazer/erisinky"]` (`Hellblazer/inkling-ikv` is added at P4 entry; see Deferred), distinct from
     `runtime_repos` (release assets) and `overlay_repos`.
   - Schema: `trust_tier` gains `self-built`, allowed only for `kind: runtime`
     with `format: binary`, `source: {host: local, repo, revision}` and a
     `build` object; `register` and `add-runtime` cannot write one. `build`
     records `repo`, `commit` (40-hex), `commit12`, `rustc_vV`, `cargo_V`,
     `cargo_lock_sha256`, `remap_targets`, `link_args`, `target_dir`,
     `build_command`, `build_env` (`ERISINKY_COMMIT`), `macos_sdk`, `ld_v`,
     `clt_pkg_version`, `reproduced_on` (the distinct build hosts) and `builds`
     (one `{host, worktree}` record per build, the checkout's realpath, with an
     optional `note`). No other key is accepted. `validate` holds the
     pinned recipe below (the link args, the remap targets, the target-dir and
     rustc 1.95.0), so a hand-edited entry cannot weaken it there; what the
     serve path checks is under `check-path` below.
   - Identity. The commit and the binary hash are separate and are never used
     for each other. The manifest id is `erisinky@<commit12>`. `/props`
     `build_info` and the backend's `expected_build` are `erisinky-<commit12>`,
     from the commit baked in at build time through `ERISINKY_COMMIT`, which is a
     pinned build input. `files[]` holds one entry, the binary's sha256 and size,
     at `erisinky-<binsha12>/inkling`, where `<binsha12>` is the first 12 hex of
     that sha256.
   - `provenance.py add-source-build --repo --commit --worktree --binary --facts
     --build-command --host mac` records the entry. The facts file is the JSON
     that `scripts/erisinky/build-facts.sh` prints in the build worktree; the
     RUSTFLAGS and target-dir are read from it, not inferred. It refuses,
     writing nothing, unless: the repo is in `source_repos`; the worktree `HEAD`
     equals the commit, the worktree is its repository's top level and `git
     status --porcelain --untracked-files=all` is empty; the facts were taken in
     that worktree, name the same commit, report a clean tree and carry
     `erisinky_commit` equal to it; `rust-toolchain.toml` at the commit pins
     `1.95.0` and the facts' `rustc -vV` is the 1.95.0 release; the RUSTFLAGS
     hold two distinct remap targets, `/build/erisinky` and `/cargo` (either may
     repeat), and no link arg but `-C link-arg=-Wl,-S`; `target_dir` is the pinned path
     `/tmp/erisinky-build/target`; the binary's sha256 and size equal the
     facts'; no entry with that id exists; and GitHub's commit lookup for the
     repo answers with that sha (the lookup also resolves a commit that exists
     only in another fork of the repo's network, bead ty5r). It needs Python 3.11
     or later. It records `--build-command`, the exact command the build ran,
     and does not parse it, so `--locked`, `--offline` and the order of `cargo
     fetch` and `cargo build` are the builder's to follow, not checked.
   - RUSTFLAGS are compared by meaning, never as a string. The string is split
     on the ASCII space only, as cargo 1.95.0 splits it. `--remap-path-prefix=FROM=TO`
     and `--remap-path-prefix FROM=TO` are both read, and `-C link-arg=X` and
     `-Clink-arg=X`. The FROM sides are host paths and are not compared, so two
     checkouts at different paths give equal flags. A token holding a quote, a
     backslash, or any whitespace or control character other than the space is
     refused by name.
   - `check-path` gains `--verify-sha256`. It hashes the bytes at PATH, read
     through a descriptor opened without following a symlink, and compares them
     with the matched file's sha256. It refuses a missing or non-regular file, a
     symlink and a file over 512 MiB, the size being read before any byte. The
     cap is on size alone. After the hash passes it also vouches for the entry,
     because the keepalive runs `check-path` and not `validate`: a self-built
     entry must pass the manifest schema and `check_self_built_entry`, the checks
     `validate` applies, which pin rustc 1.95.0, the link args, the remap targets
     and the target-dir; an entry that is not self-built but puts a file under an
     `erisinky-*/` directory is refused; an unreadable schema or allowlist
     refuses. Without the flag `check-path` is unchanged: membership, status and
     size. The GGUF stays size-checked. The flag narrows
     the window and does not close it: hashing a descriptor and then exec'ing
     the path stays racy for a regular file renamed over or rewritten after the
     hash, and only the final path component is checked.
   - Reproducibility (G2a), on the laptop only (Sam's decision of
     2026-11-28, 017-research-16): the same commit built a second time, from a
     fresh checkout at a different path and with the pinned target-dir removed
     first, must produce the same sha256. `add-source-build` records the first
     build as `builds[0]`. `provenance.py record-reproduction --id --worktree
     --binary --facts --host mac` appends the second, from facts taken in the
     second checkout. Both builds are on one host, so `reproduced_on` stays one
     name and the second `builds` record is what shows the second build. It
     refuses, writing nothing: with `setup error: toolchain differs` when
     `clt_pkg_version`, `ld_v` or `macos_sdk` differ from the entry's (checked
     before the other comparisons; a toolchain difference is a setup error and
     not a reproduction result); with `inputs differ` when the commit,
     `erisinky_commit`, `rustc -vV`, `cargo -V`, the `Cargo.lock` hash, the remap
     targets, the link args or the target-dir differ; with `same checkout, not a reproduction` when the
     worktree is one already recorded, so a repeated call appends nothing; and
     with `not reproduced` when toolchain and inputs are equal and the sha256
     differs, which leaves a single-build entry and sends the route back to Sam.
     The second build uses the same Rust, flags and Command Line Tools, so it
     exercises the path remaps and any nondeterminism; the Mach-O header records
     the SDK and ld versions (017-research-12) and the debug map records paths
     (017-research-13). The one cross-host check, on hellmini, matched (sha
     8a0cdf44, 017-research-16) and stays on record.
   - What the record attests. Two `builds` records at distinct checkout paths,
     with equal toolchain and inputs and a byte-equal binary, attest that and no
     more. They do not show that the pinned target-dir was removed before the
     second build, that the binary is not a copy of the first build's (the facts
     name the worktree they were taken in, but they are unauthenticated JSON), or
     that no ignored file was in the checkout (`git status` does not list them).
     `--note` carries the recorder's own claim on those points, and nothing
     checks it.
   - The verified binary is copied to
     `~/.qwen-coprocessor-stack/runtimes/erisinky-<binsha12>/inkling` on internal
     storage and served from there. No command makes the copy; the keepalive
     refuses a binary that is not in an `erisinky-<hex>/` directory. A later
     `cargo build` in the erisinky checkout then cannot change what the keepalive
     runs.
   - Unit tests in the RDR-016 style: stdlib `unittest`, a fake GitHub API on
     port 0, a throwaway git repo as the worktree, no network.

3. **keepalive-mac slot `inkling-mac` on :8086**, modelled on coder-mac. Merged
   as PRs #177 and #179 (beads gj36.3.7, mfe3):
   - `INKLING_ENABLED` defaults to 0 in the script and stays 0 there (P3 passed and Sam kept the slot off; the live plist sets 1 and the off-file holds the slot down, see Consequences); with 0 the slot
     does not probe :8086, look for a process or reap one. `INKLING_MANIFEST_ID`
     defaults to `erisinky@unset`, which names no entry, so an enabled slot
     refuses, with `REFUSING` in the log, until a real `erisinky@<commit12>`
     entry exists and is named. An off-file
     `~/.qwen-coprocessor-stack/inkling-mac.off` stops the server within one tick
     and holds it down.
   - `INKLING_PAT="^${INKLING_RUNTIMES_RE}/erisinky-[0-9a-f]+/inkling serve-openai .*--port 8086( |\$)"`
     (`scripts/ops/keepalive-mac.sh`, `INKLING_PAT`; `INKLING_RUNTIMES_RE` is the
     runtimes directory as a literal in an ERE) matches an install directory
     `erisinky-<hex>` directly under that runtimes directory, with the binary as
     argv0, port 8086 only, end-anchored. It spares `:80861`, `:8085`, a binary in a
     build tree or a checkout, and an `erisinky-<hex>` directory elsewhere (bead
     41t3, dogv S6). A new binary hash under the runtimes directory still matches,
     so it reaps the old process, unless the adopt gate has refused it (below).
     `reap_pat`, `guard_single`, adoption and the
     shutdown trap all use it. The install path must have that shape, or the
     gate refuses even under `QWEN_PROVENANCE_ENFORCE=0`, since the pattern could
     not see the server.
   - One engine at a time: while any other `inkling` engine process runs (a CLI
     run, a bench out of a build tree), the slot refuses to launch and logs it.
   - Adoption of a server that outlived the previous keepalive (PR #179, bead
     mfe3; Sam chose to gate adoption, 2026-11-29). The process listening on
     :8086 must match `INKLING_PAT` and pass the adopt gate, and `/health` must
     answer 200 (serving) or 503 (still loading); it is then adopted with a fresh
     load budget. Anything else is not adopted. The adopt gate has three parts,
     in this order:
     - The command line (`inkling_argv_ok`). argv0 is the install-path binary
       (compared by realpath) and the subcommand is `serve-openai`. The
       allow-list is narrower than erisinky's parser, which takes the last of
       several `-m` flags: exactly one `-m` or `--model`, equal to the
       manifested GGUF; `--port 8086` once; `--host` absent or `127.0.0.1` once;
       and `-c`/`--ctx` and `--effort`, each with a value. Every other flag,
       `-m=PATH`, a positional argument or a path containing a space is refused.
     - `inkling_prov_ok`, the spawn gate below, on the files on disk.
     - A binary whose change time (ctime, `stat -f %c`) is later than the
       process start is refused as a stale image (`inkling_stale_ok`): the hash
       would vouch for a file the process never loaded. The ctime is used and
       not the mtime because `cp -p` and `rsync -t` restore the mtime and
       nothing can set the ctime; a later chmod, xattr change or hard link on the
       binary also refuses. A start time or change time that cannot be read
       fails closed.
     On a refusal the keepalive logs `ALERT inkling-mac adopt gate: <reason>` and
     leaves the server running. It never kills it: the tick runs neither
     `guard_single` nor `ensure_mlx`, so it neither reaps nor respawns, and the
     shutdown trap skips it. The gate retries after 60 s, then every 300 s, and
     repeats an alert for the same cause hourly. A pass is reused for its pid for
     an hour; a new pid is gated at once. The off-file is the one way to stop a
     server the gate refused. With `QWEN_PROVENANCE_ENFORCE=0` a refusal logs
     `PROVENANCE BYPASS` and the server is managed. A flag added to
     `start_inkling` must also be added to the argv allow-list, or the gate
     refuses the keepalive's own server; the keepalive's test feeds the line
     `start_inkling` launched to the gate, so one added without the other fails
     the test (gj36.3.9 S3). After `INKLING_MANIFEST_ID` changes, the old
     server's argv0 is no longer the manifested binary, so the gate refuses it and
     it is not replaced; stop it with the off-file, then remove the off-file.
   - A foreign listener: a process on :8086 that `INKLING_PAT` does not match (a
     hand-run engine, any other server) is outside what the keepalive launches or
     adopts. It is not gated, never reported up, never killed, and no engine is
     started beside it. The keepalive logs `ALERT inkling-mac: foreign listener`
     at start, for each new pid and then hourly (Sam, ask
     inkling-foreign-listener, option a, alert only, 2026-11-29; PR #180).
   - Provenance gate, at each spawn and in the adopt gate: `check-path` for the binary
     (`--id erisinky@<commit12>`, with `--verify-sha256`, so a same-size changed
     byte is refused) and for the GGUF (`--id inkling-2-mini-gguf@23c938b0`, with
     `--size` only; the 17.5 GB file is never hashed at spawn), plus a count
     assert of 2, as `coder_prov_ok` does. Each interpreter call is bounded at
     20 s and a timeout is a refusal. Same `QWEN_PROVENANCE_ENFORCE=0` escape
     hatch, logged as `PROVENANCE BYPASS`; it does not launch what is not there.
     `PROV_MANIFEST`, `INKLING_MANIFEST_ID` and `INKLING_BIN` taken from the
     environment replace the gate's inputs, so each one that differs from the
     shipped default is logged as `override: ...` at start.
   - Readiness: `/health` (503 while the model loads, 200 once it has), plus a
     one-token completion until the first success after a spawn (the `coder_up`
     pattern); after that `/health` alone.
   - Memory backstop `INKLING_MIN_FREE_GB=27`: 16.3 GiB weights, 4 GiB KV at
     128K, up to about 1.6 GiB prefill scratch (0.4 MiB/token at a 4,096-token
     chunk, `I DESIGN.md:16`), the 4 GiB parked-context cap from item 4, and
     about 0.49 GiB outside that cap (the live context's two checkpoints, 0.33
     GiB, and the live context's `tip` snapshot during a swap, 0.16 GiB), and from
     `9792189fa312` the pinned-head snapshot, 0.16 GiB (item 4), also outside the cap. The
     sum is 26.4 without the pin and 26.55 with it, against the 27 floor (bead eza3
     records the 0.45 GiB of headroom); both round up to 27. G2f records the memory
     actually used (Phase 2, G2f). The backstop reads `free_gb`, which counts mapped
     weights as reclaimable and so cannot see the swap pressure that loading
     coder-mac beside inkling puts on the Mac (G2f: `free_gb` 49 while swap stood at
     24.3 of 25.6 GB). It is a floor for inkling's own footprint and not the control
     for that case; the next bullet is.
   - Mutual exclusion with coder-mac (bead mnz4, PR #196, merged 2026-11-30; live since
     the keepalive reload Sam chose that day, ask mnz4-reload, bead note 03:38). The keepalive never spawns or adopts the
     inkling slot while coder-mac's server is up (running, loading, or anything
     listening on :8085); that is the one rule that refuses an adoption. A tick that
     finds both servers up leaves both alone. Separately, a new inkling launch (not
     an adoption) is also refused while coder-mac's slot is enabled and
     `coder-mac.off` is absent, because coder-mac would start on its own tick and take
     the memory. In the other direction, coder-mac is not started while inkling serves.
     An inkling server already running stays managed when coder-mac's slot is enabled
     but its server is down, and a wedged one is restarted in place. The keepalive
     never kills the other server, and logs one `REFUSING` line per state change.
     Before that reload (2026-11-30 03:38) nothing enforced the exclusion; the
     off-files were the only switch. The rules are set out in `docs/USER_GUIDE.md`.
   - Backend entry: `id inkling-mac`, `url http://localhost:8086/v1`,
     `tier remote`, `capacity heavy`, `weight 1`, `ctx_size 131072`,
     `modality text`, `pin_only true`, `expected_build erisinky-<commit12>`,
     `no_schema true`, `no_tokenize true`. Written 2026-11-29 (bead gj36.3.12): in
     the live config (backup `config.json.bak-pre-inkling-mac-2026-11-29`) and in
     `config/coprocessor-pool-inkling-mac.example.json` (PR #183), field for field
     equal.

4. **Parked contexts** for interleaved sessions. With one live context, two
   qwen-code sessions alternating on the server would each re-prefill their
   whole history on every switch (28K tokens at 762 tok/s is 37 s). The engine
   thread keeps a byte-capped LRU of parked contexts (`src/openai/parked.rs`,
   `src/openai/prefix.rs`; erisinky PR #7, bead gj36.3.1; on erisinky main, weak
   entries go first, see Weak and strong below). `--park-bytes` sets the
   cap: the default is 4 GiB, and 0 turns parking off.
   - An entry holds the context's token list, a host copy of its full-attention
     KV for those positions, and up to three snapshots (conv state, window ring
     and logits, 164.4 MiB each): the live context's checkpoints, at most two,
     and a `tip` taken at the context's last position. The tip is the third.
     Conv state cannot be rewound, so a context swapped back in needs a snapshot
     at exactly its end; without the tip a swap-in would prefill the last
     generation again. An entry counts its KV (32,768 bytes a token), 4 bytes a
     token and its snapshots against the cap, and the store never holds more
     than the cap.
   - What serves a request is chosen by prefill cost, not by the longest common
     prefix. For the live context and for each parked one the server works out,
     from lengths alone, the plan the request would get (append, rollback to a
     checkpoint, exact retry or full re-prefill); the cost is the tokens that
     plan prefills. A parked context is swapped in only when its cost is strictly
     below the live context's, so a tie keeps the live context and copies
     nothing. Among parked contexts the cheapest wins, then the longer shared
     prefix, then the one parked more recently. Cost, because a parked context
     that shares a long prefix but has no snapshot at or below it would prefill
     everything anyway, and swapping to it would only throw the live one away.
     The match uses tokens only and never a session id, so it needs nothing from
     the client. The swap exchanges the KV block by block, so two whole copies
     are never in memory, then restores the parked context's tip; the usual plan
     runs on it after that.
   - A context is parked when it is set aside, by a swap or by a request that
     will re-prefill in full (a new conversation). A rollback or an append is the
     same conversation going on and parks nothing. A context under
     `MIN_PARK_TOKENS`, 2,048 tokens, is not parked, nor is one whose entry is
     larger than the cap. The oldest entries are evicted (on erisinky main, weak
     entries first, see Weak and strong below) to make room before a
     copy is made. The length guard runs first, so a refused request parks and
     swaps nothing.
   - Each park, swap, evict and park_skip writes one log line to stderr, with the
     tokens, the entry's bytes and the store's total bytes and entries after the
     action; a swap line also gives `lcp` and `prefill`, and a park_skip line the
     cap and a reason (`short`, `too_big`, `no_logits`, `snapshot_failed` or
     `export_failed`; from erisinky PR #17 also `would_evict`, and `park` and
     `evict` lines end in `weak=0|1`; see Weak and strong below). The request line gains the `swapped` key (item 1), and
     `/health` reports `parks`, `swaps`, `evictions`, `park_skips`,
     `parked_bytes` and `parked_entries`.
   - Size. A 32K context is 1.0 GiB of KV and 0.48 GiB of snapshots, 1.48 GiB, so
     4 GiB holds two of them (2.96 GiB), not three. It holds one context up to
     about 115K tokens, or two up to about 50K each. qwen-code's contexts start
     near 45K tokens (about 1.9 GiB), so two fit and three do not. About 0.49
     GiB sits outside the cap: the live context's two checkpoints (0.33 GiB) and
     the tip of the live context while a swap is under way (0.16 GiB).
   - Side requests. The z7dk classifier found none in its three captured runs
     (22 POSTs; the runs were too short to trigger compression or forked agents),
     and a context under 2,048 tokens is not parked, so short ones cost nothing.
     On the served build, a side request over 2,048 tokens re-prefills in full on the
     live main, which parks the main; with two 45K mains the store has about 0.22 GiB spare,
     so such a request can evict the other main. A client that rewrites its early
     history parks a context that never matches again and can push out a live
     one. Bead 2k83 handles both (erisinky PR #17, merged 2026-11-30, after the served
     build; next bullet).
   - Weak and strong (erisinky PR #17, bead 2k83; rules in the `src/openai/prefix.rs`
     module doc). A parked entry is weak or strong, decided when it is set aside, by
     the first rule that applies: (1) served once: weak, a side request (compression
     call, forked agent, recap). (2) Stale: weak. It shares more than
     `STALE_SHARE_TOKENS` (1,024) tokens beyond the pinned head with a request that
     replaces it (a full re-prefill or the pinned head's tail; a request served by a
     swap belongs to the swapped-in conversation and is never a rewrite of the live
     one), which is what the dead pre-rewrite copy of the request's own conversation
     looks like, even when that conversation had alternated. Stale is checked before
     resumed (the confirmation round found a main that alternated and then rewrote
     its history parked strong when resumed came first; Sam approved a third review
     round, which fixed it: 5c45c14, PR head d34f938). (3) Else swapped
     in from the store at least once: strong. (4) Else strong only if it starts with
     the pinned head; a multi-turn side agent with tools of its own that never
     alternated is weak. So a strong entry has been served twice or more, is not
     stale-looking, and has either alternated or starts with the pinned head. Room is
     made weak entries first, oldest first; a strong context then evicts the oldest
     strong one as before. A weak incoming context may evict weak entries only: when
     they cannot make its room, it is not parked (`park_skip ... reason=would_evict`,
     asked before the tip snapshot is taken) and the live main stays. It is a
     priority, not a drop: a weak context is still parked when there is room.
   - Why a threshold on what is shared past the head, not a fraction of the prefix:
     two qwen-code sessions share 92% of a 45K prompt (the tool declaration), so a
     fraction rule would drop the live main whenever a second session starts. Measured
     on the captured sessions (`tests/openai_tokenize.rs`): two sessions in different
     directories share 449 tokens past the 41,476-token tool declaration, two in one
     directory 3,663 (the same-directory figure is emulated by rewriting run-2's
     directory to run-1's, `tests/openai_tokenize.rs`). The measured limits, from the `prefix.rs` doc: (a) strong
     entries never age, so an abandoned main keeps its bytes until a strong context
     needs them and a weak one can never take them; (b) rule 2 cannot tell a rewritten
     history from a new third session in the same directory (the prompts are the same
     through the system and setup messages), so a main replaced by a new same-directory
     session is parked weak, evicted before a strong entry, and parked strong from
     then on if it is swapped back in; (c) a forked agent that shares the main's tool
     declaration is indistinguishable from a main by rule 4 until it alternates, and a
     multi-turn one that does can be parked strong; (d) a new main conversation set
     aside after its first request only is weak, so it cannot evict an established
     one, and if it comes back that is one full prefill; (e) with `--no-pin-head` rule
     4 never holds, and an unproven main is weak until it has alternated once; (f) a
     main A that a side request parked strong and that later returns with a rewritten
     history leaves its pre-rewrite context parked strong, until the LRU among strong
     entries evicts it (normally the oldest).
   - Evidence for the weak and strong rules (bead 2k83, PR #17 at d34f938, the
     author's laptop, one engine, alone): G1c `--swap` on the final code, append arm
     64/64 argmax, KL 0, MET; rollback arm 64/64, KL 0, MET. Tests (FakeContext): two
     mains plus one injected 5,000-token side request, where the earlier code evicts
     the second main; weak-first eviction; a rewrite parks the stale context weak; a
     stale context does not evict a main to get in; two sessions that share the head
     and the opening of the system message are not stale. Turning the weak rule or
     stale detection off fails them.
   - Cancelled prefill (erisinky PR #20, bead ri8y, merged 2026-11-30, after the served
     build). A prefill is made in the engine's 4,096-token chunks and the cancel check
     is asked between them, with one chunk in flight, so a client that leaves costs at
     most the chunk in flight, not the whole prefill (a 54,000-token prompt takes about
     130 s). The context is left at the last completed chunk: no logits, no snapshot (a
     checkpoint is a prompt's end), and the next request that starts with those tokens
     is an append from there. A prefill cancelled before the head's end takes no pin. A
     cancelled prefill is not a served turn: it moves no request or plan counter and
     not the conversation's turn count, and counts in `/health` `cancelled_prefills`;
     the request log line has `outcome=cancelled` with the partial `prefilled_tokens`.
     Measured: a 119,019-token prompt with the client closing at 15 s stopped at
     `prefilled_tokens=16384` at 19.98 s (the whole prefill is about 145 s); a
     real-engine test cancelled after two chunks, `prefilled_tokens=8192`, and the
     retry's greedy reply equalled a cold prefill's. A cold 47K prefill did not
     regress (`inkling run` 487.1 against 478.2 tok/s, `serve-openai` 98.0 against
     96.6 s); those numbers cannot tell one chunk in flight from a wait per chunk, so
     the CPU-encode and GPU overlap is verified by reading the loop, not measured.
   - A context is parked whole, so a new conversation that shares only the
     system prompt and the tools with a parked one still pays a full prefill (the
     90 to 98 s of G1d). Bead eza3 answered it (closed; merged as erisinky PR #8,
     205014b with fix 5b3e062): see Pinned head below.
   - Pinned head (PR #8, bead eza3, merged 2026-11-29). One pinned snapshot of the
     engine state at the end of the tool declaration, 41,476 tokens in the captures
     (the head shared by all 22 captured requests; sessions diverge inside
     qwen-code's system message, so the head is the tool declaration and not
     system plus tools). It costs about 164 MiB, sits outside `--park-bytes`, and
     serves every session that shares the head. A second session's first request
     prefilled 3,795 of 45,271 tokens in 10.5 s, against 106.5 s for the full
     re-prefill in the same run (`--no-pin-head`), with identical replies. One pin
     slot; alternating tool lists were not measured. A pin restore is counted in
     `pin_restores` and marked `pinned` on the request line.
   - Evidence recorded on bead gj36.3.1 (the author's laptop runs): switching
     between two interleaved 8K conversations fell from 10.1-10.6 s to
     0.24-0.31 s; after a swap-in, an append (48,546 tokens) and a rollback
     (47,230) gave argmax 64/64 and KL 0 against a full re-prefill, and the
     control with the restore switched off gave 62/64 and 63/64.

5. **Battery measurement** under the CLAUDE.md eval rules: control arm, 3
   repeats, serial, coder-mac off, `max_output_tokens` 16,384, a session config
   whose only eligible text backend is `inkling-mac` (the battery has no backend
   pin: `driver.ts` and `run_battery.py` pass none).

6. `.ikv` segment reuse: stopped at the design (Exp 0, Sam, 2026-11-30); nothing
   built; see Deferred: .ikv segment reuse (P4).

### Out of scope

- Running `inkling-ikv`'s TUI harness as a dispatch `agentKind` (considered in
  the Deferred section). It may still be tried by hand; it is not the integration.
- Pre-packing cartridges from the worktree's files (considered in the Deferred section). It may come
  back later as a cache warmer if P4's hit rate shows a need.
- The sparse `Kv256kPool` backend. It is deferred, not dropped. Revive it when
  SWE-bench shows context overflow past 131072 costing resolved instances (three
  of 25 did under `gajx`), or for work above about 100K context, where dense
  decode drops below sparse (`E README.md:32-33`). Its own gate would be the KL
  and argmax checks of P4 plus `effort >= 0.1`, which upstream says sparse
  multi-hop retrieval needs (`E README.md:45`).
- Concurrent decode through `batch.rs`, TokenDance/KVCOMM sharing
  (`kv_share.rs`), multistream and persona adapters.
- The box. The engine is Metal-only.
- Any pull request to `Eriskii/erisinky` or `Eriskii/inkling-ikv`. Pushing to
  the Hellblazer forks is fine; an upstream PR needs Sam's go for that PR.

### Bright line

The keepalive serves nothing on :8086 unless both the binary and the GGUF are in
`models/MANIFEST.json`, verified on host `mac`: the binary at its manifested
sha256 and the GGUF at its manifested size. It checks this at every spawn and at
adoption, and refuses otherwise, through the same logged escape hatch as every
other slot. The binary it launches or adopts is the copy in the install
directory, never a path inside a build tree. This holds for what the keepalive
launches and adopts, and no further. A listener on :8086 that `INKLING_PAT` does
not match, such as a hand-run engine, is not gated: it is never treated as up,
never killed, and nothing is started beside it, and the keepalive alerts about it
at start, for each new pid and hourly. A server the adopt gate refuses is left
running and alerted about, not stopped. The supervisor's `expected_build` probe
checks the commit, not the binary hash. A cached KV segment would be mounted only under a key computed
from the exact bytes in the current request and the served GGUF's sha256; this
last rule is moot while P4 is stopped, since no segment is cached or mounted.

### Approach

Phases run in order; each has entry criteria, a gate, and the result that
falsifies it. A gate that fails stops the plan at that phase, and the result is
recorded on the bead.

**P0: Fork preparation (Hellblazer/erisinky).** Add `rust-toolchain.toml`
pinning 1.95.0; capture three real qwen-code request bodies by pointing one
`qwen_oneshot` at a logging stub. That settles what this CLI version actually
sends (tools, stream, `max_tokens`, reasoning fields) before the renderer is
written. Exit: the captures are committed to the fork as test fixtures.

P0 result (bead z7dk, closed 2026-11-28; T2 `017-p0-request-log`): the qwen-code 0.15.6 request log, three captured runs, 22 POSTs (8, 10 and 4), went through `scripts/erisinky/classify_requests.py`, the review-fixed version (commit b44aece, 29 tests; it lives on branch `feature/qwen-coprocessor-stack-z7dk-classify-requests`, not on main): 0 side requests and 0 prefix breaks. The runs were too short to exercise compression or forked-agent side requests, so the zero is not evidence for G2e or parked contexts.

#### Phase 1 (CLOSED, 2026-11-29): Endpoint (fork, item 1)

Closed on erisinky `132edf5`, bead gj36.2; results are under each gate and in
017-research-18. Test-first: template-render fixtures, output
parser fixtures, SSE framing, the prefix and rollback logic against a fake
engine trait, then the real engine. Gates:

- G1a, template parity. On at least 50 fixture conversations (the P0 captures
  plus synthetic ones covering reasoning, multiple tool calls per turn, tool
  errors, non-ASCII arguments), the Rust renderer's token ids equal the ids of
  T rendered by a reference Jinja implementation that supports T's
  `{% generation %}` tag (`transformers` in a throwaway venv on the laptop) and
  tokenized by `Tokenizer::encode`, both sides with the same template/message
  split (the reference text is cut at the Rust segment boundaries, which is
  allowed only when the two texts are byte-equal). G1a runs in two modes.
  Request mode sends the fixtures through the request path the server uses (126
  fixtures). Renderer-direct mode sends 24 fixtures straight to the renderer, for
  the constructs the request layer refuses (image and audio parts, numeric
  effort and others). A conversation that T itself refuses passes when the Rust
  side refuses with T's message. Falsified by any mismatch in either mode.
  Result, 2026-11-29 (erisinky `06cfb7d`, bead gj36.2.9): request mode 126 of 126
  PASS, renderer-direct mode 24 of 24 PASS. The non-vacuity check, a reference
  with one character changed, FAILs as required in both modes.
- G1b, server equals CLI. For one rendered agent prompt, greedy decode through
  `serve-openai` and through `inkling run --raw --greedy -f` produces identical
  tokens for 256 positions. Falsified by any difference. A second check,
  `inkling check --ref` (`E src/main.rs:245-309`) against a llama.cpp reference
  dump, applies, since `llama.cpp@b12649-macos-arm64` loads the Q4_K_M (Key
  discovery, 017-research-7); its
  bound is upstream's published parity (61/61 argmax, worst KL 0.0026 on decode,
  read as below 0.00265 under Sam's ruling of 2026-11-29, Decision 12, made after
  the M4 Max measured 0.002639 and applied to this gate text afterwards;
  25/25, worst 0.0069 after a 2,379-token prefill; `E README.md:150`). The
  dumper `tools/ref_logits.cpp` is built against the llama.cpp b12649 headers
  from the manifested `llama.cpp@b12649-xcframework` (bead z5od, PR #167), and
  linked against the manifested b12649 macOS dylibs of
  `llama.cpp@b12649-macos-arm64`. The 240 `llama_*` declarations in those
  headers equal the exports of that dylib.
  Result, 2026-11-29 (erisinky `132edf5`, beads gj36.2.18 and gj36.2.19):
  the server and `inkling run --raw --greedy` wrote identical token ids for the
  last request of capture run-1 (47,831 prompt tokens). Both stopped at EOS
  after 31 generated tokens, at the same position, which the bead's accept rule
  counts as identical (identical for 256 positions, or up to EOS when both
  stop there at the same position). The reference check, with both b12649
  artifacts verified in the manifest: decode 61/61 argmax, worst KL 0.002639;
  25/25 argmax after the 2,379-token prefill, worst KL 0.005547. On the decode
  bound, Sam ruled on 2026-11-29 that the 0.0026 copied from upstream is read at
  the precision it was published in, two significant figures measured on an M5
  Pro, so the bound is below 0.00265 (Decision 12); the M4 Max measured
  0.002639.
  Amendment, 2026-11-30 (bead rdm2, erisinky PR #22; `ref/g1b/RESULT-2026-11-30.txt`
  in erisinky; T2 `erisinky-rdm2-pair-kernel-RESULT-2026-11-30`): a multi-prompt G1b
  for the port of upstream PR #3. The single-prompt bound above (25/25 after the
  2,379-token prefill, worst KL 0.0069) is unchanged and the port misses it: on
  `g1b-long` the pair path scores 25/25 argmax and worst KL 0.011567, against 0.005547
  for the fallback (`INK_NO_HGEMM=1`). The debugger found no pair-kernel defect: the
  layouts are verified at load, the Apple7-9 `matmul2d` accumulates in f32 (tests
  `fp16_gemm_accumulates_in_f32` and `attn_bias_tensor_op_is_f32` fail under a
  half-precision mutation), and a stage bisection only moved the worst position
  while the summed KL stayed. It read the single-prompt miss as a draw between two
  f16 implementations. Sam decided on 2026-11-30 to judge the PR #3 port by a
  multi-prompt G1b (a change to the criteria for this decision, bead rdm2 note).
  Rule, fixed before any run: PASS iff, on every prompt, the pair path's argmax
  agreement is at least the fallback's, and the pair path's summed KL over all five
  prompts is at most the fallback's. The five prompts, fixed before the run, each
  against llama.cpp b12649 reference logits (batch 1, 24 generated tokens, 25
  counted positions): `g1b-long` (`ref/long_prompt.txt`, the existing G1b prompt);
  `readme` (the first 7,000 bytes of erisinky's `README.md` at 84f1f55); `agentic`
  (the G1a fixture `p0-run1-req08` rendered by the server path, cut to the longest
  suffix that starts at a `<|message_` control token and is at most 2,500 tokens);
  `source` (`src/tokenizer.rs` from the top, raw text, cut at the last line end with
  at most 2,500 tokens); `prose` (one user message "Summarize the following text in
  plain language." plus erisinky's LICENSE from the top, cut at the last paragraph
  end so the rendered chat is at most 2,500 tokens). Result (erisinky `208b0d5`,
  again after the rebase and on `2373fcc` with identical logit hashes; M4 Max,
  `inkling-2-mini-gguf@23c938b0`; `tools/g1b_multi.sh`): PASS.

  | prompt | prefill tokens | pair: argmax, worst KL, summed KL | fallback: argmax, worst KL, summed KL |
  |---|---|---|---|
  | g1b-long | 2,379 | 25/25, 0.011567, 0.021921 | 25/25, 0.005547, 0.013906 |
  | readme | 2,497 | 24/25, 0.006104, 0.042388 | 24/25, 0.006695, 0.046883 |
  | agentic | 2,450 | 25/25, 0.011098, 0.038245 | 25/25, 0.019613, 0.057378 |
  | source | 2,477 | 25/25, 0.056372, 0.130918 | 25/25, 0.043029, 0.117032 |
  | prose | 2,457 | 24/25, 0.026762, 0.153430 | 24/25, 0.072630, 0.252532 |
  | all five | | summed KL 0.386902 | summed KL 0.487731 |

  Argmax pair >= fallback on all five prompts and 0.386902 <= 0.487731. Non-vacuity on
  every run: 25 counted positions, no layout fallback on the default run, and the
  two logit hashes differ. A long prompt, fixed before its run and reported apart
  from the five: `long28k` (erisinky's `src/engine.rs` head, raw text, a
  27,982-token prefill that crosses the 4,096-token chunks and the 1,024-token
  sliding window; `-c 32768`; reference logits for the last 25 positions only): pair
  25/25, worst KL 0.042724, summed 0.108308, against fallback 24/25, 0.071289,
  0.219249: PASS under the same rule. The pair path met the rule and the
  single-prompt bound stays missed: the multi-prompt rule is how the port was
  judged, not a pass of the 0.0069 bound. Prefill on a quiet laptop (adjacent runs):
  +23% at 2.4K (1,325.7 and 1,326.3 against 1,074.3 and 1,073.5 tok/s) and +40 to 45%
  at 28.5K (1,116.8 and 1,159.7 against 800.4 tok/s); decode is unchanged (the decode
  kernels are shared). The pair kernels are guarded on the quad-only paths (batch,
  256K, offload, multistream; persona refuses on the pair layout). The port is
  merged (erisinky PR #22, 2026-11-30) and is not in the served build.
- G1c, prefix reuse. On a captured 10-turn conversation, decoding after
  incremental prefill (including one forced rollback) and after full re-prefill
  agree on argmax at 63 of 64 positions or better, worst KL at most 0.01. The two
  paths chunk the prefill differently, so exact equality is not expected.
  Falsified below either bound.
  Result, 2026-11-29 (erisinky `132edf5`, bead gj36.2.20): on capture run-2
  (10 requests, final prompt 48,707 tokens) with a forced rollback of 249 tokens
  at request 6 (1 cold start, 1 rollback, 0 full re-prefills), argmax 64/64,
  mean and worst KL 0. The non-vacuity checks (B against B, B against B') give
  64/64 and KL 0; the control with restore disabled fails at 63/64 and worst KL
  2.298e-2.
- G1d, qwen-code end to end. Three `qwen_oneshot` runs pinned to a hand-launched
  server each complete a task that reads, edits and tests a file, with every
  tool call parsed, no `upstream_api_error`, and a rollback rate under one in
  ten requests. Falsified by a parse failure, an API error, or more rollbacks.
  Result, 2026-11-29 (erisinky `132edf5`, bead gj36.2.21; hand-launched on
  :8086 behind a temporary `pin_only` backend, config restored afterwards): four
  `qwen_oneshot` coding tasks, each completed with its tests passing on an
  independent run. 25 requests served: 0 tool-call parse failures, 0
  `upstream_api_error`, 0 rollbacks and 0 exact restores. A request that
  queued behind a 346 s stream waited about 330 s and was served once, with no
  retry, so the headers and pings kept qwen-code's 120 s timer from firing (the
  supervisor's own 300 s oneshot timeout did expire, and the session
  continued). A 160,015-token prompt got 400 `context_length_exceeded` and was
  never queued.
  Finding, not a design change: the log shows 5 full re-prefills. Three were new
  qwen-code sessions whose first prompt shared 41,942 to 45,303 tokens (system
  prompt and tools) with the cached context and still paid 90 to 98 s each,
  because the only checkpoints sit at the last two prompt ends, beyond the
  shared head. The other two were the curl test and the request queued behind
  it. None was a side request. This is the case the entry condition of bead eza3
  (periodic prefill-chunk checkpoints) asked for. It is input for P2 or P3 and
  changes nothing in P1.
- After P1: the served build. The build the slot has served since P3 is erisinky
  `9792189fa312`, not the `132edf5` that P1 closed on. It carries two later merges.
  PR #8 (bead eza3) added the pinned head: the request line has 19 keys with
  `pinned` last, and `/health` reports `pin_restores` and `pin_bytes` (item 4). PR #9
  (bead und7, the port of upstream Eriskii/erisinky PR #2; 82bd5c1, tests ae0f032,
  c563ff7) made `mix_t` always use the batch kernel: a one-token prefill batch went
  to the single-token kernel, which does not read the batch layout, and gave
  wrong logits that varied run to run (KL 0.06 to 16 upstream). Prefix reuse can
  send a one-token suffix after a restore, so the fork was exposed. G1a to G1c were
  re-run on c563ff7, the tree of PR #9, which is identical to the served `9792189fa312`
  (`git diff --stat c563ff7 9792189` is empty; `9792189` is the merge of PR #9 onto PR #8),
  and are recorded on beads eza3 and und7:
  `inkling binv` identical at every split including the 41,476-token head; G1a
  126/126 and 24/24; G1c every arm including the pin (live and swapped, 64/64 at
  KL 0, with failing controls); G1b decode 61/61 at worst KL 0.002639 and 25/25
  after prefill at worst KL 0.005547, equal to the baseline above. G1d was not
  re-run, and its rollback rate is not comparable to the build under it: a same-conversation
  early edit now counts as a pin restore, where it was a rollback. The one-token
  fix and the pin are on the laptop only (the fp16 prefill kernels of upstream PR #3
  were not merged when P1 closed; they merged on 2026-11-30 as erisinky PR #22, bead
  rdm2, judged by the multi-prompt G1b under G1b above, and are not in the served build).

#### Phase 2 (CLOSED, 2026-11-29): Provenance and keepalive (this repo, items 2-4)

Closed on 2026-11-29, bead gj36.3. Code reviewed and merged the same day: items 2 and 3 as PRs #171 to #177 and #179 to #181 in this
repo (the manifest entry is #181), the example config as #183, item 4 as erisinky PR #7. Results are under each gate. G2a, G2b, G2d and G2e met; G2c falsified at the first spawn of each new binary path (silent hang until a manual Full Disk Access grant: 47 min on 2026-11-29, about 20 min for the P3 binary; an unattended restart of an already-granted path passes); G2f is a measurement.
G2a was repeated for the P3 binary (below). G2b to G2e were not re-run on
`9792189fa312`: they ran on earlier builds, G2d on `234938483af0`, and G2e's swap plan
changed when the pin arrived (a second session's first request now prefills its suffix
from the pinned head instead of in full, so its "first request" is no longer
the case G2e measured). They stand as results of the builds they ran on.

Entry condition: none beyond P1. The earlier condition, hellmini installs approved to labrun before G2a, no longer applies: on 2026-11-28 Sam decided that G2a runs on the laptop only and hellmini returns to CI use (017-research-16).

Gates:

- G2a, reproducible build, on the laptop (Sam, 2026-11-28; 017-research-16).
  Two clean builds of the same commit have the same sha256: the second from a
  fresh checkout at a different path, with the pinned target-dir removed
  first. Both use Rust 1.95.0; `--locked`; the same RUSTFLAGS by meaning (the
  same remap targets, `/build/erisinky` and `/cargo`, and `-C link-arg=-Wl,-S`;
  the remap source paths are host paths and differ); the same pinned
  target-dir path; and the same Command Line Tools (017-research-12,
  017-research-13). The first build is recorded by `add-source-build` and the
  second by `record-reproduction` (item 2). A difference in
  `clt_pkg_version`, `ld_v` or `macos_sdk` between the two is a setup error and
  not a result. Falsified by a different sha256 with equal toolchain and inputs
  (`not reproduced`); then the binary stays a single-build `self-built` entry
  and the route goes back to Sam. The cross-host match on hellmini (sha
  8a0cdf44, an earlier build, not the served one) is the one-time evidence that
  these pins also hold across hosts.
  Result, 2026-11-29 (erisinky `234938483af0`, bead gj36.3.10): PASS. Both
  laptop builds gave sha256 `3bb579f7...076720` and 3,002,776 bytes: the first
  in `/Volumes/SanHell/tmp/erisinky-g2a`, the second in a fresh clone,
  `erisinky-g2a-2`, with the target-dir removed first. Toolchain: rustc and cargo
  1.95.0, Command Line Tools 27.2.0.0.1792721180, SDK 27.2. Commit, tree state,
  `rustc -vV`, `cargo -V`, the `Cargo.lock` hash, target-dir, `erisinky_commit`,
  SDK, `ld -v`, CLT version, remap targets and link arg were equal in both facts
  files; only the worktree and the remap source prefix differed. Nothing was
  written to the manifest.
  Result for the served build, 2026-11-29 (manifest `erisinky@9792189fa312`,
  recorded by `add-source-build` and `record-reproduction`): two laptop builds, the
  first in `/Volumes/SanHell/tmp/erisinky-r2a` and the second in a fresh clone at
  `erisinky-r2b`, each with the pinned target-dir removed first, gave the same
  sha256 `aacedf738229...` and 3,003,752 bytes, on the same toolchain (Command Line
  Tools 27.2.0.0.1792721180, SDK 27.2). The entry has two `builds` records and one
  `reproduced_on` host, as item 2 says it must.
- G2b, refusal. At each spawn the keepalive refuses a binary with one byte
  changed (the binary is hashed with `check-path --verify-sha256`, so a change
  that keeps the size is caught), a GGUF of the wrong size (size only), and a
  missing file, logging one `REFUSING` line per cause and a new line whenever the
  cause changes; with `QWEN_PROVENANCE_ENFORCE=0` it
  logs `PROVENANCE BYPASS` and launches, unless the binary or the GGUF is
  missing or the binary is outside an `erisinky-<hex>/` directory. The same
  gate runs on a server already listening on :8086 when the keepalive starts,
  and again when its pid changes and hourly. It refuses a server started with
  another model, port or host, with an extra or repeated flag, or whose binary
  changed after the process started (by ctime), and a changed binary or a
  wrong-size GGUF on disk. It logs `ALERT inkling-mac adopt gate` and leaves that
  server running, unadopted and not reaped. A listener that `INKLING_PAT` does
  not match is not gated; it is alerted about and left alone (item 3). Falsified
  by a launch or an adoption without a log line.
  Result, 2026-11-29 (bead gj36.3.13): PASS. Offline,
  `scripts/ops/tests/test-keepalive-mac-inkling.sh` logs `REFUSING` for a
  one-byte change, a wrong-size GGUF and a missing file (465 checks pass at PR
  #180). Live, a copy of the installed binary with byte 1500001 zeroed (same
  size, 3,002,776 bytes) at `runtimes/erisinky-000000000000/inkling`, named
  through `INKLING_BIN`, was refused at 08:19:40 with `sha256 mismatch` against
  the manifested `3bb579f7...`; :8086 stayed closed and no engine ran. With
  `QWEN_PROVENANCE_ENFORCE=0` added (08:20:38) the log shows `PROVENANCE BYPASS`
  and then the spawn of the tampered copy (pid 85377). The window closed after
  that one step: the 08:21:52 reload removed `INKLING_BIN` and the override, and
  the copy was deleted. Every launch had a log line.
- G2c, unattended start. Under launchd, not a login shell, a cold start reads
  the GGUF from `/Volumes/SanHell` and serves within `LOAD_BUDGET`. This is the
  TCC check: Full Disk Access is granted to `/bin/bash`, and it is not yet known
  whether a plain Mach-O exec'd by bash needs a grant of its own, the way
  `Python.app` did. Falsified by `Operation not permitted` or a silent hang.
  Result, 2026-11-29 (bead gj36.3.14): falsified at the first spawn of each new
  binary path: the gate's falsifier, a silent hang, fired on the first spawn (47
  minutes) and again for the P3 binary (about 20 minutes, below), and each ran only
  after a manual Full Disk Access grant. An unattended restart of an already-granted
  path passes: a clean reload after the grant served in 35 s. `launchctl
  bootstrap` at 08:21:52, the slot spawned at 08:21:56, and the first one-token
  completion returned 200 at +35 s (`LOAD_BUDGET` is 900 s). There was no
  `Operation not permitted` in `mac-keepalive.log` or `inkling-mac.log`; the
  served binary was `runtimes/erisinky-3bb579f77731/inkling`. The first
  attempt, a reload at 06:36, was the silent hang the gate names: the engine
  (pid 10704) never opened the GGUF for 47 minutes (6 MB resident, only its log
  open), and the gate's own interpreter lookup timed out. The bead records the
  cause as macOS TCC, a pending consent or a lost grant for the reloaded job or
  the new unsigned binary; it did not separate which. It ran only after Sam
  granted access (the bead records it as Full Disk Access). For a fresh install
  that means the binary, or the keepalive job that starts it, needs Full Disk
  Access or a TCC consent before it can read the GGUF on `/Volumes/SanHell`, and
  a missing grant shows no error. It recurred for the P3 binary,
  `runtimes/erisinky-aacedf738229/inkling` (bead gj36.4.4 note, recorded in
  `docs/USER_GUIDE.md`): its first spawn stalled about 20 minutes, vision-mac stalled
  with it, and a grant cleared it. Observed, then: each of the two new install
  directories stalled at its first launchd spawn until a grant was made, and a
  later spawn from the granted path ran. What the grant attaches to (the path, the
  binary's hash or the keepalive job) was not separated, so plan a grant for every new
  `runtimes/erisinky-<binsha12>/inkling` before its first spawn. The close critique
  (S1, S6) found that nothing enforced that grant. Mitigation: PR #199 (this repo,
  merged d5665e5 on 2026-11-30; live after an approved reload) adds a first-open fail-fast to the keepalive
  (`INKLING_FIRST_OPEN_S`, default 90 s): an engine that has not opened the GGUF by
  then is killed, an `ALERT` and a macOS notification name the binary to grant, and
  the path is refused for an hour (an engine that exits on its own is not counted; after a grant, touch then rm `inkling-mac.off` lifts the refusal). Its checks are offline; a real TCC block was not
  exercised (PR #199 body). While the engine was blocked, the keepalive's other
  children that read the same volume stalled too: vision-mac sat at 0% CPU in
  `Pre-loading model` and was respawned every 900 s, so production vision was
  down until the engine was stopped, and it recovered 42 s later.
- G2d, supervisor. `qwen_backends` lists `inkling-mac` healthy with
  `expected_build`; the same server started from a different commit reports
  unhealthy. No supervisor source change. Falsified if either probe result is
  wrong or a code change turns out to be needed (then that change gets its own
  bead).
  Result, 2026-11-29 (bead gj36.3.15): PASS, with no change under
  `mcp-bridges/qwen-agent-server/src`. `qwen_backends` listed `inkling-mac`
  healthy with `expected_build erisinky-234938483af0` (the first call, at 07:28,
  still showed the cached unhealthy state from the slot's earlier off window).
  During a 102,276-token prefill (252.6 s), `/health`, `/v1/models` and `/props`
  answered within 0.27 s on all 369 probes (123 per route). Four controlled
  streaming runs at `max_tokens` 16384 had no timeouts (the last: 50 rounds over
  4,048 SSE chunks, max 3 ms). C's parent, `562d58c8d869`, built with its own
  `ERISINKY_COMMIT` and hand-launched on :8086, reported
  `build_info erisinky-562d58c8d869`; after the 30 s health TTL `qwen_backends`
  listed `inkling-mac` unhealthy. Not attributed: two earlier streaming runs,
  with no control probe and a host load average of 45-61, had 8 of 98 probes
  over 1 s (decode ran at 35.7 and 36.7 tok/s against 54-68 in the clean runs).
  They did not reproduce, so a server-side cause is not excluded. Aside:
  `/health` `engine_heartbeat_age_ms` reaches about 232,000 during a long
  prefill; it tracks the engine loop, not the accept thread, and the route still
  answers in milliseconds.
- G2e, interleaving. Two concurrent `qwen_spawn` sessions pinned to
  `inkling-mac`: after each session's first request, no request prefills more
  than its new suffix plus 2,048 tokens. Falsified by a full re-prefill of a
  main-loop request on a switch. Side requests (chat compression, forked
  agents, recap) that re-prefill in full are counted and recorded as their own
  number, as in G1d, and do not gate (Sam, 2026-11-29, ask g2e-side-requests,
  option a). The check reads `prefilled_tokens`, `full_reprefill` and `swapped`
  from the request log and the swap lines (item 4).
  Result, 2026-11-29 (bead gj36.3.16, live slot, park cap 4 GiB): PASS on
  main-loop requests. Two `qwen_spawn` sessions pinned to `inkling-mac` ran at
  once, twice. Run 1 had `write_authority` off, so edit and shell were denied
  and its tasks did not complete; its traffic still counts. Run 2 completed both
  tasks (pytest 6 and 7 passed). Gated requests: 29 (15 and 14), at contexts of
  45.4K to 50.1K tokens. Excess over the new suffix was 0 on all 29, the largest
  prefill was 625 tokens, none was a full re-prefill, there were no rollbacks,
  and each switch had a swap line whose `prefill=` equalled the request's
  `prefilled_tokens`. The parked store peaked at 4,267,657,464 bytes (99.4% of
  the cap) and never passed it. Side requests: 0 seen, so 0 full re-prefills and
  0 tokens, recorded as their own number as Sam ruled. That count is a log
  proxy (the log holds no request bodies, so the z7dk classifier did not run)
  over short runs of 8 to 10 requests, below compression thresholds. Not done:
  the `--park-bytes 0` control arm and the eviction variant, both of which need
  a relaunch. The store held leftovers from the G2d probes at the start, and
  the three evictions in the window were those, not run-2 session contexts.
  Finding for eza3: each session's first request prefilled its whole 45.4K to
  45.5K prompt (63 to 78 s) although 41,937 tokens (system prompt and tools)
  were shared with the live context, so a second session does not reuse the
  shared head.
- G2f, coexistence. With vision-mac, embed and rerank up and a 128K context
  filled, peak memory and `free_gb` are recorded, and the backstop defers a
  respawn when it should. This is a recorded measurement, not pass/fail; the
  number feeds Decision 6 and checks `INKLING_MIN_FREE_GB`, 27 by sum (item 3).
  Result, 2026-11-29 (bead gj36.3.17; measurement, T2
  `inkling-mac-coexistence-2026-11-29`). With vision-mac, embed and rerank up,
  one request of 125,533 prompt tokens (`max_tokens` 16, context 131072; 303.8 s
  of prompt at 413 tok/s, a full re-prefill) went to the live slot, which first
  parked the live 47,796-token context (2.08 GB). The inkling process's sampled
  footprint peaked at 12.58 GB (IOAccelerator 7.42 GB, large mallocs 4.79 GB for
  two parked contexts); mapped weights are not in that figure and the first
  40 s were not sampled, so it is a floor. System wired memory went from 6.19 GB
  to a peak of 31.76 GB and back. The keepalive's `free_gb` went from 51.88 to a
  minimum of 37.75, 10.7 GiB above the 27 floor; `memory_pressure` free went
  from 78% to 59%. The keepalive log had no deferral and no memory warning.
  Loading coder-mac (up in 40 s, footprint 42 GB) beside inkling, vision, embed
  and rerank cannot reach the floor: `free_gb` read 49 and swap stood at 24.3 of
  25.6 GB, because mapped weights count as reclaimable. The deferral was shown
  with a raised floor instead: at 60 inkling spawned, and at 200 the keepalive
  logged `inkling-mac down; reclaimable RAM < 200G -- deferring respawn (memory
  backstop)` at 08:18:48 and on each tick, with :8086 closed. `coder-mac.off`
  and the floor override were restored. For Decision 6: `free_gb` does not see
  the pressure that mapped weights put on swap, so the backstop cannot be
  counted on to defer when coder-mac is loaded. The keepalive's mutual exclusion
  (item 3, bead mnz4) is the answer to this finding; it is live since Sam's reload on 2026-11-30.

#### Phase 3 (CLOSED, 2026-11-29): Battery (item 5)

Arm A uses effort 0.9, the template default that
`gajx` ran under, so the comparison with run-013 isolates the runtime. Arm B,
at effort 0.1, runs whether or not A passed. Both arms run three repeats
(Decision 5). Among the arms that pass G3a, the one with the lower median is the
counting arm: its median is the one G3b, G3c and the pooling rule use (Sam,
2026-11-29, bead z33i). After P3 the slot is off, not pooled, and `INKLING_EFFORT` is
back at 0.9 (Sam, 2026-11-29, "keep it off, close 4.7"). For
each dispatch, record wall time, tool calls, prompt seconds, decode tok/s, peak
context and rollbacks. Gates:

- G3a, pass rate 9/9. Falsified at 8/9 or below: the stop applies after both
  arms have run (if neither arm reaches 9/9, stop, record, not adopted).
- G3b, speed. The counting arm's median must be below 134 s, the best Inkling battery measured
  (bead `ssea`: Unsloth fork b12651-mix, Q4 + dspark), or the faster runtime
  bought nothing on the loop that matters. Falsified at or above 134 s.
- G3c, SWE-bench trigger. At 9/9, the counting arm's median at or below 67 s (half of 134 s, decided (Decision 7)
  as the "large gain" in Sam's earlier rule) triggers the gold-clean 25
  rerun under the existing protocol, compared with `gajx`'s 15/25. Above 67 s,
  no SWE-bench run.
- Pooling follows Decision 6: `pin_only` stays unless 9/9 at a counting-arm median
  within 1.5x of Coder-Next MLX (about 47 s), then pooled with `roles: ["code"]`.
  The rule's numbers were met (arm B 9/9 at 31.57 s), and Sam chose not to pool on
  2026-11-29 ("keep it off, close 4.7"). His reason, recorded on bead gj36.4.7 on
  2026-11-30: "coexistence with coder-mac". The measured basis is G2f: with coder-mac
  loaded beside inkling, `free_gb` read 49 while swap stood at 24.3 of 25.6 GB.
  See Phase 3 results below.

Closed on 2026-11-29, bead gj36.4 (children gj36.4.4 to gj36.4.9). Results:

- Battery, build `erisinky@9792189fa312`, Q4_K_M, M4 fallback prefill path, with the
  pinned shared head (beads gj36.4.4 to gj36.4.7; `extensions/qwen-toolkit/battery/results/run-inkling-mac-arm-{A,B}-2026-11-29*.metrics.json`).
  Arm A, effort 0.9: 9/9, median 53.1 s. Arm B, effort 0.1: 9/9, median 31.57 s.
  Arm B is the counting arm (Decision 5, bead z33i). G3a met, G3b met (31.57 s
  against 134 s), G3c triggered (at or under 67 s; arm A at 53.1 s also qualifies,
  so the trigger does not depend on the counting-arm choice).
- Critique (T2 `qwen-coprocessor-stack/critique-41f08ee-qwen-coprocessor-stack-gj36.4.6-2026-11-29`):
  the gate call stands. It records that the median is a cheap-task statistic (the
  three task-001 dispatches are the slowest in both arms and never touch it), that
  the comparison with the 134 s and 153 s baselines mixes runtime, prefix cache and
  effort, and that the battery is serial, single-client and uses an 8.4K-token head.
- SWE-bench Verified gold-clean 25 (bead gj36.4.8): 15/25 resolved, the same count
  as `gajx` (15/25), in 3.36 h against 16.2 h, with one context overflow
  (sphinx-9229). Served configuration: Q4_K_M, effort 0.1, M4 fallback prefill
  path. One run per arm; runtime, quant, effort and prefix cache all differ from
  `gajx`, so the differences are not attributable (T2
  `qwen-coprocessor-stack/inkling-erisinky-swebench-v25-RESULT-2026-11-29`).
- Pooling (bead gj36.4.7, Decision 6): the battery met the rule's numbers, and Sam
  decided on 2026-11-29, "keep it off, close 4.7", and gave the reason on 2026-11-30:
  "coexistence with coder-mac". The measured basis is G2f (`free_gb` 49 with swap at
  24.3 of 25.6 GB while both were loaded). inkling-mac is not pooled; it
  stays `pin_only`, was turned off after P3 with `inkling-mac.off`, and
  `INKLING_EFFORT` was reset to 0.9 (Decision 5 and the P3 paragraph say the same).
- Documentation (bead gj36.4.9): `docs/USER_GUIDE.md` has the slot, the off-file,
  the plist settings and the Full Disk Access note. The CLAUDE.md runbook
  paragraph was approved by Sam on 2026-11-30 and applied (PR #197).

**P4 (`.ikv` segment cache): deferred by Sam on 2026-11-28 (gate round 1, finding S7). Entry conditions were met on 2026-11-30; Exp 0 fired its stop rule and P4 stopped at the design (Sam, 2026-11-30). Nothing was built and gates G4a to G4e were not run. Entry conditions, gates and the Exp 0 result are in the Deferred section.**

#### Follow-ups after P3 (2026-11-30)

Work done after P3 closed on beads that follow from RDR-017, each merged by a PR. PR
numbers are erisinky's unless marked as this repo's.

- `jktv`, #10: subprocess tests for the command-buffer abort path; the three abort tests
  each fail on the swallowed-failure mutation.
- `h75z`, #11: G1a fixtures for empty-string names and tool-call ids; a real-vocabulary
  test for control literals in names and declaration keys, which fails on mutation.
- `4mrc`, #12: `binv` skips out-of-range `INK_SPLITS` with a note, `--ref` is a prefix as
  in `check`, the usage text names `binv`, and `INK_OLD_MIXB` is honoured only with
  hgemm off. Item 5 merged as #23 (2026-11-30) after rdm2 (#22): `Engine::load_opts`
  turns the fp16 tensor prefill off in-process, `binv` checks every split on both the
  fp16 tensor and the fallback prefill (identical at every split on the M4), and the
  one-token test has a fallback arm. #23 also refuses a persona off the M5 quad fp16
  prefill, because the fallback prefill applies none of a persona's LoRA while decode
  applies all of it, so personas no longer run on the M4.
- `v1fg`, #18, #19 and #21: `top_k 0` is off on every path with tests, a stable counting
  sort with no full sort when off (52.8 to 56.5 tok/s), `queue_depth` drops departed
  clients, one `/health` snapshot, `-c` reports the typed value, `make_g1a_fixtures`
  exits 0.
- `qa5c`, #14: malformed tool-call blocks counted in `/health` and the request line (the
  20th key). Measured rate 0 of 957 tool calls (P3 battery and V25), so, under the
  bead's condition, no grammar mask was built.
- `pyt4`, #15: the G1c swap arm poisons the K/V before the swap, so it gates
  `exchange_kv` and not only the restore; the control reproduces a half-written swap
  and `--swap` is MET 64/64, KL 0.
- `51cj`, #16: chunked weight buffers match one buffer token for token at 1, 5 and 13
  buffers on the M4. PR #16's test ran on the M4 only; the split build `a9e6d84`
  loaded on the 24 GB M5 (2 buffers, 13.08 + 3.18 GiB, limit 13.32 GiB) in hellmini
  window 2 (2026-11-28), before the test PR.
- `2k83`, #17: weak and strong parked contexts (item 4).
- `ri8y`, #20: prefill cancellable between chunks (item 4).
- `rdm2`, #22: upstream PR #3, the pair accumulator layout, judged by the multi-prompt
  G1b (Approach P1, G1b).
- `gj36`, #24 (close-critique S5): the chat-template guard in `serve-openai` (Consequences,
  Negative). Tested in the default suite (SHA-256 FIPS vectors; accept, mutated, key
  absent and wrong-type synthetic GGUFs through the real reader; the hash check and its refusal text);
  the check against the real GGUF (`the_real_gguf_template_is_t`, needs `INKLING_GGUF`)
  is `#[ignore]`d and passed on `inkling-2-mini-gguf@23c938b0` in the PR.
- G1c on erisinky main `f3f16fe` (which carries PR #22 and PR #23; bead gj36 note and
  the PR #24 comment): default arm MET (argmax 64/64, KL 0, forced rollback at request 6,
  249 tokens, 233.4 s) and `--swap` MET in both arms (append request 10, 48,546 tokens
  swapped; rollback request 6, 47,230 tokens swapped; 64/64, KL 0; 235.7 s). M4,
  Q4_K_M `23c938b0`, run-2 capture, run from the PR #24 branch (main plus the template
  guard, which does not touch the example's path), not from `f3f16fe` itself.
- In this repo: `3nje`, #195, bounded overlay, commit and zip reads in provenance
  (timeouts and wall-clock deadlines; an unreadable zip and a short read refuse;
  `verify --all` skips self-built entries on the box with a summary); `mnz4`, #196,
  the coder-mac and inkling-mac mutual exclusion (item 3), live since Sam's reload on
  2026-11-30 (`coder-mac.off` and `inkling-mac.off` stayed, so neither started).
- Not ported: upstream Eriskii/erisinky PR #4 (the `last_tg()` reduction split for
  Apple7). The M4 Max probe ran 9 `gpu_reduce_tests`, including the three
  always-fused `#[ignore]` probes, 21 of 21 runs clean, so the M4 does not show the
  bug and the PR as written would cost the M4 the fused path (T2
  `erisinky-upstream-pr4-m4-probe-2026-11-30`).

Served build. erisinky main is at `270ac8b` (the merge of PR #24, on top of `f3f16fe`, the
merge of PR #23), past the served
`erisinky@9792189fa312`. None of the follow-ups above is in a manifested binary: the
served build predates all of them. inkling-mac is off (`inkling-mac.off`). Building
and manifesting a new build is a future decision and is not done here. A build of
erisinky main as it stands would ship the PR #3 pair path (PR #22), which misses the
single-prompt G1b bound (25/25 argmax but worst KL 0.011567 against 0.0069 on `g1b-long`)
and passes only the multi-prompt rule it was judged by (Approach P1, G1b); any future
manifesting must say so. The manifest
entry the slot would still serve (`models/MANIFEST.json`): `id` `erisinky@9792189fa312`,
`kind` `runtime`, `status` `verified`, `trust_tier` `self-built`, `source`
`Hellblazer/erisinky` at revision `9792189fa312c8e6bf0acea2bbdb367c6fce1275`, `build`
rustc 1.95.0, cargo 1.95.0, `macos_sdk` 27.2, `link_args` `["-Wl,-S"]`, `target_dir`
`/tmp/erisinky-build/target`, two builds on the laptop; `files[0]` path
`erisinky-aacedf738229/inkling`, sha256
`aacedf738229572392bdad0bdf31c31aab4d5a4babf25cdbc61e0eef2446e00c`, size 3,003,752;
`verified_on` `["mac"]`, `verified_at` `2026-11-29T20:37:44Z`.

Gate records. The RDR-017 gate records of P1, P2 and P3 were rolled up on 2026-11-30
(about 11:47Z), after nine beads were re-checked. The pointers are T3 notes, not T2:
`gate-records-rdr-017-phase-1`, `gate-records-rdr-017-phase-2` and
`gate-records-rdr-017-phase-3`, in the knowledge subject `nexus-rdr-research`
(collection `knowledge__nexus-rdr-research__voyage-context-3__v1`, tags `gate-pointer`
and `rdr:017`), listing 8, 22 and 6 records. Each record's full text is archived there
as `<project>/<title>` (category `gate_record`), and the T2 copies now carry a 30-day
ttl. The nine re-checked beads' new records are the `confirm-*-2026-11-30-*` records for
gj36.2.8, gj36.2.17, gj36.3.3, gj36.3.5, gj36.3.6, gj36.3.8, gj36.3.9, gj36.4.3 and
gj36.4.6 (gj36.4.6 also has an `-r2`, written after T2
`inkling-erisinky-battery-RESULT-2026-11-29`). The dry-run counts are T2
`gate-rollup-count-rdr-017-phase-1` to `-3`, taken at `6eb195b`.

**Options considered for where the server lives.**

- A module in the erisinky fork (chosen). P1-P3 touch one repo, and nothing is
  moved when the deferred P4 starts.
- A sidecar that drives the `inkling` CLI. Rejected: `run` loads the 16 GiB
  engine per call (`E src/main.rs:156-158`), and `chat` holds a session but
  exposes no tool parsing or sampling control over stdin.
- A crate in this repo. Rejected: the server links GPL-3.0 code and this repo
  is MIT.
- Everything in an inkling-ikv fork from P1. It would work, but it puts the
  pinning of two repos and the `../inkling-engine` path fix on the critical path
  before anything shows Inkling is worth serving.

## Research Findings

- **F1 (2026-11-28, bead ijzg).** erisinky `4be5bed`, Rust 1.95, Q4_K_M,
  M4 Max: prefill 1064-1074 tok/s at 2,394 tokens on the fallback path
  ("unexpected tensor accumulator layout"), decode 78.9-79.9 tok/s over 4 reps,
  84.5 short greedy; at 28.5K, prefill 762 and decode 53.7.
- **F2 (2026-11-28).** The GGUF header: arch `inkling2_loop`, context length
  1,048,576, sliding window 1,024, `rope.dimension_count = 0`,
  `general.sampling.temp = 1.0`, EOS 200006 =
  `<|content_model_end_sampling|>`, 15 non-unused special tokens, template as
  summarized above.
- **F3 (2026-11-28).** qwen-code 0.15.6 request shape and `read_file` transform
  as cited in Context. The CLI binary that runs is the global one through the
  RDR-002 wrapper, and F3 holds for it (Key discoveries, first item); P0 done.
- **F4 (2026-11-28).** `inkling-ikv` keys cartridges by FNV-1a 64 of its own
  document framing and records no model identity; its OpenAI proxy exists only
  in `DESIGN.md`.
- **F5 (2026-11-20/24, beads gajx, ssea).** The comparison numbers: the `gajx`
  trial (b12588-mix, UD-Q8_K_XL + dspark) scored battery 9/9 at median 153 s
  (run-013); the `ssea` re-measure (b12651-mix, Q4 + dspark, decode median
  20.0 tok/s) scored 9/9 at median 134 s, the best Inkling battery on record and
  the baseline here (T2 `inkling-2-mini-unsloth-1p9x-claim-check-2026-11-24`).
  SWE-bench for `gajx` is 15/25 after the `hbjw` re-score (see Key
  discoveries); bead `ijzg`'s description still says 14/25.

Key discoveries (2026-11-28, T2 `qwen-coprocessor-stack_rdr/017-research-1..13`).
These settle every item the draft left to "discover at implementation" except
whether the model ever emits `<|content_invoke_tool_text|>`.

- **✅ Verified** (source search) — The agentic path runs the global qwen-code
  0.15.6 `cli.js` through the RDR-002 wrapper, not the SDK's bundled CLI, so F3
  holds for the binary that runs. `QWEN_CODE_MAX_OUTPUT_TOKENS` is ignored when
  `contentGeneratorConfig.samplingParams` is set.
  *Source: supervisor `src/extensions.ts:60-100`, `src/session.ts:260-299`; cli.js:155912-155914*
- **✅ Verified** (source search) — qwen-code's 120 s client timeout covers only
  the wait for response headers, per attempt, with 3 retries; there is no stream
  idle timeout and SSE comment lines are ignored. A server that queues must send
  `200` and `text/event-stream` headers first, then `: ping` comments. Holding
  the headers past 120 s makes qwen-code retry and queue duplicate requests.
  *Source: cli.js:147117-147118, 149652, 155458-155475, 155788-155797*
- **✅ Verified** (source search) — `multistream::parse_json` handles nested
  JSON, surrogate pairs, exponents and literals, but needs a depth cap, a
  trailing-data check, an error on lone surrogates and rejection of unknown
  escapes before it takes OpenAI bodies; `webui.rs` silently truncates bodies over
  1 MiB. Tool-call `arguments` must be parsed to objects before templating, so the
  parser is on the critical path.
  *Source: E src/multistream.rs:276-471, src/webui.rs:476-482; template lines 107-109*
- **✅ Verified** (source search) — The template renders tool calls only as
  `<|content_invoke_tool_json|>`; `<|content_invoke_tool_text|>` has no render
  path. inkling-ikv's harness parses both the same way; erisinky parses neither.
  Whether the model emits the text form is still open and needs a live capture.
  *Source: template line 113; I src/harness/worker.rs:844, 856; E src/persona.rs:1095*
- **✅ Verified** (source search) — `gajx` SWE-bench is 15/25. The first scoring
  resolved 14, with `django__django-17087` crashing under emulation; it resolves
  on the `hbjw` re-score. run-013 holds battery data only.
  *Source: scripts/coding-eval/work/inkling-2-mini-q8.inkling-ns.json, work/ink-r2-hbjw/inkling-2-mini-q8.ink-r2-hbjw.json*
- **✅ Verified** (spike) — The build reproduces bit-for-bit across two checkouts
  at different paths (three builds, sha256 `6896d3bc...`) when four things are
  pinned: Rust 1.95.0, `--locked`, `RUSTFLAGS` remapping the source path to
  `/build/erisinky` and `$CARGO_HOME` to `/cargo`, and the same `--target-dir`
  path. Without the remap, or with different target directories, the hashes
  differ, because the release profile's `debug = 1` embeds source and object-file
  paths. G2a pins the list in Item 2 and G2a: Rust 1.95.0, `--locked`, the RUSTFLAGS (remaps and `-Wl,-S`), the pinned target-dir path, and the same Command Line Tools (017-research-13). The test covered one machine; across two machines
  the SDK and linker versions stamped in the Mach-O header must also match
  (017-research-12).
  *Source: builds in the session scratchpad, 2026-11-28*
- **✅ Verified** (spike) — Mainline llama.cpp b12649 (manifest
  `llama.cpp@b12649-macos-arm64`, tarball sha256 matches) loads the Q4_K_M and
  answers correctly on the M4 Max at 33.5 tok/s decode, so G1b can dump reference
  logits with a manifested runtime. erisinky decodes about 2.4x faster on the same
  machine.
  *Source: `llama-completion -m <Q4_K_M> -p "The capital of France is" -n 12 --temp 0`*
- **✅ Verified** (spike) — `inkling-ikv check -n 32 -c 8192`, run from the repo
  root, reproduces upstream's stitching KL on the M4 Max: naive FP16 stitch mean
  0.0289 (worst 0.476), prefix-conditioned 0.0170 (worst 0.247), time to first
  token 12.7x lower than full prefill. Seam 16 lowered mean KL in all three
  pairings, against the write-up's advice. Run from another directory, the check
  silently substitutes generated Rust and reports 0.062.
  *Source: I src/ikv.rs:3347-3372; check logs in the session scratchpad*
- **✅ Verified** (spike) — `inkling-ikv task-bench --with-kv4 --effort 0.1 -n 1024`:
  raw prefill 25/25, `.ikv` K3V2 17/25, `.ikv` KV4 19/25. The losses are
  multi-file binding tasks (RULER variable tracking and multi-needle; KV4 also
  two multi-hop code tasks). Time to first token falls 38x on the 34K code suite
  and 28x on the 15K RULER suite. With the README's default `-n 256`, every
  failure is a token-cap truncation (raw 11/25). The sparse pool is skipped on
  M4 ("requires M5 fp16 tensor path"). G4's KL thresholds alone would pass a
  configuration that loses a quarter of these tasks, so P4 needs a task gate too.
  *Source: task-bench JSON in the session scratchpad*
- **✅ Verified** (source search) — Cartridges carry an attention-temperature
  mismatch that grows with mount offset: their global-layer queries ran at
  tau = 1.0, but a live mount at offset p uses tau = 1 + 0.1 ln(p/8192), which is
  1.14 at 32K, 1.25 at 100K and 1.35 at 256K. Every upstream check runs at 8K or
  less, where tau = 1. Its effect at real agent offsets has not been measured.
  *Source: E src/prefill.metal:460, 498, 502; src/kv256k.rs:2301*
- **✅ Verified** (spike) — hellmini is an M5 Pro (24 GB, Command Line Tools 27.0
  only, no Rust, at first look). The engine's 16.3 GiB resident set does not fit
  beside the 14 GB CI pool, and the GPU wired limit is the default. No Metal
  compiler is needed (shaders compile at load).
  *Source: `ssh hellmini sysctl/sw_vers/df`, 2026-11-28*
- **✅ Verified** (spike) — Done in the first hellmini window (2026-11-28 05:00-05:06
  PST): Command Line Tools were updated to 27.2.0.0.1792721180 (SDK 27.2,
  ld-27106.1) and Rust 1.95.0 was installed user-level. With both hosts so pinned,
  the build gave sha256 8a0cdf44... on the laptop and on hellmini. The laptop build
  could not simply be copied there for benchmarks: the engine mapped the 16.28 GiB
  weights as one buffer, and Metal's maxBufferLength there is 13.32 GiB. Splitting
  the weights across buffers fixed that (bead 51cj), and windows 2 to 5 ran on the
  split build. Since 2026-11-28 the work is laptop-only (Decision 3 as re-decided),
  so G2a re-runs on the final P1 commit as two clean laptop builds.
  *Source: 017-research-14; beads ijzg, 51cj*
- **✅ Verified** (spike) — On hellmini (M5 Pro 24 GB), 2026-11-28, windows 2 to 5:
  the sparse pool answered 25 of 25 tasks at `iogpu.wired_limit_mb=20480`; at
  the default limit `inkling-ikv check` fails with Metal out-of-memory (code 8),
  which the forks now report instead of returning wrong output (erisinky
  ff4f988, inkling-ikv 31db759); and the model-backed tests of the checked pool
  calls pass on the M5 fp16 path. Sam then decided that Inkling runs on the
  laptop only and hellmini returns to CI use (017-research-16).
  *Source: labrun windows 2-5; beads l6ql, go6n, xf53*
- **✅ Verified** (source search) — The Mach-O header of the build records the macOS SDK (27.2) and the linker version (27106.1) of the machine that built it; hellmini has SDK 27.0 and ld-27037.1. A cross-machine match therefore needs the same Command Line Tools on both hosts.
  *Source: `otool -l target/release/inkling` (LC_BUILD_VERSION); `ld -v` and the SDK list on both hosts, 2026-11-28 (017-research-12)*
- **✅ Verified** (spike) — The binary also carries absolute object-file paths in its linker debug map (N_OSO entries): the Rust toolchain install path and the target directory. `--remap-path-prefix` does not change them. With only the toolchain install path changed, the hash changed; with `-C link-arg=-Wl,-S` both builds gave the same hash (8a0cdf4497b9e278) and no debug-map entries.
  *Source: `nm -a target/release/inkling`; gate round 2 spike, 2026-11-28 (017-research-13)*
- **✅ Verified** (source search) — The P1 renderer (erisinky `06cfb7d`) follows T
  on argument sorting (top level only; tool declarations sorted at every depth),
  on tool and assistant names, and on number text. It tokenizes template text
  with special tokens parsed and message text without. G1a passed on 2026-11-29:
  126 of 126 in request mode, 24 of 24 in renderer-direct mode.
  *Source: erisinky `src/openai/render.rs`, `request.rs`, `convert.rs`, `parse.rs`, `tools/g1a_compare.sh`; beads gj36.2.7, gj36.2.9; T2 `qwen-coprocessor-stack_rdr/017-research-17`*
- **✅ Verified** (spike) — P1 passed all four gates on erisinky `132edf5` on
  2026-11-29: G1a 126/126 and 24/24; G1b identical token ids to EOS, and
  against llama.cpp b12649 decode 61/61 (worst KL 0.002639) and 25/25 after
  prefill (worst KL 0.005547); G1c 64/64 at KL 0, with the control failing; G1d
  4 of 4 tasks with 0 parse failures, 0 API errors and 0 rollbacks. In G1d,
  three new qwen-code sessions that shared a 41,942-token system-plus-tools
  head with the cached context each paid a 90 to 98 s full re-prefill, since no
  checkpoint lies inside the shared head (input to P2 or P3, bead eza3).
  *Source: beads gj36.2.9, gj36.2.18 to gj36.2.21, gj36.2, eza3; T2 `qwen-coprocessor-stack_rdr/017-research-18`*

## Consequences

### Positive

- Inkling becomes reachable from every existing path (`qwen_spawn`,
  `qwen_dispatch`, the battery) with no supervisor change, because the server
  answers the routes the health probe already uses.
- The runtime gets the same accounting as every other served artifact: a commit,
  a toolchain, a lockfile hash, a binary hash reproduced by a second clean build on the laptop (Decision 3)
  with the pinned build flags. The cross-host match (sha 8a0cdf44, laptop and hellmini)
  was shown once, on an earlier build that is not the served one; the served
  `aacedf738229` is reproduced on one host and one toolchain (two laptop builds).
- The source-build path is generic. Any later source-built runtime goes through
  `add-source-build` and `source_repos` instead of a one-off exception.
- No `.ikv` cache complexity was built on an unmeasured gain: Exp 0 stopped P4 at
  the design on 2026-11-30 on mini-swe-agent evidence (see the Deferred section).
  The question is not settled for qwen-code-shaped traffic, which was not measured
  at content level.

### Negative

- We maintain a fork with a server upstream does not have; each upstream sync
  re-runs G1a-G1c.
- A single-stream engine behind a round-robin pool queues concurrent sessions.
  Parked contexts remove the re-prefill cost of switching, not the wait. That is
  one reason `pin_only` was set; P3 closed with the slot still `pin_only` and not
  pooled (Sam, 2026-11-29).
- The renderer is a second implementation of T, and T may change with a new
  GGUF. `serve-openai` now refuses a GGUF whose `tokenizer.chat_template` sha256 is
  not T's pinned `53a9035f3255945704b5857657cfb00c1165090c0641c4f782a0cbf268cc16dc`
  (erisinky PR #24, merged as `270ac8b`, bead gj36, close-critique S5; the check
  runs before the port is bound, has no override flag, and a GGUF with no string
  template key is refused too). G1a is still required to validate a new template
  before `render.rs` is updated and the pin changed. `run` and `chat` are not
  guarded; they build their prompts from fixed special tokens and never read the
  template.
- `.ikv` mounting is an approximation by construction: a segment's KV was
  computed without the prefix it is mounted after. The logit-parity gate in the
  Deferred section bounds the error and cannot remove it. (Moot while P4 is stopped.)
- Problem bullet 4, `.ikv` reuse on our path, is not delivered. The stop rests on
  mini-swe-agent trajectories, whose history is append-only; qwen-code-shaped
  traffic was not measured at content level (the battery logs no content), and
  several spawns reading the same tree are unmeasured, which is the only route to
  a high hit rate. The RDR closes partial on that item.
- Effort 0.9 thinking counts against `max_tokens`; a low cap would truncate tool
  calls mid-write (eval rule 4). The battery's 16,384 covers it; ad hoc callers
  may not.

### Neutral

- GPL-3.0 obligations attach to distribution; the binary is built and run
  locally. The MIT repo holds only config, keepalive and provenance changes.
- The M4 Max runs prefill on the fallback path, so prefill-heavy numbers here
  will trail upstream's M5 figures. Decode is the measured win.
- erisinky and coder-mac do not run together: with both loaded (G2f) swap stood at
  24.3 of 25.6 GB while `free_gb` read 49, so the free-memory backstop cannot see
  the pressure. The keepalive refuses to run them together (item 3, bead mnz4,
  PR #196; live since Sam's reload on 2026-11-30). They would also share 546 GB/s of
  bandwidth. Measurements in this RDR run with coder-mac off, except G2f
  (bead gj36.3.17).
- A `launchctl` reload of keepalive-mac restarts every child, not only
  inkling-mac: vision, embed and rerank too (bead gj36.3.7 notes, 2026-11-29;
  embed and rerank were back in 15 s). A first `bootstrap` right after `bootout`
  can fail with rc 5; retry after a few seconds.
- After the P2 gates, inkling-mac is left off by
  `~/.qwen-coprocessor-stack/inkling-mac.off` (bead gj36.3.7 notes, 2026-11-29
  08:25, on Sam's go). As of the P2 gates (2026-11-29) the live plist kept
  `INKLING_ENABLED=1` and `INKLING_MANIFEST_ID=erisinky@234938483af0`, and `rm` of
  the off-file served it. For P3 the plist moved to `erisinky@9792189fa312`, the
  build the P3 battery and SWE-bench ran on. `coder-mac.off` stays in place, as it
  has been since 2026-10-14.
- For P3 the off-file was removed for the battery and SWE-bench runs. After P3
  inkling-mac is off again (`inkling-mac.off`) and `INKLING_EFFORT` is back at 0.9:
  Sam decided on 2026-11-29, "keep it off, close 4.7", which replaces the earlier
  instruction to leave it serving at the counting arm's `--effort` (bead gj36.4
  note). It stays `pin_only` and is not pooled.

## Deferred: .ikv segment reuse (P4)

Deferred by Sam on 2026-11-28 (gate round 1, finding S7). P4 starts only when both hold: P3 has passed (G3a and G3b), and a design exists for a stitching repair (for example selective recompute of cross-file tokens) that is expected to meet G4e. On 2026-11-28 the unrepaired stitch scored 17/25 (K3V2) and 19/25 (KV4) against 25/25 for full prefill (Key discoveries), so G4e cannot pass without one. The fork `Hellblazer/inkling-ikv` already exists and is kept; nothing else for P4 is built or allowlisted before entry.

Sam decided on 2026-11-29 (bead gj36.5 note): design now, build after P3. The stitching-repair design (selective recompute of cross-file tokens) and the P4 planning start now, in parallel with P3. P4 is built only after G3a and G3b pass, as the entry condition above says; if P3 fails, P4 stops at the design. The entry conditions and the gates G4a to G4e are unchanged.

**P4 stopped at the design (Sam, 2026-11-30; bead gj36.5.1, T2 `qwen-coprocessor-stack/inkling-p4-exp0-RESULT-2026-11-30`).** The entry conditions were met on 2026-11-30: P3 passed G3a and G3b, and the stitching-repair design exists. Exp 0, run offline on the P3 SWE-bench trajectories and the `gajx` trajectories (nothing ran on a GPU or server), applied the design's stop rule, `h*s*(1-0.025) < 0.30`, where h is the share of the segments' prefill seconds that a whole-message key could reuse (seconds-weighted: the hit segments' prefill seconds over the segments' prefill seconds, not a count of segments) and s is the segments' share of all prefill seconds. It fired on both runs:

- erisinky V25 (the P3 served config): h = 0.0070 (2.7 s of 381.0 s of segment prefill; 2.7/381.0 with the rounded seconds shown is 0.0071), s = 0.302, so h*s*(1-0.025) = 0.0021. 142 segments of at least 1,024 tokens, 1 hit (2.7 s).
- `gajx`: h = 0.0111 ((27.0 + 11.1) s of 3,425.8 s), s = 0.448, so 0.0049. 277 segments, 2 hits. By count the hit rates are 1/142 and 2/277, which is not h.
- There is no `r_max`: no repair cost r >= 0 projects G4c to 30%, at any per-call overhead (0, 45, 65 or 270 ms). A free repair (r = 0) saves 0.21% of prefill seconds on V25 and 0.49% on `gajx`. No instance of the 25 reaches 30% in either run (best single instance: 2.0% on V25, 6.6% on `gajx`).
- Cause: mini-swe-agent history is append-only (the common prefix equals the committed prefix on 842 of 847 V25 calls), so every earlier tool result already sits in the live prefix. The only text outside it is the newest observation, which is rarely byte-identical to an earlier one. All three hits (one on V25, two on `gajx`) were a repeated `git diff` result within one instance; none crossed instances.
- The upper bound that counts any byte-identical run of at least 1,024 tokens (beyond what a whole-message key matches) gives h = 0.178 (V25) and 0.074 (`gajx`; the same seconds-weighted measure, inferred, not read), so h*s*0.975 = 0.052 and 0.033, still 6 to 9 times short.
- The stop is on mini-swe-agent evidence; qwen-code-shaped traffic was not measured at content level. A token-count heuristic on the battery's qwen-code-shaped dispatches (arms A and B, 18 dispatches, log only, no message content) gave h about 0.66 and s about 0.58, which projects 0.39 and 0.36 literally and 0.25 after the raw tail. It is judged not K1-valid, with medium confidence, because the battery logs no content and its fixtures are under 1,024 tokens (every file at most 2,451 bytes, so each continuation region holds at least two tool messages under 1,024 tokens, and the first-request region carries a per-repeat working directory). Its hits exist only because the battery repeats each task three times; K1 h on the battery is about 0 (T2 `inkling-p4-exp0-RESULT-2026-11-30`).
- Untested: several spawns reading the same tree (parallel coprocessors on the same files). No measured source contains that case, and it is the only route to a high h. It would still need s >= 0.31 and h of about 0.7 to 1.0.

Sam stopped P4 at the design on 2026-11-30. Nothing for P4 was built or allowlisted (`Hellblazer/inkling-ikv` is still not on the allowlist), and gates G4a to G4e were not run. The gate text below is kept as written.

At P4 entry the server gains a `SegmentSource` hook (a trait with a no-op default) so that cached segments can be supplied without forking the server. (Gate text, kept as written. P4 stopped at the design, so the hook was not added.)

6. **`.ikv` segment cache (P4, only if P3 passes).** A `SegmentSource`
   implementation in the existing Hellblazer fork `Hellblazer/inkling-ikv` (Decision 2), which already holds the
   codecs, stitching and preemptible packing, with its engine dependency changed
   from the `../inkling-engine` path to a pinned git revision of
   `Hellblazer/erisinky`. The binary `inkling-ikv serve-openai` calls the server
   in E's library with that source.
   - Segments: the content of `tool` and `user` messages at or above 1,024
     tokens. The template puts a special token on both sides of message content
     (T:76), and the server tokenizes message text as its own segment with
     special-token parsing off (Decision 11). The content therefore tokenizes
     the same alone as in place, whatever it holds.
   - Key: sha256 of the exact content bytes from the request, plus the GGUF
     sha256 from the manifest, a framing id (`msg-content:v1`), and the codec.
     Never a path or mtime. A miss can never mount a different version of a file.
   - Fill: tee-on-miss. When a segment is prefilled live, its global KV is
     quantized to WHT-KV4 and written in the background between requests. The
     offline 8-token sink-prefix packing applies to segments packed outside a
     request.
   - Use: a segment that falls outside the live prefix (a re-read of an
     unchanged file, a context rebuilt after a parked context was evicted,
     another spawn over the same worktree) is stitched instead of prefilled. If
     the segment sits within the final 1,024 tokens, its last 1,024 tokens are
     prefilled raw to rebuild exact SWA and conv state, as the harness's
     mid-file path does.
   - Store: out of tree (`~/Library/Caches/qwen-coprocessor-stack/ikv/`, internal
     storage), LRU byte cap, `F_NOCACHE` reads as upstream does.

**P4: `.ikv` segment cache (entry: P3 has passed (G3a and G3b) and a stitching repair design exists;
P4 builds on the existing `Hellblazer/inkling-ikv` fork). Entry was met on 2026-11-30, Exp 0 fired the stop rule, and P4 stopped at the design with nothing built (see Deferred); the gates below were not run.** The thresholds below are declared now, before any
data; changing them needs Sam.

- G4a, logit parity. On 20 request sequences captured during P3, for the first
  32 generated positions with segments mounted against fully prefilled: mean KL
  at most 0.02, and argmax agreement at least 31/32 in the median sequence.
  Upstream measured 0.014-0.020 with 16/16 on slices. Falsified above either
  bound: the cache does not ship.
  Measured at mount offsets of 8K, 32K and 100K tokens, not only at 8K or less,
  because the log-position temperature mismatch is zero below 8K (Key
  discoveries); each offset must pass on its own.
- G4b, task non-inferiority. Battery with the cache on, 3 repeats: pass count
  at least that of the cache-off run (9/9), and no failure traced to a file
  mix-up in the transcript. Falsified by a lower pass count.
- G4c, benefit. On replayed SWE-bench trajectories from P3 or `gajx`, the sum of
  prefill seconds per instance drops by at least 30% and wall time does not rise.
  Falsified below 30%: the cache is removed rather than kept as complexity
  without payoff.
- G4d, staleness. A fuzz run that edits a file between two reads of it never
  mounts the old content's segment (checked by key in the server log).
  Falsified by one stale mount.
- G4e, task parity. `inkling-ikv task-bench --with-kv4 -n 1024` from the repo
  root, cache mode against raw prefill: the stitched mode scores at least 24/25
  where raw prefill scores 25/25. Falsified at 23/25 or below. On 2026-11-28 the
  unrepaired stitch scored 17/25 (K3V2) and 19/25 (KV4), so P4 does not pass
  without a repair such as selective recompute of cross-file tokens.

**Options considered for `.ikv` on our path.**

- K1, a server-side content-addressed segment cache (chosen). It works on
  whatever text qwen-code sends, needs no client change, and keys on bytes, so
  qwen-code's line trimming, 1,000-line cap and truncation header are part of
  the key rather than a mismatch. Its hits are limited to segments that fall
  outside the live prefix. Within one session the prefix cache already holds
  every earlier tool result, so the gain shows on re-reads, on evicted
  contexts, and across spawns over the same tree, not on a short battery task.
  G4c measures whether that is enough. Exp 0 (2026-11-30) measured re-reads only:
  all three hits were a repeated `git diff` result within one instance; no
  measured source contained the other-spawns case, and the evicted-context case
  showed no hit (V25 rollbacks and `gajx` re-prefills, none covering a segment).
- K2, `inkling-ikv` as a dispatch agentKind. It is measured upstream (M9: 6/6
  rubric, `E README.md:159`) and needs no server. But it is a TUI with its own
  seven tools (`I src/harness/tools.rs:560-573`) and its own sandbox, so its
  results would not compare with qwen-code arms. It has no headless task mode
  or harvest envelope (RDR-009). It writes `.shadow-ikv/` inside the working
  tree by default (`--shadow` default `<dir>/.shadow-ikv`), which would land in
  patches, and its header carries no model identity.
- K3, pre-packing the worktree's files. A cartridge of a file's raw bytes
  matches what qwen-code sends only for files of at most 1,000 lines with no
  trailing whitespace (Q:84712, Q:291450). Matching more means reproducing
  qwen-code's read transform, which couples the cache to one CLI version.

## Decisions (Sam, 2026-11-28)

Each was put to Sam one at a time in session pyrrho with the options and the
recommendation the draft carried; his choice is recorded as given (Decisions 11 and 12 were made on the P1 review findings).

1. **Where the server code lives:** in `Hellblazer/erisinky`, as the module
   `src/openai/` and an `inkling serve-openai` subcommand, for P1-P3. P4 draws cartridge code
   from the inkling-ikv fork.
2. **Forking `Eriskii/inkling-ikv`:** fork now, not at P4 entry.
3. **How the runtime is verified:** a reproducible build whose sha256 must match
   on the laptop and on hellmini. The binary records the SDK and linker versions
   (017-research-12), so hellmini's Command Line Tools are first updated to the
   laptop's 27.2, and Rust 1.95.0 is installed user-level under `hhildebrand`
   (re-decided by Sam on 2026-11-28 after gate round 1; both are installs on a
   shared CI host, approved by Sam in session pyrrho; labrun also needs his word directly). The labrun session replied on 2026-11-28 that no
   mac CI job pins CLT 27.0, but the mac-signing-rehearsal job and the hellmini
   release builds will see the new toolchain, so the install waits for Sam's
   direct approval to labrun. The pinned build also links with
   `-C link-arg=-Wl,-S` and a fixed target-dir path, because the binary's debug
   map records the toolchain and target paths (017-research-13; found in gate
   round 2). Re-decided by Sam on 2026-11-28: Inkling runs as a coprocessor on
   the laptop only, hellmini returns to CI use, and the check becomes two clean
   builds on the laptop (G2a). The cross-host match already shown on hellmini
   (sha 8a0cdf44) stays on record (017-research-16).
4. **Allowlist and schema change:** approved. `source_repos` admits
   `Hellblazer/erisinky` now and `Hellblazer/inkling-ikv` at P4 entry (amended
   2026-11-28 by Decision 10); trust tier `self-built`; reason of record: this
   RDR.
5. **Effort for agentic requests:** P3 arm A at 0.9 and arm B at 0.1, both
   with three repeats, whether or not A passes. Among the arms that pass G3a
   (9/9), the one with the lower median is the counting arm for G3b, G3c and the
   pooling rule. After P3 the slot is off, not pooled, and `INKLING_EFFORT` is back
   at 0.9 (Sam, 2026-11-29, "keep it off, close 4.7"); arm B's 0.1 was the
   counting arm's effort for the gates only. (Sam, 2026-11-29, "Faster passing
   arm", bead z33i, residual FC2; this replaces "arm B at 0.1 only if A passes,
   or once if A fails".)
6. **Pool policy after P3:** stays `pin_only` unless the battery is 9/9 at a
   counting-arm median (Decision 5) within 1.5x of Coder-Next MLX (about 47 s);
   then pooled with `roles: ["code"]`, and coexistence with coder-mac is decided
   at that point. The rule was met at P3 (arm B 9/9 at 31.57 s) and Sam chose not
   to pool on 2026-11-29 ("keep it off, close 4.7"). Reason (Sam, 2026-11-30):
   "coexistence with coder-mac". The measured basis is G2f: `free_gb` read 49 while
   swap stood at 24.3 of 25.6 GB with both loaded. See Phase 3 for the outcome.
7. **SWE-bench trigger:** a counting-arm median (Decision 5) at or below 67 s at
   9/9.
8. **Baseline:** 134 s from bead `ssea`; 153 s (`gajx`) kept for reference.
9. **P4 gates:** tightened. G4a is measured at mount offsets 8K, 32K and 100K;
   G4e (task parity, at least 24/25 against raw 25/25) is added. G4b-G4d stand.
10. **P4 scope:** deferred within this RDR (2026-11-28, after gate round 1
    finding S7). Entry conditions and the gate text are under Deferred:
    .ikv segment reuse (P4); Decision 9's tightened gates apply there. Sam
    decided on 2026-11-29 (bead gj36.5 note) to design P4 now and build it only
    after G3a and G3b pass; the entry conditions and gates do not change. P4
    stopped at the design on 2026-11-30 (Sam; Exp 0, bead gj36.5.1; see Deferred).
11. **P1 renderer rules (Sam, 2026-11-28, on review A and critique A of the P1
    code; beads gj36.2.7, gj36.2.8):**
    - JSON numbers keep their source text and print as Python does, so no value
      is changed by a float conversion.
    - A message's `name` is read and passed to the renderer, as T uses it
      (T:52, T:65, T:103).
    - The server tokenizes message text with special-token parsing off and
      template text with it on, so control markers in content stay text. This
      differs from llama.cpp's server default. The G1a reference tokenization
      follows it.
    - G1a gains a renderer-direct mode for the template branches that no HTTP
      body reaches (image, audio, numeric effort, non-text parts).
12. **P1 server rulings (Sam, 2026-11-29, on review B, critique B and the G1b
    reference check; beads gj36.2.16, gj36.2.17, gj36.2.19):**
    - A tool result whose `tool_call_id` matches no call follows T: the
      header carries an empty name (T:55-63). This narrows the residual ht6q S5,
      which said to reject such a message. The fixtures `syn-67` to `syn-70`
      pin it.
    - A `max_tokens` the client names that does not fit in the context stays a
      400. Only an absent `max_tokens` is lowered to `min(16384, room left)`.
    - The decode bound of G1b, 0.0026, was copied from upstream's published
      worst KL, which has two significant figures and was measured on an M5 Pro.
      It is read at that precision: a worst KL below 0.00265 passes. The M4 Max
      measured 0.002639.
    - Prefix checkpoints are Sam's option 2: the end of the current prompt and
      the end of the previous prompt, each carrying logits, and none at the end of
      a generation (Decision item 1, Prefix reuse).

## Revision History

- 2026-11-28: Gate round 3 — PASSED (0 Critical, 11 Significant, 0 ship-blocker(s)); blob `6138bd6c42cc`; critique `qwen-coprocessor-stack_rdr/017-gate-critique-2026-11-28-r3`.
- 2026-11-28: Accepted (Sam). Residual dispositions: N3 -> qwen-coprocessor-stack-akqn; S2, S6, RUSTFLAGS literal equality, add-source-build inputs -> qwen-coprocessor-stack-dogv; S3a, S3b, S5 -> qwen-coprocessor-stack-ht6q; S4 -> qwen-coprocessor-stack-z7dk; FC1 -> qwen-coprocessor-stack-z5od; FC2 -> qwen-coprocessor-stack-z33i.
- 2026-11-28: Amended (Sam): laptop-only. Decision 3, item 2, G2a, the P2 entry condition and Consequences now use two clean laptop builds instead of a hellmini rebuild; finding 017-research-16 added.
- 2026-11-29: Amended (wording to match reviewed P1 code, Sam's standing grant). Sections changed: Context (The chat template (T)), Decision item 1 (renderer, prefix reuse), Approach P1 (G1a, G1b), Key discoveries, Deferred item 6 (Segments), Decisions (11 added). Finding 017-research-17.
- 2026-11-29: Amended (P1 closed; Sam's standing grant to match reviewed code, and his P1 rulings). Sections changed: Decision item 1 (routes, threading, limits, output parsing, sampling, prefix reuse and request log, guards, flags, dependencies), Approach P1 (heading, results of G1b, G1c, G1d), Context (tool-result names), Key discoveries, Decisions (1, 12 added). Finding 017-research-18.
- 2026-11-29: Wording (standing grant): Key discoveries records the first hellmini window from 017-research-14 (installs done, cross-host sha match, the single-buffer load failure fixed by bead 51cj) and drops the stale 'will be installed' and copy-for-benchmarks sentences; residual akqn (N3).
- 2026-11-29: Amended (wording to match the reviewed P2 code, Sam's standing grant 3; PRs #171 to #177 and #179 in this repo and erisinky PR #7). Sections changed: Decision item 1 (`/health` counters, request log), items 2, 3 and 4, Bright line, Approach P2 (status, G2a, G2b, G2e, G2f), Consequences (memory figure). Carries residual dogv (S2, S6, RUSTFLAGS comparison, add-source-build inputs) and Sam's answer to ask g2e-side-requests (option a). Extended after PR #179 (bead mfe3): Sam chose to gate adoption, so item 3, the Bright line and G2b describe the adopt gate.
- 2026-11-29: Amended (wording to match the P2 critique and its fixes, PR #180, bead gj36.3.9; Sam's standing grant 3 and his ask inkling-foreign-listener, option a). Sections changed: Status, Context (rust-toolchain), Bright line (scoped to what the keepalive launches and adopts; foreign listener alerted, not gated), item 2 (what `validate` and `check-path --verify-sha256` check, rustc pin, distinct remap targets), item 3 (foreign listener, ctime stale check, backend entry not yet written), Approach G2a (result: passed on `234938483af0`), G2b (one REFUSING line per cause, ctime).
- 2026-11-29: Amended (P2 closed; Sam's standing grant 3). Sections changed: Status, Approach P2 (heading, results of G2b to G2f), Decision item 3 (`INKLING_ENABLED` default, backend entry written, memory figure), Consequences (G2f swap figure, reload and off-file facts). Bead gj36.3 and its children gj36.3.1 to gj36.3.17.
- 2026-11-29: Amended (Sam's answers of 2026-11-29; standing grant 3 for the wording). Bead z33i (FC2, "Faster passing arm"): both P3 arms run three repeats, the faster passing arm is the counting arm for G3b, G3c and the pooling rule, and the slot is served at its `--effort`. Sections changed: Approach P3 (paragraph, G3a, G3b, G3c, pooling), Decisions 5, 6, 7. Bead gj36.5: P4 is designed now and built only after G3a and G3b pass (Deferred, Decision 10; gates unchanged). Bead gj36.4: inkling-mac stays serving after P3 (Consequences).
- 2026-11-29: Amended (P3 closed; Sam's standing grant 3 for the wording, and his decision "keep it off, close 4.7"). Sections changed: Status, Decision item 3 (`INKLING_ENABLED` default wording), Approach P3 (heading, results of the battery, critique, SWE-bench and pooling), Consequences (inkling-mac off after P3, replacing "left serving"), Approach P3 paragraph and Decision 5 ("served at the counting arm's `--effort` after P3" replaced by off, not pooled, `INKLING_EFFORT` back at 0.9; arm B's 0.1 was the counting arm's effort for the gates only). Beads gj36.4 and gj36.4.4 to gj36.4.9.
- 2026-11-30: Amended (wording to match the P3 close and the P4 stop; Sam's standing grant 3; PR #193 critique, bead nvhg). Consequences: the P2-state plist bullet is dated and records the P3 build `erisinky@9792189fa312`, and "`pin_only` stays until P3" no longer reads as an expiry; the gate text (Approach P3) and Decision 6 record that the pooling rule was met (arm B 9/9 at 31.57 s) and Sam chose not to pool on 2026-11-29. P4: entry conditions met 2026-11-30, Exp 0 stop rule fired (h*s*(1-0.025) = 0.0021 on V25, 0.0049 on `gajx`), P4 stopped at the design by Sam on 2026-11-30, nothing built or allowlisted, G4a to G4e not run. Sections changed: Status, Approach (P3 gate text, P4 line, P4 gates), Consequences, Deferred, Decisions 6 and 10, Revision History. Bead gj36.5.1, nvhg.
- 2026-11-30: Amended (close critique 1dc1cdc, findings S1 to S5 and observations; wording to match reviewed code and recorded results, Sam's standing grant 3; the CLAUDE.md paragraph approved by Sam). Sections changed: title, Problem Statement (bullet 4), Decision, items 1, 3, 4 and 6, Bright line, Approach P0 (result, bead z7dk), P1 (G1b bound, after-P1 note), P2 (G2a for the served build, G2b to G2e not re-run, G2c, G2f), P3 (pooling reason), Research Findings (F3), Consequences, Decision 6.
- 2026-11-30: Amended (final follow-up amendments; wording to match merged, reviewed erisinky PRs and recorded results, Sam's standing grant 3). Decision item 1 and item 4: weak and strong parked contexts (erisinky PR #17, bead 2k83) with limits (a) to (f) and the `would_evict` reason, cancelled prefill (PR #20, bead ri8y); Approach P1 G1b: the multi-prompt G1b for the PR #3 port (PR #22, bead rdm2, Sam's decision of 2026-11-30; the single-prompt 0.0069 bound is still missed on g1b-long); new Follow-ups after P3 (closed beads with PRs, upstream PR #4 not ported, the served build note with its manifest entry, the gate-record rollup); mnz4 stated as live since Sam's reload (Approach P1 after-P1 note, P2 G2f finding, Consequences, Decision item 3); Follow-ups intro reworded (not every bead carries the `rdr-017` label); 51cj M5 load, weak and strong rule history and the same-directory emulation, and present-tense wording in item 4 and item 3 corrected after the fix check. CLAUDE.md: one line, mnz4 live (Sam, 2026-11-30). docs/MODEL_PROVENANCE.md: `keepalive-mac.sh` already calls `install-path` (bead zteb, `cdcb3d3`). Then: 4mrc item 5 merged as erisinky #23 (persona refused off the M5 quad fp16 prefill), served-build note at main f3f16fe, and the item 4 eviction line qualified to erisinky main.
- 2026-11-30: Amended (close critique 1ab6c1b, findings S1 to S5 and observations; wording to match recorded results, merged erisinky PR #24 and this repo's PR #199 (merged d5665e5), Sam's standing grant 3). Sections changed: frontmatter (`related_issues`), Status, Problem Statement (bullet 4), Decision item 3 (`INKLING_PAT` quoted from `keepalive-mac.sh`), Approach P2 (G2c relabelled falsified at the first spawn of each new binary path, with the PR #199 mitigation; Phase 2 heading line), Follow-ups after P3 (PR #24, G1c on `f3f16fe`, served-build note), Deferred (h defined as seconds-weighted, battery heuristic, K1 option, gate-text note on `SegmentSource`), Consequences (template guard, cross-host binary, P4 not settled). Bead gj36.
- 2026-11-30: Closed as partial (Problem bullets 1-3 delivered; bullet 4, `.ikv` reuse, stopped at the design by Exp 0). Post-mortem: [post-mortem/017-erisinky-inkling-backend-and-ikv.md](post-mortem/017-erisinky-inkling-backend-and-ikv.md). Bead gj36.
