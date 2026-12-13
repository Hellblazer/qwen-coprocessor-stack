---
title: "Inkling turbo in phlegethon: DSpark speculative decoding, turbo presets and the variable-loop model, served through serve-openai"
id: RDR-018
type: Feature
status: deferred
priority: high
author: hal
reviewed-by: self
created: 2026-12-02
accepted_date: 2026-12-03
related_issues: [qwen-coprocessor-stack-mr7l]
---

# RDR-018: Inkling turbo in phlegethon: DSpark speculative decoding, turbo presets and the variable-loop model, served through serve-openai

> Revise during planning; lock at implementation.
> If wrong, abandon code and iterate RDR.
> Prose: see REGISTER.md beside this file.

## Problem Statement

inkling-mac serves Inkling 2 Mini, a looped mixture-of-experts (MoE) model, from
our fork `Hellblazer/phlegethon` through its `serve-openai` command. In a looped
model each token runs the same stack of layers several times ("passes"); Inkling 2
Mini runs exactly 3. `serve-openai` decodes one token per step, with all 3 passes,
with no speculation. Two upstream lines of work have since shown faster decoding
and better reasoning on this model family, and neither is reachable from what we
serve.

- **Eriskii/erisinky v0.2.0** (the fork's upstream, 2026-11-28 to 12-01) adds
  DSpark, a speculative decoder that drafts several tokens with the small MTP
  ("multi-token prediction") head Thinking Machines ships with the model and
  checks them in one batched pass of the full model. It is lossless: the output
  distribution is the full model's. It also adds lossy "turbo" presets (WS3P,
  L17-Coda, think-compress) that change outputs for speed.
- **djkz/erisinky `turbo-varloop`** (2026-12-02, branched from v0.2.0) runs a
  second model, `thinkingmachines/TML-d24-varloop-research`, trained to work with
  1 to 5 passes, and adds adaptive depth: decode at 3 passes, step up to 4 passes
  in place when the reasoning gets long, step back down for the answer text.

The gaps below are what stand between that work and inkling-mac.

### Enumerated gaps to close

#### Gap 1: The fork cannot take upstream v0.2.0 as it stands

phlegethon is 159 commits ahead of its upstream and 7 behind (the census in
Research Findings). Both sides rewrote the same core files since they last met,
so v0.2.0 does not merge mechanically. Until it is merged, DSpark and everything
built on it (including `turbo-varloop`) is out of reach.

#### Gap 2: serve-openai has no speculative decoding

Every token served today costs one full 3-pass decode step. DSpark's upstream
claim is up to 1.76x decode at 128K context, measured on an M5 Pro. Nothing has
measured it on our M4 Max, and `serve-openai`'s prefix cache (checkpoints, parked
contexts and the pinned head, RDR-017) has no notion of a drafter whose state must
follow the context through a restore.

#### Gap 3: Lossy turbo presets would change outputs without anyone choosing it

Upstream turns `--fast` (DSpark + WS3P + L17-Coda) on by default for `chat`, `run`
and its server. WS3P changes MoE routing and quantizes one projection; L17-Coda
steers activations during thinking. Both change what the model says. Our server
must stay lossless unless a request or the backend config asks otherwise, and a
lossy preset must be measured in our harness before anyone relies on it.

#### Gap 4: No variable-loop model and no adaptive depth

`turbo-varloop`'s engine allocates per-pass state for 1 to 5 passes and can copy
pass 3's state into pass 4 mid-generation, so hard tokens get a fourth pass
without a restart. None of this exists in phlegethon, and the features live only
in a benchmark harness (`varloop-bench --policy ...`), not in any server.

#### Gap 5: The new assets have no provenance

DSpark needs `mtp.safetensors`; the varloop model needs its weights and a GGUF we
build from them; the steering features need small direction vectors (`.f32`); the
adapters are `.ilora` files in a third party's GitHub release. Upstream fetches
two of these from Hugging Face `resolve/main`, unpinned. RDR-016 forbids serving
anything that is not manifested and hash-verified.

#### Gap 6: Server-side tool execution has no sandbox and no place in the contract

`turbo-varloop`'s `+tool` lets the model call `python_exec` inside its thinking,
and `+sample_check` runs prompt examples through `python3`. Both run
model-written code on the host, and both have the server execute a tool, where
our agent contract has the client execute every tool.

#### Gap 7: No way to train or vet adapters

The `.ilora` adapters behind the best `turbo-varloop` results come from a KL-GRPO
trainer (a reinforcement-learning fine-tune with a penalty that keeps the policy
close to the base model) that needs a 48 GB CUDA GPU. We have no such GPU, and the
published adapters come from a source our provenance allowlist has no tier for.

## Relationship to Prior RDRs

| Prior RDR | Relationship | What it means for this one |
| --- | --- | --- |
| RDR-017 (Inkling on erisinky, closed) | Origin | It created phlegethon's `serve-openai`, the inkling-mac slot and the prefix cache. Its rationale, a fork we control serving one model with our own cache, still holds; this RDR extends that server and does not replace it. |
| RDR-016 (provenance, closed) | Precedent and constraint | Every new asset goes through `provenance.py`. Its allowlist names the trusted sources: `origin` (model authors) and `packager` (re-publishers, with `--derived-from`). The served Inkling GGUF came through the packager `lmstudio-community`. `thinkingmachines` was in neither tier; PR #219 (`fc066a3`, 2026-12-02) added it to `origin`, so the DSpark drafter and the varloop weights can be fetched from Thinking Machines. No tier covers third-party adapters (Gap 7). |
| RDR-006 (coding-agent eval, closed) | Precedent | The eval rules apply: numbers from another harness are leads; reproduce an anchor in ours first. Upstream's AIME/LiveCodeBench figures are leads, not results. |

Searched the RDR list for "speculative", "DSpark", "Inkling", "phlegethon",
"provenance" and "sandbox"; the three above are the only overlaps.

## Context

### Background

inkling-mac was turned off after the RDR-017 P3 measurements and serves again
since 2026-11-30, pinned-only, with coder-mac off. On 2026-12-01 a survey of
upstream (T2 thread `threads/pyrrho`) found v0.2.0; Sam chose to wait on DSpark.
On 2026-12-02 the `turbo-varloop` branch appeared, and Sam asked for an RDR to
integrate both lines.

Bead mr7l, filed the same day, measures a different route: Inkling on mainline
llama.cpp, which gained Inkling support on 2026-11-20. This RDR and mr7l are
alternatives for the same slot (see Alternatives).

### Technical Environment

- Hardware: M4 Max, 128 GB unified memory, Metal 4 (no M5 neural accelerators).
- phlegethon `main` at `7018854` (2026-12-01), Rust, Metal kernels; served
  entry `phlegethon@dd2ebf9c3525`.
- Upstream: `Eriskii/erisinky` main (v0.2.1, `41f3bd6`); `djkz/erisinky`
  `turbo-varloop` (`f799b16`). Both GPL-3.0, as is phlegethon.
- Served model: `inkling-2-mini-gguf@23c938b0` (Q4_K_M).
- Keepalive: `scripts/ops/keepalive-mac.sh`, slot `inkling-mac` on :8086.

## Research Findings

### Investigation

Read from git objects in `/Volumes/SanHell/git/phlegethon` after fetching
`upstream` (Eriskii) and `djkz/turbo-varloop`, 2026-12-01 and 12-02: commit
logs, diffstats, `README.md`, `docs/varloop_report.md`, `src/models.rs`,
`tools/varloop/train_varloop_grpo.py`.

#### Dependency Source Verification

| Dependency | Source Searched? | Key Findings |
| --- | --- | --- |
| Eriskii/erisinky v0.2.0/0.2.1 | Yes | DSpark (`src/spec.rs`, `src/dspark.rs`, `src/verify.metal`), turbo presets, `--fast` default ON, auto-download in `src/models.rs` |
| djkz/erisinky turbo-varloop | Yes | Variable passes in `src/engine.rs`, policies in `src/varloop_bench.rs`, trainer in `tools/varloop/` |
| thinkingmachines/TML-d24-varloop-research | Yes (HF API metadata via `provenance.py`) | Apache-2.0, ungated, commit `422ff4f8`; one 18.19 GiB pre-quantized safetensors plus a 0.59 GiB `mtp.safetensors`; no GGUF published |
| `scripts/ops/provenance/allowlist.json` | Yes | `thinkingmachines` was in no tier; PR #219 (`fc066a3`) added it to `origin` |
| mlx / llama.cpp | N/A | Not used by this design |

### Key Discoveries

- **Verified (source search)** Census of the merge: phlegethon `main` is 159
  commits ahead of and 7 behind `upstream/main`; the merge base is `4be5bed`
  (2026-11-27). Since then both sides changed 14 files: `.gitignore`,
  `Cargo.lock`, `Cargo.toml`, `README.md`, `src/batch.rs`, `src/engine.rs`,
  `src/kv256k.rs`, `src/lib.rs`, `src/main.rs`, `src/metal.rs`,
  `src/offload.rs`, `src/prefill.metal`, `src/sampler.rs`, `src/session.rs`.
  The heaviest overlaps, as inserted lines ours/theirs: `src/main.rs` 538/3667,
  `src/engine.rs` 1221/1976, `src/batch.rs` 72/1069.
- **Verified (source search)** Upstream v0.2.0+ is 30 files, 31,523 insertions
  over our merge base's upstream side; `turbo-varloop` adds 15 files, 3,655
  insertions over upstream `588b41e`.
- **Verified (source search)** DSpark's drafter is the MTP head
  `mtp.safetensors` from `thinkingmachines/Inkling-2-Mini`, quantized on GPU at
  load. Upstream fetches it, and the model GGUF from
  `lmstudio-community/Inkling-2-Mini-GGUF`, by `resolve/main` URLs in
  `src/models.rs` (lines 24-32), unpinned.
- **Verified (source search)** The drafter's kernels use Metal 4 `matmul2d`
  tensor ops. phlegethon already runs `matmul2d` kernels on this M4 Max (its
  prefill and batch code, tested in commit `67669fa`). The adaptive-K controller
  is fitted to M5 Pro verify-cost curves (`src/spec.rs`, "M5 Pro Cost-Aware
  Adaptive K Controller"); a fixed `--spec-k` bypasses it.
- **Verified (source search)** Turbo presets are lossy by construction: WS3P
  sets stage-differential MoE routing masses and quantizes `moe_down` to Q4_0;
  L17-Coda adds a steering vector at layer 17 inside `<|content_thinking|>`.
  Upstream's README names `--slow` the "unmodified exact 3-pass lossless
  baseline".
- **Verified (source search)** `turbo-varloop` features are policy strings of
  `varloop-bench` (`src/varloop_bench.rs`, 1,483 lines); `serve` and
  `serve-openai` do not reach them. Adaptive depth is
  `mirror_pass_kv_cs_range` in `src/engine.rs` plus the ramp logic in
  `varloop_bench.rs`.
- **Verified (source search)** The KL-GRPO trainer loads the model on
  `cuda:0` (`train_varloop_grpo.py:381`) and uses `torch.cuda` memory APIs; the
  report states about 19 GB VRAM on a 48 GB L40S.
- **Documented** (djkz `docs/varloop_report.md`, M5 Max, single runs, their
  harness): AIME 2025 26/30 at 76.2 tok/s against 24/30 for upstream `--fast`;
  LiveCodeBench mix 27/30 against 23/30 in 73.7 against 77.8 minutes; the
  `.ilora` adapters are rank-8, 17.13 MiB, attention and loop-controller only.
  The 27/30 needs an adapter plus `ramp`, `fast_emit` and `sample_check`; the
  varloop model with `ws5p`, DSpark and `loopcd` and no adapter scored 22/30 in
  82.9 minutes, against 23/30 for the stock model; AIME 30/30 needs the
  in-thinking Python tool. The varloop model uses its own bundled
  `mtp.safetensors` as its drafter (report lines 72, 80-84, 108; T2
  `018-research-7`). Leads only (RDR-006).
- **Documented** (Eriskii README, M5 Pro): DSpark lossless up to 1.76x decode at
  128K; `--fast` 1.82x wall over 310 paired tasks.
- **Verified (measured, RDR-017 P3)** Our anchors on the M4 Max with the served
  entry's lineage: battery 9/9 at median 53.1 s (effort 0.9) and 31.57 s
  (effort 0.1); SWE-bench gold-clean 25 at effort 0.1, 15/25 in 3.36 h; the P3
  request log prefilled 4.1% of 24.9M prompt tokens (prefix cache); 12.6 GB
  footprint under two interleaved sessions.
- **✅ Verified** (source search) The varloop model at commit
  `422ff4f8301c1e26ffbc3ec999a16f4bb450e78c` is Apache-2.0, not gated, and
  public. Its architecture is `Inkling2LoopForConditionalGeneration`
  (`inkling2_loop`), tagged image-text-to-text. It ships one pre-quantized
  safetensors file of 18.19 GiB (with `hf_quant_config.json`; the format was not
  read) and a 0.59 GiB `mtp.safetensors` drafter, both with upstream sha256. No
  GGUF is published there, so djkz's 16.3 GiB Q4_K_M figure is unverified.
  *Source: `provenance.py hf-meta` and `fetch_hf_model_meta`, 2026-12-02; T2
  `018-research-4`.*
- **✅ Verified** (source search) When this RDR was drafted, `thinkingmachines`
  was in no allowlist tier. The `origin` tier listed Qwen, openai, zai-org, moonshotai, deepseek-ai,
  google, meta-llama, mistralai, nvidia, prism-ml and BAAI. The served Inkling
  GGUF came through the packager `lmstudio-community`, `derived_from`
  `thinkingmachines/Inkling-2-Mini@ed40e7da`. Any file fetched from Thinking
  Machines, both drafters included, needed `thinkingmachines` in `origin`;
  PR #219 (`fc066a3`, 2026-12-02) added it. *Source: `scripts/ops/provenance/allowlist.json`,
  `models/MANIFEST.json`; T2 `018-research-5`.*
- **❓ Assumed** (docs only) How the pre-quantized varloop checkpoint becomes a
  GGUF that phlegethon loads, and that GGUF's size and quality, are unknown.
  djkz's report says only "convert text weights to Q4_K_M GGUF". *Source: djkz
  `docs/varloop_report.md`; T2 `018-research-6`.*

### Critical Assumptions

- [ ] A1: v0.2.0 merged into phlegethon keeps exact greedy parity with today's
  served build on the stock model — **Status**: Unverified — **Method**: Spike
  (Phase 1 parity gate)
- [ ] A2: DSpark is lossless on the M4 (upstream `check-spec` passes) and its
  decode beats `--slow` at some fixed K at 8K, 32K and 64K context —
  **Status**: Unverified — **Method**: Spike
- [ ] A3: After a prefix-cache restore (rollback, swap, pin), one of two
  drafter treatments keeps acceptance useful at an affordable cost: (a) the
  drafter's context is snapshotted and parked with the target's, or (b) the
  drafter's window restarts at the restore point. Outputs stay exact either way,
  because the full model verifies every drafted token; the open questions are
  bytes per parked context against the parked cap and the acceptance rate after
  a restore. Rebuilding the drafter from the token list is not possible: its
  context comes from the full model's hidden states, not from tokens (T2
  `018-research-7`) — **Status**: Unverified — **Method**: Spike
- [ ] A4: `TML-d24-varloop-research` converts to a GGUF phlegethon loads —
  **Status**: Partly verified. The license (Apache-2.0) and a pinnable commit
  (`422ff4f8`) are confirmed by source search; the conversion is unverified —
  **Method**: Spike (Phase 4 Step 1)
- [ ] A5: The varloop model fits in memory beside vision-mac with 5-pass state:
  its GGUF (size unknown until conversion; djkz reports about 16.3 GiB), K/V,
  conv state, snapshots and parked contexts at 1.5 times their 3-pass size
  (72 layer slots against 48), and its 0.59 GiB drafter. The keepalive floor
  `INKLING_MIN_FREE_GB` (27, derived at 3 passes, `keepalive-mac.sh:98`) is
  rederived from the measurement — **Status**: Unverified — **Method**: Spike

## Proposed Solution

### Approach

Bring both lines into phlegethon on a branch, keep `serve-openai` and its prefix
cache as the only serving path, and add each feature as an explicit,
per-backend or per-request option whose default is the lossless baseline. Every
asset goes through `provenance.py`; nothing in the served binary downloads. Each
feature ships only after it is measured on the M4 Max in our harness against the
RDR-017 anchors.

### Technical Design

1. **Merge.** Merge `upstream/main` into a phlegethon branch, resolving the 14
   shared files with our side's semantics for anything `serve-openai`, the
   prefix cache, chunked weights or the M4 prefill fallback depend on. The
   auto-download paths (`src/models.rs`) are compiled out. The served binary
   discovers no file implicitly: `serve-openai` refuses to start without `-m`
   (today it falls back to a built-in LM Studio path, `src/main.rs:15`), takes
   the drafter only from an explicit `--dspark PATH`, and with `--spec` and no
   readable drafter it refuses to start, never falling back to plain decode.
   Upstream and djkz also find sidecar files by search, and the served path
   drops each search: upstream's `find_sidecar` (`src/models.rs:131`) looks in
   `$INKLING_MODELS_DIR`, the executable's directory, `./models`,
   `../inkling-engine/models`, `~/.inkling/models`, the LM Studio cache and the
   build checkout (`src/models.rs:6-13`); several `--turbo` modes default to
   `.ipatch` files at fixed `/Users/eris/...` paths (`src/main.rs:277-343`);
   djkz's `resolve_model_asset` (`src/main.rs:17`) searches five directories
   for `think_effort_l17.f32` and then falls back to a fixed `/Users/eris/...`
   path. In the served binary an `.ipatch`, `.f32` or other sidecar comes only
   from a flag that names it, and the keepalive gates that file like the
   drafter. The L17 vector built into upstream's binary (`include_bytes!`,
   `src/models.rs:39`) is covered by the runtime entry's hash. djkz's L17
   harvest (`src/mechinterp.rs:2107`) is an offline analysis command and is not
   ported.
   The keepalive gate changes with it: `inkling_argv_ok`
   (`keepalive-mac.sh:959`) accepts only `-m/--model`, `-c/--ctx`, `--effort`,
   `--port` and `--host`, and `inkling_prov_ok` checks exactly two files
   (`:761`), with the GGUF path and id fixed (`:102-103`). The slot must accept
   each new flag, gate every file the command line names (drafter, varloop
   GGUF) against the manifest, and take the GGUF id from the plist.
2. **Lossless DSpark in serve-openai.** A `--spec` server flag (with `--dspark
   PATH`, `--spec-k N`) enables DSpark; off by default. The served config sets it
   per backend through the keepalive plist. K is fixed until an M4 cost curve is
   fitted (Step 2.3). Prefix-cache rule: after any restore, either the
   drafter's context is restored from the snapshot, or its window restarts at
   the restore point (upstream already restarts it on a gap or rewind,
   `dspark.rs:1009`); A3's spike picks one. `EngineContext` (prefill, snapshot,
   restore, truncate, `first_token`, KV export and exchange) has no drafter and
   no multi-token commit; with `--spec` a step commits a burst of accepted
   tokens, and streaming, `max_tokens` and `cache.finish` must see only
   committed tokens.
3. **Turbo presets as opt-in.** Two server flags, named apart from upstream's
   `--turbo` (which there implies `--spec` and its own mode list):
   `--preset-allow LIST` is the set of presets any request may get, and
   `--preset-default NAME` is what a request with no preset field gets. Presets
   have no order, so the limit is a set, not a level. `lossless` is always in
   the set. `ramp` is a member like any preset: a request's `ramp` field is
   refused unless `ramp` is in the set. A server whose `--preset-default` is
   not in its `--preset-allow` set refuses to start. Both default to
   `lossless`, so a server started without them behaves exactly as today. A
   request may ask for a preset in the set in an extension object;
   `serve-openai`'s parser ignores keys it does not read (`request.rs:9`), so
   the object is additive. A prefix-cache entry records the preset it was
   computed under and is reused only by a request with the same preset,
   because a lossy preset changes the stored state (inferred, not read). Agent
   clients that cannot add body fields (the qwen-code SDK has no
   request-header channel, and body-field forwarding is inferred, not read)
   get the slot's `--preset-default`. Changing it is a change to the slot's
   plist on Sam's go, not a second backend: the slot runs one phlegethon
   engine at a time (`keepalive-mac.sh:829`). Preset names follow upstream's where they
   exist (`lossless`, `ws3p`, `ws2p`) and add `l17coda`, `dyn_think`, `ws5p`
   and `loopcd`. `reasoning_effort` keeps its present meaning and is
   independent of the preset. The reqlog records the preset per request.
4. **Variable-loop model.** Port `load_with_passes(1..=5)`, per-pass KV and conv
   state, `mirror_pass_kv_cs_range`, `ramp` and `fast_emit` into the engine and
   the `serve-openai` decode loop. A checkpoint carries every allocated pass's
   state. A context's state is a function of its tokens alone only while every
   position has run at the pass count a cold prefill of those tokens uses. Two
   things break that: a ramp up, after which a later pass's rows at earlier
   positions are copies of pass 3's rows (`mirror_pass_kv_cs_range`, djkz
   `engine.rs:4681`), and any decode at fewer passes than the prefill, such as
   `fast_emit` dropping to 3 passes for the answer text
   (`varloop_bench.rs:671`). Rule: no checkpoint is taken and no context is
   parked after the first position run at a pass count other than the
   prefill's; a later request reuses the context only up to the last
   checkpoint taken before that position. At
   5 passes the engine allocates 72 layer slots against 48 at 3 (djkz
   `engine.rs:726-727`), so K/V, conv state, snapshots and parked contexts are
   1.5 times larger (A5). The varloop model is a separate manifest entry and a
   separate keepalive configuration of the same slot (one phlegethon engine at
   a time).
5. **`dyn_think`** joins the presets as a lossy option.
6. **Server-side tools (Gap 6).** `python_exec` in thinking and `sample_check`
   are off unless the server starts with `--allow-server-tools`. Code runs under
   macOS `sandbox-exec` with a profile denying network, denying writes outside a
   per-call temp directory, and bounded CPU time and output size. The tool
   exchange stays inside the thinking block and is never returned to the client
   as a tool call. A security review gates this phase.
7. **Adapters (Gap 7).** phlegethon loads `.ilora` with upstream's
   `has_moe_lora()` fix. Which adapters may be served is Sam's decision: our own
   training (needs rented CUDA time, a spend), or third-party files pinned by
   sha256 under a new RDR-016 tier. Until then no adapter is served.

```text
// Illustrative request extension (Assumed; fixed during Phase 2)
{ "model": "inkling", "messages": [...],
  "phlegethon": { "preset": "lossless" | "ws3p" | "ws3p+l17coda" | "dyn_think"
                            | "ws5p" | "ws5p+loopcd",
                  "ramp": "3:4:1536" } }
```

### Existing Infrastructure Audit

| Proposed Component | Existing Module | Decision |
| --- | --- | --- |
| Speculative decode in the server | phlegethon `src/openai/engine_api.rs`, `server.rs` | Extend: add a DSpark-backed decode path behind `--spec` |
| Prefix cache with drafter state | `src/openai/prefix.rs`, `parked.rs` | Extend: snapshots carry the drafter's context or the drafter restarts on restore (A3) |
| Asset acquisition | `scripts/ops/provenance/provenance.py` | Reuse: `fetch` for origin assets, `register` for self-built GGUF |
| Slot lifecycle and gate | `scripts/ops/keepalive-mac.sh` inkling-mac slot (`inkling_argv_ok`, `inkling_prov_ok`) | Extend: plist keys for each new flag, an argv whitelist that accepts them, a gate over every file the command line names, a GGUF id from the plist |
| Request log | `src/openai/reqlog.rs` | Extend: preset, K, acceptance rate, passes used |
| Battery and SWE-bench harness | `extensions/qwen-toolkit/battery`, `scripts/coding-eval` | Reuse unchanged |

### Decision Rationale

The fork is where we already control serving, provenance and the cache; RDR-017's
reason for it holds. Making every lossy feature opt-in keeps the served behaviour
exactly what was measured until a measurement says otherwise. Porting the
varloop policies into `serve-openai`, not running `varloop-bench`, is what makes
them reachable from the supervisor at all.

## Alternatives Considered

### Alternative 1: Mainline llama.cpp for Inkling (bead mr7l)

**Description**: Serve Inkling from a stock `llama-server` (Inkling support
since llama.cpp #32694, DFlash2 speculation in #33073) under the existing runtime
provenance path.

**Pros**: No fork to maintain; speculation comes from upstream; same runtime path
as embed and rerank.

**Cons**: No variable-loop model, no turbo presets, no adaptive depth; prompt
caching for Inkling's recurrent state is unmeasured against our 4.1% prefill.

**Reason for rejection**: Not rejected as a measurement. It cannot deliver Gaps 3
and 4. mr7l runs beside this RDR; if it wins on the stock model, Phase 2 of this
RDR is reconsidered.

### Alternative 2: Rebase phlegethon onto upstream and drop our server

**Description**: Take upstream wholesale and use its `serve` command.

**Pros**: No merge to maintain.

**Cons**: Loses `serve-openai`, the prefix cache, chunked weights, the M4 prefill
fallback and the provenance-only model path; upstream's server defaults to lossy.

**Reason for rejection**: Throws away the parts RDR-017 measured.

### Briefly Rejected

- **Run `varloop-bench` as the server**: it is a batch benchmark with no HTTP
  surface.
- **Serve the published `.ilora` adapters now**: no provenance tier covers them.

## Trade-offs

### Consequences

- The fork carries a large merge and must re-merge future upstream releases.
- Default behaviour of inkling-mac does not change until a measured opt-in is
  turned on.
- Two Inkling models share one slot, one at a time, chosen by the plist.

### Risks and Mitigations

- **Risk**: The merge breaks greedy parity or the prefix cache.
  **Mitigation**: Phase 1 gate: exact greedy parity on fixed prompts against
  `phlegethon@dd2ebf9c3525`, and the existing `serve-openai` test suite.
- **Risk**: DSpark is slower on the M4 than plain decode.
  **Mitigation**: A2 is measured before any plist change; if it loses at every K,
  Phase 2 stops and records why.
- **Risk**: Sandboxed code escapes or exhausts the host.
  **Mitigation**: off by default, `sandbox-exec` deny-by-default profile, a
  security review before Phase 5 activates.
- **Risk**: Memory with the varloop model plus vision-mac, at 5-pass state.
  **Mitigation**: A5 measured at 5 passes with the drafter loaded; the
  keepalive's floor (`INKLING_MIN_FREE_GB`, derived at 3 passes) is rederived
  from the measurement.

### Failure Modes

- DSpark acceptance collapses after a restore (A3 wrong): visible as acceptance
  rate in the reqlog; outputs stay correct because verification is exact, only
  speed drops.
- A request asks for a preset, or a `ramp`, that is not in the server's
  `--preset-allow` set: the request is refused with a 400 naming the set, never
  silently downgraded or upgraded. A request with no preset field gets the
  server's `--preset-default`, `lossless` unless the plist sets it. A plist
  whose default is not in its set leaves the server refusing to start, logged
  by the keepalive.
- The varloop GGUF fails the gate: the keepalive logs `REFUSING`, as today.

## Implementation Plan

### Prerequisites

- [ ] A2 verified in Phase 0 before Phase 1 starts
- [ ] Sam's go for each plist change and keepalive reload
- [ ] Sam's decision on adapters (Phase 6)
- [x] Sam adds `thinkingmachines` to the `origin` tier of `allowlist.json`
  (needed by Phase 0 Step 1 and Phase 4 Step 1; done 2026-12-02, PR #219,
  `fc066a3`)

### Minimum Viable Validation

`serve-openai` with `--spec` serves the stock model on the M4 Max through the
supervisor (Phase 2 Steps 4 and 5), passes the battery 9/9, and decodes faster
than the same build without `--spec` at 32K context, with exact greedy parity
between the two (Phase 2 Step 3).

### Phase 0: Spike DSpark on an unmodified upstream build

#### Step 1: Fetch `mtp.safetensors` from `thinkingmachines/Inkling-2-Mini` at a pinned commit through `provenance.py`

#### Step 2: Build upstream at a pinned commit on a scratch path; run `check-spec` and a decode sweep on the M4 at fixed K = 1..7 and 8K/32K/64K against `--slow`

Nothing serves from this build. Upstream turns on `--fast` (DSpark, `ws3p`
and L17-Coda) by default and searches for and downloads missing files, so
every run names its files and switches those off: `-m` names the served
manifested GGUF, `--dspark` names Step 1's manifested drafter,
`INKLING_NO_AUTO_DOWNLOAD=1` is set, and `--spec-k` is fixed. Which upstream
flags give DSpark with no turbo preset and no L17 steering is read from the
source at this step (not read yet); the run log must show neither. The
inkling-mac slot is held down (`touch inkling-mac.off`) for the spike: the
slot allows one phlegethon engine at a time (`keepalive-mac.sh:829`), and the
two would share memory. If DSpark does not beat `--slow` at any K (A2 fails),
stop and record why; Phase 1 does not start. Compare with mr7l's numbers if
they exist.

### Phase 1: Merge upstream v0.2.x into phlegethon

#### Step 1: Merge a pinned upstream commit on a branch and resolve the 14 shared files
#### Step 2: No implicit file discovery and no silent degrade in the served path: no downloads, no sidecar search (`find_sidecar`, `resolve_model_asset`, fixed `.ipatch` and `.f32` paths), `-m` required, drafter and sidecars only from flags, refuse when `--spec` has no drafter (Technical Design 1)
#### Step 3: Parity gate against the served build; run upstream `check-spec`, `check-verify`

### Phase 2: Lossless DSpark in serve-openai

#### Step 1: Manifest the Phase 0 drafter
#### Step 2: `--spec`, `--dspark`, `--spec-k` in serve-openai; multi-token commit in the decode loop; drafter through prefix-cache restores (A3, Technical Design 2)
#### Step 3: M4 decode sweep at fixed K = 1..7 and 8K/32K/64K, with greedy parity between `--spec` on and off; fit an M4 cost curve if adaptive K helps. Run by hand with the slot held down, as in Phase 0 Step 2
#### Step 4: Trial activation by the Phase 7 recipe, on Sam's go
#### Step 5: Battery and SWE-bench gold-clean 25 through the supervisor against the trial build, compared to the RDR-017 anchors
#### Step 6: Keep the trial plist if Step 5 holds the anchors; otherwise restore the previous plist and reload on Sam's go

### Phase 3: Turbo presets as opt-in

#### Step 1: Preset set (`--preset-allow`), default preset and the request field (Technical Design 3); reqlog fields; preset in the prefix-cache key
#### Step 2: Trial activation by the Phase 7 recipe, on Sam's go
#### Step 3: Measure each preset in the battery and SWE-bench gold-clean 25
#### Step 4: Keep or restore, as in Phase 2 Step 6

### Phase 4: Variable-loop model

Phase 4 does not ship on its own. djkz's own table (Research Findings) shows
the varloop model with `ws5p`, DSpark and `loopcd` at 22/30 on their coding
mix against 23/30 for the stock model, and the 27/30 result needs an adapter
plus `ramp`, `fast_emit` and `sample_check` (Phases 5 and 6). Phase 4 is
measured against the stock model at the same preset, and activated only
together with whichever of Phases 5 and 6 its measurement needs.

#### Step 1: Acquire and convert `TML-d24-varloop-research` (A4); manifest it and its own `mtp.safetensors`
#### Step 2: Per-pass state, `mirror_pass_kv_cs_range`, `ramp`, `fast_emit`, `dyn_think`, `ws5p`, `loopcd` in the engine and serve-openai; contexts that ran at another pass count follow the cache rule in Technical Design 4
#### Step 3: Memory at 5 passes (A5), run by hand with the slot held down; the keepalive floor rederived
#### Step 4: Trial activation by the Phase 7 recipe, on Sam's go, together with the Phase 5 and 6 parts the measurement needs
#### Step 5: The same measurements as Phase 2 Step 5
#### Step 6: Keep or restore, as in Phase 2 Step 6

### Phase 5: Server-side tools in thinking (sandboxed)

#### Step 1: `sandbox-exec` profile, limits and `--allow-server-tools`
#### Step 2: Security review
#### Step 3: After the review passes: trial activation by the Phase 7 recipe on Sam's go, measurement, then keep or restore as in Phase 2 Step 6

### Phase 6: Adapters

#### Step 1: `.ilora` loading with the `has_moe_lora()` fix, behind a manifest check
#### Step 2: Sam's decision: train our own (rented CUDA) or a pinned third-party tier
#### Step 3: If Step 2 allows an adapter: trial activation by the Phase 7 recipe on Sam's go, measurement, then keep or restore as in Phase 2 Step 6

### Phase 7: Operational activation

Each feature is activated in its own phase (Phase 2 Steps 4 to 6, Phase 3
Steps 2 to 4, Phase 4 Steps 4 to 6, Phase 5 Step 3, Phase 6 Step 3), by the
same recipe. A trial activation is measured before it is kept. During a
trial only requests that name the inkling-mac backend reach the build,
because that backend is `pin_only`.

#### Activation Step 1: Keepalive argv whitelist and file gate for the phase's new flags and files (Technical Design 1), with offline tests
#### Activation Step 2: New runtime entry, install copy, Full Disk Access grant, `expected_build`, plist keys
#### Activation Step 3: Keepalive reload on Sam's go; supervisor shakeout

### Day 2 Operations

| Resource | List | Info | Delete | Verify | Backup |
| --- | --- | --- | --- | --- | --- |
| Manifest entries (mtp, varloop GGUF, vectors) | In scope (`provenance.py`) | In scope | In scope | In scope (`verify`) | N/A (git) |
| Plist keys | In scope | In scope | In scope | Keepalive log | N/A |

### New Dependencies

None beyond upstream's Rust crates (GPL-3.0-compatible, checked in the merge).
The trainer's PyTorch/CUDA stack is not a serving dependency.

## Test Plan

- **Scenario**: merged build, `--spec` off — **Verify**: greedy tokens identical to `phlegethon@dd2ebf9c3525` on the parity prompt set
- **Scenario**: `--spec` on, temperature 0 — **Verify**: tokens identical to `--spec` off
- **Scenario**: rollback, swap and pin restores with `--spec` — **Verify**: identical tokens to a cold run of the same prompt; acceptance rate recovers
- **Scenario**: request asks for a preset, or a `ramp`, not in `--preset-allow` — **Verify**: 400 naming the set
- **Scenario**: server started with a `--preset-default` not in its `--preset-allow` set — **Verify**: refuses to start
- **Scenario**: a prompt served under `ws3p`, then the same prefix requested `lossless` — **Verify**: no prefix-cache reuse across the two presets; tokens match a cold `lossless` run
- **Scenario**: request with no preset field, server without `--preset-default` — **Verify**: served `lossless`; reqlog says so
- **Scenario**: ramp 3 to 4 passes mid-thinking, then a follow-up request — **Verify**: no checkpoint or park after the ramp; the follow-up reuses only up to the last checkpoint before the ramp
- **Scenario**: prefill at 4 passes, `fast_emit` decodes the answer at 3, then a follow-up request — **Verify**: no checkpoint or park after the first 3-pass position; the follow-up reuses only up to the last checkpoint before it
- **Scenario**: checkpoint and restore at 5 passes before any ramp — **Verify**: all pass states restored; tokens match a cold run
- **Scenario**: `python_exec` tries network, writes outside temp, loops forever — **Verify**: each denied or killed, logged, generation continues
- **Scenario**: served binary started without `-m` — **Verify**: refuses; no network request
- **Scenario**: `.ipatch` and `think_effort_l17.f32` files placed in the working directory, `~/.inkling/models` and the LM Studio cache, and no flag naming one — **Verify**: none is opened (checked with `fs_usage` or the startup log)
- **Scenario**: `--spec` with the drafter path missing or unreadable — **Verify**: refuses to start; no plain-decode fallback
- **Scenario**: keepalive slot with the new flags and an unmanifested drafter — **Verify**: `REFUSING`, naming the drafter

## Validation

### Testing Strategy

Unit and integration tests in phlegethon (`cargo test`, the `serve-openai`
suite); the keepalive's offline shell tests for new plist keys; battery and
SWE-bench gold-clean 25 for every opt-in, compared to the RDR-017 anchors.

### Performance Expectations

None stated in advance; upstream's figures are M5 leads. Phase 2 Step 3 produces
the M4 numbers.

## Finalization Gate

### Contradiction Check

No contradiction between the findings and the design was found. Two tensions are
handled in the design, not left open:

- Upstream defaults `--fast` (lossy) to on; the design keeps the lossless path
  the default and makes every lossy preset opt-in (Gap 3, Technical Design 3).
- Upstream's speed figures are from M5 hardware and its adaptive-K controller
  is fitted to the M5 Pro; the design fixes K until an M4 curve is measured
  (Technical Design 2, Phase 2 Step 3), and Performance Expectations states no
  target.

The draft said the existing provenance tiers covered Thinking Machines files;
the allowlist read (T2 `018-research-5`) showed they did not, and the text now
names the allowlist change as a prerequisite.

### Assumption Verification

A1-A5 are unverified; each is verified in the phase that needs it (see Critical
Assumptions).

#### API Verification

| API Call | Library | Verification |
| --- | --- | --- |
| DSpark engine entry points | erisinky v0.2.x | Source Search (Phase 2 Step 2) |
| `mirror_pass_kv_cs_range` | djkz turbo-varloop | Source Search (Phase 4 Step 2) |

### Scope Verification

The Minimum Viable Validation is Phase 2 Steps 3 to 6 and is in scope; Phase 0
decides beforehand whether Phase 1 starts.

### Cross-Cutting Concerns

- **Versioning**: new `phlegethon@<commit12>` runtime entry per served build
- **Build tool compatibility**: cargo, Metal 4 on macOS 27
- **Licensing**: phlegethon and both upstream lines are GPL-3.0; the varloop model is Apache-2.0 (T2 `018-research-4`)
- **Deployment model**: keepalive-mac slot, Sam's go per reload
- **IDE compatibility**: N/A
- **Incremental adoption**: every feature opt-in; default unchanged
- **Secret/credential lifecycle**: N/A
- **Memory management**: A5; `INKLING_MIN_FREE_GB` from measurement

### Proportionality

The RDR is large because it covers seven gaps across two upstream lines. Phase
0 is a spike on an unmodified upstream build that decides whether the merge
(Phase 1) is worth doing. Phase 2 is the Minimum Viable Validation and delivers
lossless DSpark on its own, with its own activation step; Phase 3 ships or stops
on its own measurement. Phases 4 to 6 are not independent: by djkz's own
results the varloop model gains only with an adapter and the in-thinking tools,
so Phase 4 is activated only together with what its measurement needs from
Phases 5 and 6. The two highest-risk parts are held behind
explicit gates rather than designed in depth here: server-side code execution
(Phase 5) behind a security review, and adapters (Phase 6) behind Sam's
decision on training spend or a provenance tier. If Phase 2's measurement shows
DSpark losing on the M4 (A2), Phases 3 to 6 are re-examined before any work on
them starts.

## Revision History

- 2026-12-02: Gate round 1 — PASSED (0 Critical, 11 Significant, 0 ship-blocker(s)); blob `feea95cae3b7`; critique `qwen-coprocessor-stack_rdr/018-gate-critique-2026-12-02-r1`.
- 2026-12-03: Gate round 2 — PASSED (0 Critical, 2 Significant, 0 ship-blocker(s)); blob `987d9ea1e8e8`; critique `qwen-coprocessor-stack_rdr/018-gate-critique-2026-12-03-r2`.
- 2026-12-04: Deferred (Sam, ask `rdr018-no-m4-route`, option 2). Phase 0 failed A2: upstream DSpark aborts on the M4 Max because verify needs the fp16 hgemm engine, whose layout check fails there (bead pxky.1). The turbo presets and L17 steering take effect only inside that verify step, so dropping DSpark leaves nothing to serve faster on the stock model (T2 `qwen-coprocessor-stack_rdr/018-replan-source-check-2026-12-04`). Resumes on M5 hardware or an M4 verify path. The drafter manifest entry (PR #220) stays open.
