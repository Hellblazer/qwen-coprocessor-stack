<!-- SPDX-License-Identifier: MIT -->
# Agent Dispatch Contract (RDR-007 §4)

**Status:** published · **Source RDR:** RDR-007 (accepted) · **Golden fixtures:** [`docs/contracts/fixtures/`](./fixtures/)

This is the language-neutral contract for the unified agent-dispatch spine. It fixes two things. The first is the shapes that cross the dispatch boundary. The second is the pure decision rules that every host must compute in the same way. Normative means a rule that every conforming host must follow.

The contract is normative for the two in-repo routers. An external adopter may use it as a reference. The nexus `pick_dispatcher_for` is one example, and it is out of scope for RDR-007. Adoption means passing the same golden fixtures. It does not mean sharing code.

The two conforming hosts today:

| Host | Language | Location |
|------|----------|----------|
| MCP supervisor | TypeScript | `mcp-bridges/qwen-agent-server/src/{types,dispatch,backends}.ts` |
| Coding-eval spine | Python | `scripts/coding-eval/run_arm.py` |

## RF-1: what is shared, and what stays local

The contract covers pure logic and shapes only. Side effects stay local to each host. These effects are deliberately outside the contract:

- the `git diff` patch extraction (against the instance `base_commit`, source-only)
- the process-group wall-clock kill
- the prediction file write

Centralizing these effects was the rejected alternative. RF-1 keeps each host in charge of its own effects. So a golden fixture never encodes an effect. A fixture holds only an `(input → expected)` pair for a pure rule, or the key set of a shape.

## Shapes that cross the boundary

The shapes are JSON, and they are language neutral. Field names are the wire keys in camelCase. Every host uses the same names, so a fixture is byte-identical across hosts. TypeScript writes these shapes as `interface`s. Python writes them as `TypedDict`s. At runtime both are the same JSON object.

### `AgentOutcome`

A closed set of strings: `"completed"`, `"timeout"`, `"turn_limit"`, and `"error"`. The host's wall-clock runner owns `timeout`. The other three come from the classify-outcome rule below.

### `AgentTask`

One unit of agentic work handed to a provider.

| key | type | meaning |
|-----|------|---------|
| `prompt` | string | the task statement |
| `worktree` | string | absolute path to the isolated tree the agent edits. This is also the host's `extractPatch` target. |
| `maxTurns` | int | turn budget. When `turns >= maxTurns`, the outcome is `turn_limit`. |
| `minTokens` | int | per-turn output-token floor (the floor that keeps reasoning from being cleared) |
| `timeout` | int | wall-clock cutoff in **milliseconds** |

> **Unit note.** `timeout` is in milliseconds in the contract. A host whose native runner uses another unit converts the value locally. The Python host's `run_with_timeout` takes seconds. So `build_agent_task` emits `seconds * 1000`, and the conversion back is local to that host. This is an RF-1 effect, not a contract concern.

### `AgentResult`

The result of one one-shot agentic run.

| key | type | meaning |
|-----|------|---------|
| `artifacts` | `Artifact[]` | the run's typed output (RDR-009). A coding run has one `{kind: "patch", diff, base}` item. Its `diff` is the source-only diff from the host's `extractPatch`. It is never the agent's self-reported patch. |
| `turns` | int | the number of turns the agent used |
| `outcome` | `AgentOutcome` | see above |
| `cost` | number | USD. `0` for a free local backend. |

Host-internal fields are not part of the contract. The Python `RunResult` also carries these fields:

- `instance_id` and `arm`, which give the run's identity
- `test_edit_contamination`, a host-internal contamination flag
- `duration_seconds` and `returncode`
- a `telemetry` bag

The boundary lifts `turns` and `cost` out of telemetry. Arm A reports `telemetry.turns`. Arms B and C report `telemetry.num_turns`. For cost, the metered Arm C uses `total_cost_usd`. The free local qwen arms use `cost_usd`, or nothing at all. The projection normalizes these values. See `run_result_to_agent_result`.

## Pure rules, and which hosts implement them

Not every pure rule exists on both hosts. The dispatch boundary is asymmetric. The TypeScript host routes dispatch calls: it picks a provider. It receives a prompt. The Python eval host renders the shared prompt. It does not route backends. Making the TypeScript host render prompts, or making the Python host route backends, would invent logic that does not exist. That would also break RF-1 scope. So each surface states its own conformance scope.

| Surface | Rule | TS impl | Python impl | Golden fixture | Conformance hosts |
|---------|------|---------|-------------|----------------|-------------------|
| **classify-outcome** | `rc≠0` (or null) → `error`. Else `turns≥max` → `turn_limit`. Else `completed`. | `classifyOutcome` | `classify_outcome` | `classify-outcome.json` | **TS + Python** |
| **shapes** | `AgentTask` and `AgentResult` key sets, and `AgentOutcome` values | interfaces | TypedDicts | `agent-shapes.json` | **TS + Python** |
| **prompt-render** | the shared task-prompt template render | none | `build_prompt` | `prompt-render.json` | **Python** (normative if adopted) |
| **task-classification** | precedence: `json_schema` → `schemaSynth`. `opts` → `agenticLoop`. Modality `embedding` or `rerank`. Else `chat`. | `classifyTask` | none | `task-classification.json` | **TS** (normative if adopted) |

> **`gold_test_globs` is left out of this table on purpose.** RDR-007 §RF-1 lists it beside `classify_outcome` and `build_prompt` as Python pure logic. It computes test-file pathspecs from a gold `test_patch`. Only the Python eval spine sees a gold patch. The TypeScript dispatch host has no gold-patch concept. So `gold_test_globs` is internal to the Python eval. It is not a cross-host contract surface.

The classify-outcome rule is a verbatim port across the two hosts. It is the rule most likely to drift silently between the two languages. Its golden fixture is the drift check for RDR-007 Consequence Negative-1. If one host changes the rule without the other, the shared fixture fails on that host. The stacked-review gate exists to enforce this.

> **Reconciliation (RDR-007, slice S2).** An earlier version assumed that all three pure surfaces were cross-host. They are not. `prompt-render` is Python only. `task-classification` is TypeScript only. Their fixtures live in the shared directory. They are normative if adopted: a second host that implements one of these surfaces must match its fixture. Today each fixture is checked only on the host that implements it.

## Golden fixtures: how hosts check the rules

All fixtures are in [`docs/contracts/fixtures/`](./fixtures/). Each fixture carries a `$schema_note` that states its scope. Both hosts find this directory by a path relative to the repository root. Both hosts check the cases:

- TypeScript: `mcp-bridges/qwen-agent-server/tests/contract-conformance.test.ts` (vitest)
- Python: `scripts/coding-eval/tests/test_contract_conformance.py` (pytest)

In a fixture input, `null` means the signal was not supplied. In TypeScript that is `undefined`, or the key is omitted. In Python it is `None`.

To extend the contract, add a case to a cross-host fixture. Both host suites then pick up the new case automatically.
