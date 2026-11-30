<!-- SPDX-License-Identifier: MIT -->
# Post-mortem: RDR-017 — Inkling 2 Mini on erisinky, as a backend and with .ikv reuse

**Closed:** 2026-11-30 · **Reason:** partial · **Type:** Design ·
**Epic:** `qwen-coprocessor-stack-gj36` · **Phases:** P0-P3 closed 2026-11-29; P4 stopped at the design 2026-11-30

RDR-017 had four problems to solve. Three are delivered: Inkling 2 Mini (a model
served by the `erisinky` engine, a Rust and Metal runtime) answers OpenAI-style
requests, the runtime is admitted under RDR-016 as a reproducible source build, and the
Mac keepalive (the script that starts and watches the Mac's model servers) has a slot
for it. The fourth, reusing `.ikv` files (precomputed attention state for a block of
text, so the engine need not read that text again) on our request path, is not
delivered. It stopped at the design because the one measurement we could afford offline
said the gain was close to zero. That measurement used mini-swe-agent traffic (mini-swe-agent is the agent harness behind our SWE-bench runs; SWE-bench is a set of real GitHub bug-fix tasks). We did not
measure qwen-code traffic at the content level, so the question is not settled.

The slot ships off and is not pooled (never picked by automatic routing, only by name).

## What shipped

Speed on the M4 Max, from bead `ijzg`: decode (generating tokens) 79-80 tok/s (tokens
per second) at 2.4K tokens of context and 53.7 at 28.5K, for Q4_K_M on erisinky, against
20 tok/s for UD-Q8_K_XL with a draft model on llama.cpp (bead `gajx`). They differ in
runtime and in quantization.

- **P0** (`gj36.1`, `z7dk`): `rust-toolchain.toml` pinned to 1.95.0; three real qwen-code
  request logs captured and classified (22 requests, 0 side requests, 0 prefix breaks).
  The runs were too short to say anything about compression or forked agents.
- **P1** (`gj36.2`, closed on erisinky `132edf5`, merged as erisinky PR #6): `inkling
  serve-openai`. Gates: G1a template parity 126/126 request mode and 24/24 renderer-direct;
  G1b server equals CLI, and 61/61 argmax (does the top token match?) at worst KL 0.002639
  (KL: distance between the engine's next-token probabilities and llama.cpp's) on decode,
  25/25 at worst KL 0.005547 after prefill (prefill: the pass that reads the prompt before
  generation starts); G1c prefix reuse 64/64, KL 0, with a failing control; G1d four
  qwen-code tasks end to end, 25 requests, no parse failures.
- **P2** (`gj36.3`): items 2-4. Provenance changes in this repo (PRs #171-#177,
  #179-#181; the manifest entry is #181; example config #183) and parked contexts in
  erisinky (PR #7). G2a reproducible build met on the laptop (two clean builds, same sha256),
  G2b refusal met, G2d supervisor met with no supervisor change, G2e interleaving met on
  main-loop requests, G2f coexistence recorded. G2c falsified; see D2. G2b, G2d (on
  `234938483af0`) and G2e ran on earlier builds and were not re-run on the served
  `9792189fa312`; G2e's swap plan changed when the pinned head arrived (a second
  session's first request now prefills from the pinned head, not in full).
- **P3** (`gj36.4`): battery on build `erisinky@9792189fa312`. Arm A (effort 0.9) 9/9 at
  53.1 s median; arm B (effort 0.1, the counting arm) 9/9 at 31.57 s against the 134 s
  baseline (a different runtime, prefix cache and effort, so the comparison is loose). G3a, G3b met; G3c triggered the SWE-bench rerun: 15/25 resolved, the same count as
  `gajx`, in 3.36 h against 16.2 h. One run per arm and four things changed at once, so
  the difference is not attributable.
- **P4** (`gj36.5`, `gj36.5.1`): stopped at the design; nothing built.

### Follow-ups after P3 (RDR list, 2026-11-30)

erisinky PRs: `jktv` #10 (command-buffer abort tests), `h75z` #11 (empty-name fixtures),
`4mrc` #12 and #23 (`binv` usability; persona refused off the M5 fp16 path), `v1fg` #18, #19,
#21 (`top_k 0`, sampler, health), `qa5c` #14 (malformed tool-call counter), `pyt4` #15
(swap-arm control), `51cj` #16 (chunked weight buffers), `2k83` #17 (weak and strong parked
contexts), `ri8y` #20 (cancellable prefill), `rdm2` #22 (upstream PR #3, pair-layout
prefill), `gj36` #24 (chat-template guard). This repo: `3nje` #195 (bounded reads in
provenance), `mnz4` #196 (coder-mac and inkling-mac mutual exclusion), `gj36` #199
(keepalive first-open fail-fast; merged, live only after a keepalive reload Sam approves). Not ported: upstream PR #4, because the M4 Max does not
show the bug it fixes.

The served build predates all of these. erisinky main (`270ac8b`) is ahead of the manifested
`erisinky@9792189fa312`, and nothing from the list is in a manifested binary. A new build
would ship the PR #22 pair path, which misses the single-prompt G1b bound (D6).

## Scope cross-walk

| RDR item | Outcome | Beads and PRs |
|---|---|---|
| Problem 1 / item 1: OpenAI endpoint in the fork | Delivered | `gj36.2` (children `gj36.2.x`); erisinky #6 |
| Problem 2 / item 2: source-build provenance | Delivered, served build reproduced on one host only (D1) | `gj36.3.10` (G2a); this repo #171-#181 |
| Problem 3 / item 3: keepalive slot `inkling-mac` | Delivered; off, `pin_only`, not pooled (D4) | `gj36.3`; #183, #196 (`mnz4`), #199 |
| Item 4: parked contexts (in scope, not a Problem bullet) | Delivered | erisinky #7, #8, #17, #20 |
| Item 5: battery and SWE-bench measurement | Delivered | `gj36.4` (children `gj36.4.x`); `gj36.4.7` gates |
| Phase 0: fork prep and request capture | Delivered | `gj36.1`, `z7dk` |
| Problem 4 / item 6: `.ikv` segment reuse (P4) | Stopped at the design; not built, `Hellblazer/inkling-ikv` not on the allowlist, G4a-G4e not run | `gj36.5`, `gj36.5.1` (Exp 0) |

The P4 deferral predates acceptance (gate round 1, finding S7, Sam, 2026-11-28), and the
close critique found no silent scope reduction. The RDR kept Problem bullet 4 and
annotated it "not solved" instead of deleting it.

## What diverged

Each item gives what we expected, what happened, and a drift classification.

**D1. Laptop only; hellmini dropped.** *Missing cross-cutting concern.*
Expected: a reproducible build checked across two hosts, the laptop and hellmini (a Mac
that also runs CI), which meant updating hellmini's toolchain. Happened: hellmini is a shared CI host,
installs on it need approval through the CI scheduler (labrun), and Sam decided on 2026-11-28 that Inkling
runs on the laptop alone. G2a became two clean builds on the laptop. The cross-host match
(sha 8a0cdf44) exists, but for an earlier build. The served `aacedf738229` is reproduced
on one host and one toolchain. Next time: ask first whether the check needs a host we do not
own.

**D2. G2c falsified by macOS TCC, and recorded as met.** *Missing Day 2 operation, with a
missing failure mode.* TCC is macOS's per-program permission system; Full Disk Access
(FDA) is the grant that lets a program read an external volume. Expected: Full Disk Access on `/bin/bash` covers the
engine it starts. Happened: each new install path, `runtimes/erisinky-<binsha12>/inkling`,
hung silently at its first spawn under launchd (macOS's service manager, which runs the keepalive) until someone granted access: 47 minutes
on 2026-11-29, about 20 minutes for the P3 binary. There was no error and no log line. We did not separate
whether the grant attaches to the path, the binary hash or the keepalive job. The hang also
stalled vision-mac (the Mac's vision model server, started by the same keepalive), which reads the same volume, for as long as it lasted (it
recovered 42 s after the engine stopped). Bead `gj36.3.14` was closed "PASS" because a later
clean reload served in 35 s, though the gate's own falsifier (a silent hang) had fired; the
close critique caught it (S1, S6) and the RDR now says falsified. The fix is PR #199 (merged, but live only after a keepalive reload Sam approves): the
keepalive kills an engine that has not opened the model file within 90 s, alerts naming the
binary to grant, and refuses that path for an hour. Its checks are offline; a real TCC block was
not exercised. Next time: any new unsigned binary on this Mac needs a grant before its first
spawn, and a gate that "passes on retry" has not passed.

**D3. `free_gb` could not see swap pressure.** *Unvalidated assumption.* Expected: the
keepalive's free-memory backstop would defer a spawn when memory ran short. Happened (G2f,
`gj36.3.17`): with coder-mac loaded beside inkling, `free_gb` read 49 while swap stood at
24.3 of 25.6 GB, because mapped model weights count as reclaimable. The backstop only fired
when we raised the floor to 200. The answer was a hard mutual exclusion between the two
slots (`mnz4`, PR #196; live since Sam's reload on 2026-11-30). Next time: test a
safeguard under the load it exists for before relying on it.

**D4. Pooling rule met, slot not pooled.** *Deferred critical constraint.* Decision 6
said pool at 9/9 within 1.5x of Coder-Next MLX's median (about 47 s) and "decide
coexistence with coder-mac at that point". Arm B measured 31.57 s, so the rule's numbers
were met. Sam chose not to pool on 2026-11-29 ("keep it off, close 4.7") and gave the reason on
2026-11-30: coexistence with coder-mac. That constraint was named but left to the end, and
D3 shows it was the real one. `inkling-mac` stays `pin_only` and off; `INKLING_EFFORT` is back
at 0.9. Arm B's 0.1 was used for the gates only.

**D5. P4 stopped by Exp 0.** *Unvalidated assumption.* Expected: agents re-read files, so a
content-addressed cache would hit often. Exp 0 (`gj36.5.1`, offline on the P3 SWE-bench
trajectories and the `gajx` ones) tested that against a stop rule written beforehand. Define
h as the share of segment prefill seconds a whole-message key could reuse, and s as the
segments' share of all prefill seconds. The bar was h*s*0.975 of at least 0.30. The result
was 0.0021 (erisinky V25) and 0.0049 (`gajx`); no repair cost reaches the bar. The cause is
that mini-swe-agent's history only grows, so earlier tool results already sit in the live
prefix the engine keeps. All three hits were a repeated `git diff` inside one task. What
this does and does not show: the stop rests on mini-swe-agent. A token-count guess on the
battery's qwen-code dispatches (h about 0.66) was judged invalid, because the battery logs no
message content and its fixtures are small. Several spawns reading the same tree, the one
case that could give a high h, were not measured. Next time: the request log should hold
content hashes from the start. Our own evidence for a re-read rate was a different client's.

**D6. The G1b bound was reinterpreted twice.** *Unvalidated assumption.* The 0.0026 decode
bound was copied from upstream's published worst KL, which has two significant figures and
was measured on an M5 Pro. The M4 Max measured 0.002639. Sam ruled on 2026-11-29 that the
bound reads as below 0.00265 (Decision 12). Then the port of upstream PR #3 (pair-layout fast
prefill on M4, `rdm2`) scored worst KL 0.011567 against the 0.0069 prefill bound on
`g1b-long`; a debugger found no kernel defect and read it as a draw between two f16
implementations. Sam decided on 2026-11-30 to judge the port by a rule fixed before any run:
on every one of five prompts the pair path's argmax agreement is at least the fallback's, and
its summed KL is at most the fallback's. It passed (0.387 against 0.488) and prefill is 23% faster
at 2.4K and 40-45% faster at 28.5K. Both rulings are recorded and the criteria were changed
after a measurement, by Sam, in the open. But the single-prompt bound is still missed, and
the pair path is judged only by the relative rule; any future manifest entry for a build with
PR #22 must say so. Next time: take a bound from a measurement on our own chip and prompt, and
state its precision.

**D7. Persona LoRA silently absent from the fallback prefill.** *Missing failure mode.*
Persona adapters (LoRA, small add-on weight deltas) were applied by decode but not by the
M4 fallback prefill. This was a pre-existing bug that nothing in our gates reached; it surfaced
late, in follow-up PR #23 (`4mrc` item 5), after the pair path had made the fallback a separate arm to test.
PR #23 refuses personas off the M5 fp16 prefill instead of implementing four new LoRA sites with no
adapters to validate against. Personas therefore do not run on the M4.

**D8. Chat-template binding was unenforced until PR #24.** *Missing failure mode.* The
renderer hardcodes the GGUF's own chat template (T). The RDR said G1a must be rerun on any
GGUF change, but nothing checked it: the keepalive checks the GGUF's size only. The close
critique caught it (S5). Since erisinky PR #24 (`270ac8b`), `serve-openai` refuses a GGUF
whose template sha256 is not the pinned `53a9035f...`, before binding the port. `run` and
`chat` are not guarded; they never read the template.

**D9. Closing gate records did not count for nine beads.** *Missing Day 2 operation.* When
the three phase rollups ran (2026-11-30), nine beads (gj36.2.8, .2.17, .3.3, .3.5, .3.6,
.3.8, .3.9, .4.3, .4.6) did have gate records, but the rollup read them as open. Their newest
record was partial or not-justified (`.2.17` and `.4.6` had one partial critique; `.3.3`, `.3.5`,
`.3.6`, `.3.8` and `.4.3` ended partial or not-justified), or the closing confirmation was
tagged to another bead (the confirm for `.2.8` carried only `bead:gj36.2.7`), or it sorted
older than a round-numbered critique (`.3.9`: a title without `-rN` sorts as round 0). Each was
re-checked and all came back justified (`.4.6` after its battery RESULT record was written).
Records are now archived with pointers `gate-records-rdr-017-phase-{1,2,3}`. Next time: after
fixing review findings, write a justified confirmation; tag a confirmation with every bead it
closes; give every record a round number; run the rollup at each phase close, not at the
RDR's.

**D10. Fork hygiene and tests.** *Missing cross-cutting concern.* Four critiques of our
fork commits (2026-11-30) found review-round commits and back-merges on the forks' `main`, two
commits with the wrong message from a shared message file, SPDX headers on files where upstream
has none, local paths in a fixtures README, and in `inkling-ikv` 18 of 46 new tests that only
check source text (they break on formatting, not behaviour) where the critique's root cause is `From<String> for
StitchErr` (deleting it would turn those pins into compile errors). No conventions for the forks were set before the
work. The cleanup is epic `qwen-coprocessor-stack-q40r` (waves A, B, C; `q40r.3` replaces the
18 tests with failure-injection tests), and the going-forward rules are squash-merge with the
reviewed body, a per-worktree commit-message file, no back-merges, no rewriting of published
main.

### Classification summary

| Category | Count | Items | Preventable? |
|---|---|---|---|
| Unvalidated assumption | 3 | D3, D5, D6 | Yes, spike (D3, D6); D5 needed content-level logs |
| Missing failure mode | 2 (plus D2) | D7, D8 | D8 yes; D7 was a pre-existing bug |
| Missing Day 2 operation | 2 | D2, D9 | Yes: D2 by one watched spawn of a fresh binary under launchd; D9 by a rollup at each phase close |
| Missing cross-cutting concern | 2 | D1, D10 | Yes, ask early |
| Deferred critical constraint | 1 | D4 | Yes, decide at the gate |

## What went well

- Gates falsified things instead of being bent: G2c, G2f and Exp 0 each said no, and each
  no was recorded with its number.
- Exp 0 ran offline, before any `.ikv` code or allowlist entry, so the stop
  cost no build.
- Parity gates came with controls that must fail (a changed reference, restore disabled,
  tampered binary), so a pass meant something.
- The provenance path reused RDR-016, and the supervisor needed no change (G2d).
- Sam's rulings are on the record with his words and dates, including the two that changed
  a bound.

## What to check first next time

- Does the evidence come from the client we will serve? Exp 0 used mini-swe-agent; the
  serving target is qwen-code. Log content hashes in `serve-openai`'s request log before
  deciding the question again, and measure several spawns over one tree, the only case that
  could give a high h.
- Is the safeguard exercised under the load it guards (D3), and is the new binary's first
  spawn done under launchd and watched (D2)?
- Is each gate bound measured on our chip and prompt, with stated precision (D6)?

## Loose ends

- `q40r` and children: fork cleanup, open.
- PR #199 (first-open fail-fast) is merged but not live: it needs a keepalive reload Sam approves. `mnz4` is already live.
- A new manifested build is a future decision; nothing from the follow-up list is served.
- `Hellblazer/inkling-ikv` is kept as a fork and is not allowlisted.
- Sparse `Kv256kPool` and `.ikv` as a dispatch `agentKind` stay out of scope.
