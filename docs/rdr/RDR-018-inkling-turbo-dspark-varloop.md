---
title: "Inkling turbo in phlegethon: DSpark speculative decoding, turbo presets and the variable-loop model, served through serve-openai"
id: RDR-018
type: Feature
status: draft
priority: high
author: hal
reviewed-by:
created: 2026-12-02
accepted_date:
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
| RDR-016 (provenance, closed) | Precedent and constraint | Every new asset goes through `provenance.py`. Its allowlist names the trusted sources: `origin` (model authors) and `packager` (re-publishers, with `--derived-from`). `thinkingmachines` is in neither tier; the served Inkling GGUF came through the packager `lmstudio-community`. Fetching the DSpark drafter or the varloop weights from Thinking Machines needs Sam to add it to `origin`. No tier covers third-party adapters (Gap 7). |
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
| `scripts/ops/provenance/allowlist.json` | Yes | `thinkingmachines` is in no tier |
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
  Leads only (RDR-006).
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
- **✅ Verified** (source search) `thinkingmachines` is in no allowlist tier.
  The `origin` tier lists Qwen, openai, zai-org, moonshotai, deepseek-ai,
  google, meta-llama, mistralai, nvidia, prism-ml and BAAI. The served Inkling
  GGUF came through the packager `lmstudio-community`, `derived_from`
  `thinkingmachines/Inkling-2-Mini@ed40e7da`. Any file fetched from Thinking
  Machines, both drafters included, needs Sam to add `thinkingmachines` to
  `origin`. *Source: `scripts/ops/provenance/allowlist.json`,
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
- [ ] A3: The drafter's state can be rebuilt or snapshotted so a prefix-cache
  restore (rollback, swap, pin) leaves DSpark correct — **Status**: Unverified
  — **Method**: Source Search, then Spike
- [ ] A4: `TML-d24-varloop-research` converts to a GGUF phlegethon loads —
  **Status**: Partly verified. The license (Apache-2.0) and a pinnable commit
  (`422ff4f8`) are confirmed by source search; the conversion is unverified —
  **Method**: Spike (Phase 4 Step 1)
- [ ] A5: The varloop model at Q4_K_M (about 16.3 GiB per the report) fits the
  keepalive's memory floor beside vision-mac — **Status**: Unverified —
  **Method**: Spike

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
   auto-download paths (`src/models.rs`) are compiled out or refuse at runtime
   unless a model path is given; `serve-openai` requires `-m`.
2. **Lossless DSpark in serve-openai.** A `--spec` server flag (with `--dspark
   PATH`, `--spec-k N`) enables DSpark; off by default. The served config sets it
   per backend through the keepalive plist. K is fixed until an M4 cost curve is
   fitted (Step 2.3). Prefix-cache rule: after any restore, the drafter is
   re-seeded from the restored token list, or its context is included in the
   snapshot, whichever A3's source search shows is exact.
3. **Turbo presets as opt-in.** `--turbo MODE` on the server sets a ceiling;
   a request may ask for a preset at or below it (an extension field in the
   request body, ignored when absent). Default `lossless`. The reqlog records
   the preset per request.
4. **Variable-loop model.** Port `load_with_passes(1..=5)`, per-pass KV and conv
   state, `mirror_pass_kv_cs_range`, `ramp` and `fast_emit` into the engine and
   the `serve-openai` decode loop. Pass count is part of the prefix-cache key: a
   checkpoint carries every allocated pass's state, and a restore restores all
   of them. The varloop model is a separate manifest entry and a separate
   keepalive configuration of the same slot (one phlegethon engine at a time).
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
  "phlegethon": { "preset": "lossless" | "ws3p" | "ws3p+l17coda" | "dyn_think",
                  "ramp": "3:4:1536" } }
```

### Existing Infrastructure Audit

| Proposed Component | Existing Module | Decision |
| --- | --- | --- |
| Speculative decode in the server | phlegethon `src/openai/engine_api.rs`, `server.rs` | Extend: add a DSpark-backed decode path behind `--spec` |
| Prefix cache with drafter state | `src/openai/prefix.rs`, `parked.rs` | Extend: snapshots and restores carry drafter and per-pass state |
| Asset acquisition | `scripts/ops/provenance/provenance.py` | Reuse: `fetch` for origin assets, `register` for self-built GGUF |
| Slot lifecycle | `scripts/ops/keepalive-mac.sh` inkling-mac slot | Extend: plist keys for `--spec`, `--turbo`, the varloop manifest id |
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
- **Risk**: Memory with the varloop model plus vision-mac.
  **Mitigation**: A5 measured; the keepalive's floor (`INKLING_MIN_FREE_GB`) is
  set from the measurement.

### Failure Modes

- DSpark acceptance collapses after a restore (A3 wrong): visible as acceptance
  rate in the reqlog; outputs stay correct because verification is exact, only
  speed drops.
- A preset is requested above the server ceiling: the request is refused with a
  400 naming the ceiling, never silently downgraded or upgraded.
- The varloop GGUF fails the gate: the keepalive logs `REFUSING`, as today.

## Implementation Plan

### Prerequisites

- [ ] A1-A5 verified in the phase that needs them
- [ ] Sam's go for each plist change and keepalive reload
- [ ] Sam's decision on adapters (Phase 6)
- [ ] Sam adds `thinkingmachines` to the `origin` tier of `allowlist.json`
  (needed by Phase 2 Step 1 and Phase 4 Step 1)

### Minimum Viable Validation

`serve-openai` with `--spec` serves the stock model on the M4 Max through the
supervisor, passes the battery 9/9, and decodes faster than the same build
without `--spec` at 32K context, with exact greedy parity between the two.

### Phase 1: Merge upstream v0.2.x into phlegethon

#### Step 1: Merge on a branch and resolve the 14 shared files
#### Step 2: Remove network fetches from the served path
#### Step 3: Parity gate against the served build; run upstream `check-spec`, `check-verify`

### Phase 2: Lossless DSpark in serve-openai

#### Step 1: Manifest `mtp.safetensors` from `thinkingmachines/Inkling-2-Mini` at a pinned commit (after the allowlist change)
#### Step 2: `--spec`, `--dspark`, `--spec-k` in serve-openai; drafter through prefix-cache restores (A3)
#### Step 3: M4 decode sweep at fixed K = 1..7 and 8K/32K/64K; fit an M4 cost curve if adaptive K helps
#### Step 4: Battery and SWE-bench gold-clean 25 with `--spec` against the RDR-017 anchors

### Phase 3: Turbo presets as opt-in

#### Step 1: `--turbo` ceiling and the request field; reqlog fields
#### Step 2: Measure each preset in the battery and SWE-bench gold-clean 25

### Phase 4: Variable-loop model

#### Step 1: Acquire and convert `TML-d24-varloop-research` (A4); manifest it
#### Step 2: Per-pass state, `mirror_pass_kv_cs_range`, `ramp`, `fast_emit`, `dyn_think` in the engine and serve-openai; prefix cache carries every pass
#### Step 3: Memory (A5) and the same measurements as Phase 2 Step 4

### Phase 5: Server-side tools in thinking (sandboxed)

#### Step 1: `sandbox-exec` profile, limits and `--allow-server-tools`
#### Step 2: Security review, then measurement

### Phase 6: Adapters

#### Step 1: `.ilora` loading with the `has_moe_lora()` fix, behind a manifest check
#### Step 2: Sam's decision: train our own (rented CUDA) or a pinned third-party tier

### Phase 7: Operational activation

#### Activation Step 1: New runtime entry, install copy, Full Disk Access grant, `expected_build`, plist keys
#### Activation Step 2: Keepalive reload on Sam's go; supervisor shakeout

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
- **Scenario**: request asks for a preset above the ceiling — **Verify**: 400 naming the ceiling
- **Scenario**: ramp 3 to 4 passes mid-thinking, then a prefix restore — **Verify**: all pass states restored; tokens match a cold run
- **Scenario**: `python_exec` tries network, writes outside temp, loops forever — **Verify**: each denied or killed, logged, generation continues
- **Scenario**: served binary started without `-m` — **Verify**: refuses; no network request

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

The Minimum Viable Validation is Phase 2 Step 4 and is in scope.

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

The RDR is large because it covers seven gaps across two upstream lines. Its
phases are independent after Phase 1: Phase 2 alone is the Minimum Viable
Validation and delivers lossless DSpark; Phases 3 to 6 each ship or stop on
their own measurement or decision. The two highest-risk parts are held behind
explicit gates rather than designed in depth here: server-side code execution
(Phase 5) behind a security review, and adapters (Phase 6) behind Sam's
decision on training spend or a provenance tier. If Phase 2's measurement shows
DSpark losing on the M4 (A2), Phases 3 to 6 are re-examined before any work on
them starts.

## Revision History

- 2026-12-02: Gate round 1 — PASSED (0 Critical, 11 Significant, 0 ship-blocker(s)); blob `feea95cae3b7`; critique `qwen-coprocessor-stack_rdr/018-gate-critique-2026-12-02-r1`.
