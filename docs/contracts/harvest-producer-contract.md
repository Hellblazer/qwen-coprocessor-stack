<!-- SPDX-License-Identifier: MIT -->
# Harvest Producer Contract: `entity` and `tier` (RDR-011)

**Status:** published · **draft for nexus sign-off** (companion to the executor's [`qwen-dispatch-operator-contract.md`](./qwen-dispatch-operator-contract.md)) · **Source RDR:** RDR-011 (accepted), building on RDR-009 (the four-kind `Artifact` union) and RDR-010 (the executor `value` slice) · **Golden fixture:** the four-kind union is pinned by [`fixtures/agent-shapes.json`](./fixtures/agent-shapes.json). An illustrative composite ledger is in [`fixtures/harvest-ledger-example.json`](./fixtures/harvest-ledger-example.json)

This is the language-neutral contract for the producer of the PUSH-channel `Artifact` kinds, `entity` and `tier`. The producer is single-actor. Its one actor is the **orchestrator**, for example **nexus** or the conexus `/accept` spine. The executor is not the actor.

This document is the mirror image of the executor contract. The executor contract says what the `qwen_dispatch` executor provides and requires. This document says what an orchestrator must do to emit `entity` and `tier`. It also says how those artifacts combine with the executor's per-leaf `patch` and `value` artifacts into one workflow-level ledger. The ledger is the list of all artifacts that a workflow produces.

Like the executor contract, this document is a spec that an adopter may conform to. It is not shared code. nexus owns its engine. This document states only the producer duties.

> **Why a separate document.** The executor and the orchestrator are different actors. The executor is strictly one-shot. It emits only its own leaf's `patch` and `value`. See Composition below. If the producer duties were folded into the executor contract, readers would think the executor produces `entity` and `tier`. The two contracts link to each other. They are not merged.

The document has two parts, as the executor contract does:

1. **Fixture-pinned.** The `Artifact` shapes. This document does not redefine them. They are the four-kind union pinned by [`agent-shapes.json`](./fixtures/agent-shapes.json). Both the TypeScript and Python conformance suites check that union on this host. This document points to that fixture. It must never change a field, and it must never add a fifth kind.
2. **Prose.** The producer duties: when to emit, accumulation, idempotency, identity encoding, failure handling, and composition. A fixture cannot pin these. They are normative for any orchestrator that produces these artifacts.

## Who the producer is

An orchestrator runs a multi-step workflow. The workflow has two kinds of steps. The first kind is a deterministic **spine**. The spine is host code. It mints beads, links, and RDRs, writes memory tiers, and edits files. The second kind is dispatchable **leaves**. Leaves are, for example, `qwen_dispatch` calls, Claude subagents, and direct MCP calls.

The side effects of the spine are the source of `entity` and `tier` artifacts. The producer's job is to report those side effects as typed `Artifact`s in the workflow's ledger.

This contract came from RDR-009's `/accept`-of-an-RDR example. In that example, the spine writes T2 status, which is a `tier` artifact. It edits the RDR frontmatter and README, which is a `patch` artifact made through the executor or git. It mints planning beads, which are `entity` artifacts. The dispatched heavy leaves return plans and audits, which are `value` artifacts.

### The shapes a producer emits (pinned, do not redefine)

These shapes come from the four-kind union ([`agent-shapes.json`](./fixtures/agent-shapes.json), `src/types.ts`):

```ts
| { kind: "entity"; type: "bead" | "link" | "rdr"; id: string; op: "created" | "updated" }
| { kind: "tier";   tier: "T1" | "T2" | "T3"; key: string }
```

`patch` and `value` belong to the executor. See the executor contract. A producer must emit exactly these shapes. There is no fifth kind. These fields must not drift. Both conformance suites check the union. A failure on one host shows that the host has drifted from the other.

## Producer duties

### P1: Emit at the side effect, not by scraping logs

A producer must emit an `entity` or `tier` artifact at the moment the side effect happens. That is the moment it mints the bead, link, or RDR, or writes the tier. The producer is host code that knows what it wrote. So it declares the artifact directly.

A producer must not rebuild artifacts by scraping a raw event or log stream after the fact. That approach loses information. RDR-009 rejected it (RF-1). The raw supervisor event log has no explicit "created" signal. It has no success confirmation. It also cuts structured output to 120 characters. Emitting at the side effect is the only reliable source.

### P2: Accumulate in order, as a log and not a set

A workflow's ledger is the concatenation of each step's `Artifact[]`, in the order the steps ran. Items keep their side-effect order. Executor leaves contribute `patch` and `value`. Spine steps contribute `entity` and `tier`. The ledger is a log, not a set. The same logical target may appear more than once. For example, a bead may be created and then updated. A tier key may be written twice.

This matches the consuming seam. The reference consumer in this repo is `acceptHarvester` (`src/dispatch.ts`). It copies `RunContext.emitted` verbatim and unfiltered (`[...run.emitted]`). It does no deduplication and no reordering. Then it appends the leaf's parsed `finalMessage` as one `value`, when the message parses to a value. A producer that deduplicates or reorders would not match this seam.

### P3: On retry, re-emit with the true op

If a step runs again on retry or resume, the producer emits again with the true `op`. If the entity already exists when the step re-runs, the producer emits `op: "updated"`, not a second `"created"`. The ledger stays a log, so the re-emission shows as one more entry. A consumer that needs set semantics deduplicates for itself (see the consumer rules). The producer never deduplicates (P2).

### P4: Identity encoding (normative)

`entity.id` and `tier.key` are `string`. The `string` shape holds every real identifier. A producer must still form these values by the conventions below. Then two independent producers emit the same id for the same target. The conventions were checked against the live nexus and conexus identifier surface (RDR-011 research `RDR-011-research-01-identifier-mapping`).

#### `entity.id`

| `entity.type` | identity source | `id` form | example |
|---|---|---|---|
| `bead` | bead id (including dotted children) | the bead id, verbatim | `qwen-coprocessor-stack-nh9.1` |
| `rdr` | RDR id | `RDR-NNN`, verbatim | `RDR-011` |
| `link` | a catalog **edge**, not a node | composite edge key (below) | `1.9.80\|implements\|1.9.14` |

A catalog link is an edge. It is identified by `(from_tumbler, link_type, to_tumbler)`, plus optional `from_span` and `to_span`. An edge has no single node id. So `entity{type:"link"}.id` must be a composite-encoded edge key:

- With no spans: `"<from>|<type>|<to>"`.
- With spans: `"<from>|<type>|<to>|<from_span>|<to_span>"`. The order is fixed at five fields. An absent span is written as an empty string. So a link with only `to_span` encodes as `"<from>|<type>|<to>||<to_span>"`. Note the doubled `|`.
- The delimiter is the pipe character `|`. A producer must treat `|` as forbidden inside a tumbler or a link type. Current nexus tumblers and link types do not use it. This is a stated constraint, not an assumption. If a future identifier could contain `|`, a new RDR must revise this encoding before that identifier is emitted.

Spans are part of identity. Two links can share `(from, type, to)` and differ only by span. Dropping the span suffix would make them collide. A producer must use the five-field form whenever either span is present.

#### `tier.key`

The `tier` field already names the tier. So `key` need only be unique within its tier.

| `tier` | identity source | `key` form | example |
|---|---|---|---|
| `T1` | scratch `entry_id` | the entry id, verbatim | `00581262` |
| `T2` | memory `(project, title)` | `"<project>/<title>"` | `qwen-coprocessor-stack_rdr/RDR-011` |
| `T3` | store `(collection, doc_id)` | `"<collection>/<doc_id>"` | `knowledge/4f1c…` |

The delimiter is `/`. A producer must treat `/` as forbidden in a T2 `project` or `title`, and in a T3 `collection`. None of these uses `/` today. This is a stated constraint. A T1 `entry_id` is a single opaque token, so it needs no delimiter.

> The `tier` example in [`agent-shapes.json`](./fixtures/agent-shapes.json) (`{tier:"T2", key:"RDR-009"}`) came before this convention. It is an illustrative literal of the shape only. The normative `key` convention is the table above. The composite ledger fixture follows the convention.

### P5: `entity.op` and the tier upsert differ on purpose

`entity` carries `op: "created" | "updated"`, because create and update have different meaning to a consumer. A new bead and a status change are different events. `tier` carries no `op`. A tier write is an upsert. This difference is deliberate. See C-2 for how a consumer reads it.

## Consumer rules

These rules apply to the consumer, which is the orchestrator when it applies or reads a ledger. They are here because a producer's emissions only make sense together with them.

- **C-1: deduplication is the consumer's job.** The ledger is a log (P2). So a consumer that needs set semantics deduplicates on `(kind, type, id)` for `entity`, and on `(kind, tier, key)` for `tier`. A producer never deduplicates. When the same `(kind, type, id)` entity appears more than once with different `op` values, as in the retry pattern of P3 (`op:"created"`, then later `op:"updated"`), a consumer that keeps the last occurrence follows C-2's latest-wins rule. The later `op` reflects the entity's later state.
- **C-2: tier upsert, latest wins.** When a consumer applies a ledger, it treats `(tier, key)` as an upsert key. A later entry in log order overwrites an earlier one. This is a consumer reading of the append log. It does not allow a producer to emit only the latest write. Doing that would be a lossy-ledger bug (P2). Both rules hold together. The producer emits every write. The consumer keeps the latest one.
- **C-3: partial execution is expected.** The ledger is best effort and append only (see F1). A consumer must handle a ledger that shows partial execution. One example is an `entity{op:"created"}` with no later `tier` write, because the run failed in between.
- **C-4: link endpoints may be missing.** See F2. A consumer that applies an `entity{type:"link"}` must handle a missing endpoint. The catalog `link` call raises an error on a missing endpoint by default.

## Failure and ordering rules

### F1: Best effort, append only, no retraction

The ledger is best effort and append only. An emitted artifact is not retracted when a later step fails. The side effect has already happened, and it cannot be undone. P1 forbids rolling back the emit. Rolling back the record would not undo the bead that was created.

For example, the spine mints a bead and emits `entity{op:"created"}`. Then it fails before it writes T2. The `entity` stays in the ledger, and no `tier` artifact appears. Only this rule fits P1 and side effects that cannot be reversed. A retry or resume re-runs the failed step. It re-emits under P3, with the true `op`.

### F2: Link endpoints may dangle

An emitted `entity{type:"link"}` does not, by itself, guarantee that both endpoints exist as catalog entries. A producer should emit a link artifact only after both endpoints exist. If that cannot be guaranteed, the consumer must handle a dangling endpoint. It can defer the link until the endpoints exist. It can create the endpoints first. Or it can accept the link through the catalog's `allow_dangling` path. The nexus `catalog_link` tool raises an error on a missing endpoint by default. A producer must not assume that the consumer will succeed silently.

### F3: Ordering under parallel steps

P2's side-effect order is a total order only when steps run in series. If an orchestrator runs DAG branches in parallel, the order within each branch is kept. The interleaving across branches in the merged ledger is implementation-defined. A consumer that depends on order across branches relies on behavior the contract does not define. For the `/accept` spine, execution is serial. This clause governs any parallel `plan_run` adopter.

## Composition with the executor

The executor (`qwen_dispatch`) emits only `patch` and `value`, and only for its one leaf. The `patch` comes from the git-diff harvester. The `value` comes from the RDR-010 value harvester. The orchestrator owns the `entity` and `tier` emissions and the ledger across steps.

> **The executor does not produce `entity` or `tier`, and it never will.** This follows from the one-shot rule. One `qwen_dispatch` call returns one leaf's artifacts. It cannot collect the host-side emissions that `entity` and `tier` stand for. Those emissions happen across calls (RDR-010 RF-3). An adopter must not wait for an executor feature that will never ship. The `acceptHarvester` seam reads `RunContext.emitted`. But `runContextFor` keeps `emitted` as `[]`, and no dispatcher injects that harvester. So the `emitted` channel is for the orchestrator to fill. The executor never fills it.

### Promoting a value to an entity is orchestrator work

A leaf may cause a side effect itself. For example, it may call `bd` or `memory_put`. It then reports that effect in its structured `finalMessage`. The executor surfaces the message as a `{kind:"value"}` artifact (RDR-010). An orchestrator may read that `value` and promote it into an `entity` or `tier` artifact in its own code. For example, it may record the bead the leaf created.

That promotion is orchestrator behavior. The executor does not produce `entity` or `tier` in this case either. So `entity` and `tier` always enter the ledger through orchestrator code. That code is either the deterministic spine or the promotion of a leaf's `value`.

## Conformance: what is tested and what is prose

- **Shapes.** [`agent-shapes.json`](./fixtures/agent-shapes.json) pins the four-kind union, with one canonical literal for each kind. `tests/contract-conformance.test.ts` (TypeScript) and the Python conformance suite check it. This document adds no new pinned shape. It reuses the union.
- **Producer duties (P1 to P5, C-1 to C-4, F1 to F3).** These are prose and are normative. A fixture cannot pin them. They have the same status as the one-shot prose in the executor contract. They are normative for any conforming producer.
- **Illustrative ledger.** [`fixtures/harvest-ledger-example.json`](./fixtures/harvest-ledger-example.json) is a sample composite ledger. It emits all four kinds and follows the P4 identity conventions. It is a worked example. A small test checks it against the four-kind union. It does not enforce the producer duties.

## Linked nexus proposal: the engine side

The executor-side operator interface and registration steps are in [`nexus-dispatch-operator-proposal.md`](../history/nexus-dispatch-operator-proposal.md). They were filed as [Hellblazer/nexus#1174](https://github.com/Hellblazer/nexus/issues/1174). This producer contract is the orchestrator-side companion to that proposal. It says what nexus, as the orchestrator, must emit to fill the PUSH channel. Adoption is up to nexus. Publishing this contract commits the executor to nothing. The contract is design only, and it adds no executor surface.
