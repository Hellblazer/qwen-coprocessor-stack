<!-- SPDX-License-Identifier: MIT -->
# qwen_dispatch Operator Contract (RDR-008)

**Status:** published. **v4 is pending nexus sign-off.** The versions so far:

- v2 added the `worktree` or `repo` selector (exactly one of them) and the `invalid_worktree_spec` error.
- v3 (RDR-009) changed the response from `{patch}` to `{artifacts: Artifact[]}`.
- v4 (RDR-010) adds the optional `harvest` request field. The field is additive. The response shape does not change. See [#1174](https://github.com/Hellblazer/nexus/issues/1174).

**Source RDR:** RDR-008, RDR-009, RDR-010 (accepted). **Golden fixture:** [`fixtures/qwen-dispatch-shapes.json`](./fixtures/qwen-dispatch-shapes.json)

This is the language-neutral contract for `qwen_dispatch`. `qwen_dispatch` is the agentic-dispatch operator. The supervisor (the qwen-agent-server process) exposes it for an external engine, for example **nexus**, to call. A dispatch is one agentic run on a repo that `qwen_dispatch` starts. The executor is the part of the supervisor that runs a dispatch.

This contract follows the same pattern as RDR-007's [agent-dispatch contract](./agent-dispatch-contract.md). It is a spec that an adopter may conform to. It is not shared code. nexus owns its engine. This document says only what the executor provides and what it requires.

The document has two parts:

1. **Fixture-pinned.** The request, response, and error shapes. They are pinned by [`qwen-dispatch-shapes.json`](./fixtures/qwen-dispatch-shapes.json). The test `mcp-bridges/qwen-agent-server/tests/contract-conformance.test.ts` checks them on this host. That test enforces RDR-008 §Approach item 3.
2. **Prose.** The continuation requirements and the one-shot rules that an engine needs. A fixture cannot pin these. They are normative for any engine that integrates this executor. Normative means the rule must be followed.

## What the operator does

`qwen_dispatch` runs one bounded agentic coding task to completion. The task runs in a worktree that the caller supplies. The operator returns an `AgentResult`. It is the `dispatch()` contract of RDR-007 §4, moved to the MCP tool boundary.

### Request fields: what the caller sends

| key | type | required | meaning |
|-----|------|----------|---------|
| `prompt` | string | yes | the task statement for the agent |
| `base_commit` | string | yes | the base commit that the patch is diffed against. Never `HEAD`. |
| `worktree` | string (absolute path) | one of `worktree` or `repo` | the worktree the agent edits and that `extractPatch` diffs. The caller supplies it. |
| `repo` | string | one of `worktree` or `repo` | `owner/name`. Selects the executor-managed worktree strategy. |
| `repo_url` | string | no | clone source override for `repo` mode (a local path, or a non-GitHub source) |
| `max_turns` | int | no | turn budget (default 50) |
| `min_tokens` | int | no | per-turn output-token floor (default 16384) |
| `timeout_ms` | int | no | wall-clock cutoff in **milliseconds** (default 1800000) |
| `provider_id` | string | no | pins a declared agent-cli provider by id. It overrides `agent_kind`. |
| `agent_kind` | string | no | the dispatcher family to select (default `"qwen-local"`) |
| `harvest` | `"patch"` \| `"value"` \| `"both"` | no | what to harvest (RDR-010, default `"patch"`). `"value"` returns the leaf's structured `finalMessage` as a `{kind:"value"}` artifact. This is for non-code leaves. `"both"` returns the git diff and the value. The default keeps coding runs byte-identical. |
| `write_authority` | boolean | no | whether the agent may write in its worktree. Default `true`. `false` makes the run read-only. |

> **Supply exactly one worktree spec.** Use `worktree` or `repo`, never both and never neither. `worktree` means the caller supplies the worktree, and the caller owns its lifecycle. `repo` means the executor manages the worktree. This is the `materialize.py` port. It creates a shared bare mirror and a per-instance detached worktree at `base_commit`. It removes that worktree after the run. Supplying neither, or both, returns `invalid_worktree_spec`.

> **`base_commit` is explicit at this boundary by design.** RDR-007's in-process `ExtractPatch` closure captured the base. A closure cannot cross the MCP boundary. So the base is a required tool input. It is passed to `ExtractPatch(worktree, baseCommit)`. The diff always runs against `base_commit`, never against `HEAD`. If the agent commits its edits, a diff against `HEAD` is empty, and the run scores a silent zero. `base_commit` is not carried on `AgentTask`. RDR-007's `agent-shapes.json` pins that shape, and the shape is unchanged.

### Response: what the caller gets back

A `qwen_dispatch` run is one agentic run. Its result is an `AgentResult` ([agent-shapes.json](./fixtures/agent-shapes.json)). The result has four fields: `{artifacts, turns, outcome, cost}`.

> **RDR-009 wire change.** The single field `patch: string` is replaced by `artifacts: Artifact[]`. This is a typed harvest envelope. The `Artifact` union has exactly four kinds: `patch`, `value`, `entity`, and `tier`. A `qwen_dispatch` coding run emits one `{kind:"patch", diff, base}` artifact. The git-diff harvester produces it. This shape is not wire compatible with the old `{patch}` shape. An engine that reads `$stepN.patch` must move to `$stepN.artifacts`, using the filter `[?kind=='patch']`. The migration ships with this spec. There is no transition shape.

| field | meaning |
|-------|---------|
| `artifacts` | The run's typed work product. A coding run has one `{kind:"patch", diff, base}` item. `diff` is the source-only diff, with test paths removed. Contamination is a host-internal flag. It is not an artifact field (RDR-007 P4b). `base` is the commit that the diff was taken against. The push-channel kinds (`value`, `entity`, `tier`) come from other harvesters. The `/accept` path produces them (RDR-009 Phase 2). A `qwen_dispatch` leaf does not emit `entity` or `tier`. `value` is the one push-channel kind that the executor can emit. It is a leaf's `finalMessage` (RDR-010). `entity` and `tier` belong to the orchestrator. Their producer duties are in the companion [harvest producer contract](./harvest-producer-contract.md) (RDR-011). The executor does not emit them, and it never will. This follows from the one-shot rule. |
| `turns` | The count of completed turns. This includes a successful qwen-local run. `PollResult.turns_completed` is the live counter, and it is always present. |
| `outcome` | One of the values in the table below. |
| `cost` | Always `0`. Dispatch has no price source for each backend. A run on a paid remote backend is under-reported. This holds whether or not the provider is pinned. |

Outcome values that the caller must handle:

| outcome | when it is set |
|---------|----------------|
| `"timeout"` | The wall-clock cutoff fired. The patch artifact's `diff` holds whatever the worktree held at the cutoff. That diff may be partial. The worktree state is indeterminate. A retry must run against a fresh worktree at `base_commit`, not the timed-out one. The worktree lifecycle belongs to the caller (see below). |
| `"error"` (refused writes) | The qwen session emitted write-tool `permission_denied` events, and every `patch` artifact is empty. The run is then `error`, never `completed`. A value-only harvest (no `patch` artifact) is exempt. A dispatched agent has write authority in its worktree by default. That default comes from `write_authority`, which defaults to `true`. So this path is reached only when the caller opts out, or when the inner permission gate refuses for another reason. |
| `"error"` (unchanged worktree) | A run with write authority ends with its worktree unchanged. When the host supplies the worktree check (`effects.worktreeChanged`, `dispatch.ts:574-581`), the executor first sends the agent one follow-up message. The message asks the agent to make the change. It also allows the agent to reply with exactly `NO_CHANGES_NEEDED` and one sentence of reason. If the worktree is still unchanged, and the reply does not start with `NO_CHANGES_NEEDED`, the outcome is `error`. This rule does not apply to a timed-out run. It also does not apply to a read-only run (`write_authority: false`). |

### Errors

Every error uses this envelope: `{ "error": { "code": <code>, "message": <string> } }`.

| code | meaning | what the caller does |
|------|---------|----------------------|
| `dispatch_not_enabled` | This session has not opted in. Its supervisor was not started with `QWEN_DISPATCH_ENABLE=1`. The user has also not enabled dispatch on the session's settings page (`qwen_settings`). | Start the session with the opt-in (below). Or have the user enable dispatch on the settings page. The shared config file cannot enable it. |
| `no_provider` | No declared agent-cli provider matches the selector. | Declare one in `QWEN_AGENT_PROVIDERS`, with a `backend` pin. The variable is set per session. |
| `missing_agent_kind` | The selected provider declares no `agentKind`. | Add `agentKind` to its `QWEN_AGENT_PROVIDERS` entry. |
| `unregistered_kind` | The provider's `agentKind` has no registered dispatcher. | Register a dispatcher for that kind. |
| `invalid_worktree_spec` | The request did not supply exactly one of `worktree` or `repo`. | Supply exactly one. |
| `backend_unavailable` | The provider's `backend` pin names an id that is not in the pool. | Fix the provider's `backend`, or add that backend to the pool. |
| `shutting_down` | The server is shutting down. | Retry later. |

`missing_agent_kind` is kept separate from `unregistered_kind`. A misconfigured provider then does not send the caller to register a dispatcher.

## Progress notifications: how the caller sees a long run

A run can last minutes. If the client sends `_meta.progressToken` with the request, `qwen_dispatch` sends MCP `notifications/progress` events. The client's request timeout then does not end the call. The events are:

1. A start event, when the run is dispatched. It names the provider and any backend pin.
2. One event for each poll of the qwen session. It gives the state and the turn count.
3. One end event on every exit path. It gives the final state.

`progress` goes up by one in each event. `total` is not sent. With no `progressToken`, no events are sent. A failed send is ignored, and it does not fail the run.

## One-shot rule: normative for the engine

The executor is strictly one-shot. A qwen session that reaches `idle` is terminal. The agent has finished its single self-contained task. There is no resume path.

> **nexus must not design a resume-the-executor continuation against `qwen_dispatch`.** Suspend and resume, choice injection, elicitation, and sampling are engine concerns. The executor does not suspend or yield in the middle of a run. It runs to a terminal `AgentOutcome` and then returns. An engine that needs a human or LLM choice at a node makes that choice in the engine. Then it calls the executor for the leaf work. It does not ask the executor to pause.

### What the executor provides

- One bounded agentic run. The run returns an `AgentResult`, with a terminal outcome and a source-only patch.
- Outcome classification that matches the RDR-007 rule (`classify-outcome`). The inputs and outcomes are:

| input | outcome |
|-------|---------|
| exit code is not 0 (`rc≠0`) | `error` |
| turns reach the maximum (`turns≥max`) | `turn_limit` |
| the session reaches `idle` or `complete` | `completed` |
| the wall-clock cutoff fires | `timeout` |

One refinement sits on top of that rule. A `completed` result with refused writes and an empty patch is reported as `error`.

### What the caller must supply

- `base_commit`, plus one worktree spec. Exactly one of the two options below is selected on the wire (`src/worktree.ts`):
  - `worktree` (caller-supplied). The caller passes a ready worktree and owns its lifecycle. The executor only runs the agent and extracts the diff.
  - `repo` (executor-managed, `executorManagedWorktree`, the `materialize.py` port). The executor creates a shared bare mirror and a per-instance detached worktree at `base_commit`. It removes the worktree after the run. Use this when the host wants isolation handled. `repo_url` overrides the clone source.

  In both cases the caller supplies `base_commit`. The executor never infers it.
- A declared `agent-cli` provider. See the registration steps below.

## Registration: how a host enables qwen_dispatch

To make `qwen_dispatch` selectable, the host declares an agent-cli provider. The host also registers a dispatcher for that provider's `agentKind`.

1. **Enable dispatch for the session.** `qwen_dispatch` is gated per session. Each Claude Code session runs its own supervisor. That supervisor inherits the environment of the shell that launched Claude Code. The gate is checked before the provider lookup. So a provider in the shared config file does not enable dispatch for a session that did not ask for it.

   ```sh
   QWEN_DISPATCH_ENABLE=1 QWEN_AGENT_PROVIDERS='[{"id":"box","agentKind":"qwen-local","backend":"coder-box"}]' claude
   ```

   Without `QWEN_DISPATCH_ENABLE`, the tool returns `dispatch_not_enabled`. The exception is when the user has enabled dispatch for the session on its settings page. The read-only `qwen_settings` tool returns the page URL. Only the page can change the setting. The setting is held in memory for that supervisor process. Declaring the provider in the same environment keeps the whole experiment scoped to that one session.

2. **Declare the provider** in `QWEN_AGENT_PROVIDERS`, in the same launch environment. Never declare it in the shared config file. Every session's supervisor reads that file.

   ```sh
   QWEN_AGENT_PROVIDERS='[{"id":"qwen-coder-mac","agentKind":"qwen-local","backend":"coder-mac"}]'
   ```

   Agent-cli providers are not model-endpoint backends. They carry no `url` or `model`. They never enter the `backends` registry. The `backend` field pins a provider's spawns to one `backends[].id`. If the field is left out, each dispatch takes the shared weighted round robin over every healthy text backend in the pool. A pool that also holds a paid remote backend (OpenRouter) can then serve a `qwen-local` dispatch. In that case the supervisor logs a warning, `dispatch_backend_unpinned`, once per provider. A pin that names an id not in the pool fails with `backend_unavailable`. That happens before anything is spawned. To use two backends from one session, declare two providers. Choose between them with `provider_id`.

3. **Register the dispatcher** for the `agentKind`. The host builds a registry that maps `DispatcherKind` to `Dispatch`. It registers `qwen-local` to `makeQwenSpawnDispatch(effects)`. A new executor kind needs one registration line and one new `DispatcherKind` member. It does not need a rewrite.

> **Implementation note (load-bearing).** The dispatcher registry is built per call. `base_commit` is bound when the dispatcher is constructed. So `extractPatch` always diffs against it, and the base is set per run. A future contributor must not optimize to one shared registry. That would break the `base_commit` threading model.

For an engine, the matching step is to wire `qwen_dispatch` as a typed operator in its plan and operator vocabulary. The operator is keyed to the request and response shapes above.

## Conformance: what is tested and what is prose

- **Shapes.** `qwen-dispatch-shapes.json` is checked by `tests/contract-conformance.test.ts`. The test compares it with the real `qwenDispatchInputShape`, the real `AgentResult`, and the real error-code set. A drift in any of the three fails the test.
- **One-shot rule.** This rule is prose and cannot be pinned by a fixture. This document is normative for it. The fixture pins `executor.oneShot` and `idleTerminal` as a machine-readable echo. An adopter's generator can then check the flag. The requirement itself, "no resume path", is the prose above.

## Linked nexus proposal: the engine side

The proposed operator interface and the registration steps for the engine are in [`nexus-dispatch-operator-proposal.md`](../history/nexus-dispatch-operator-proposal.md). They were filed as [Hellblazer/nexus#1174](https://github.com/Hellblazer/nexus/issues/1174). The proposal is pending nexus sign-off. It becomes agreed once nexus acknowledges or amends it.
