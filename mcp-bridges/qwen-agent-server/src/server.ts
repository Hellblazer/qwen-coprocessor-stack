#!/usr/bin/env node
// SPDX-License-Identifier: MIT
//
// qwen-agent-server MCP entrypoint.
//
// Exports createToolHandlers() for testing and wires a McpServer +
// StdioServerTransport for production use when run as `node dist/server.js`.
//
// The 5 tools:
//   qwen_spawn    — create a new session
//   qwen_poll     — read events / state
//   qwen_send     — push the next user message into a session
//   qwen_stop     — cancel a session
//   qwen_backends — list backend health

import { randomUUID } from "node:crypto";
import { realpathSync } from "node:fs";
import { isAbsolute, join } from "node:path";
import { fileURLToPath } from "node:url";
import { createLogger } from "./log.js";
import { SUPERVISOR_VERSION } from "./version.js";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { McpError, ErrorCode } from "@modelcontextprotocol/sdk/types.js";
import { z } from "zod";

import type {
  BackendInfo,
  OneshotResult,
  PollOpts,
  PollResult,
  SessionInfo,
  SpawnOpts,
  SpawnResult,
} from "./types.js";
import { classifyTask } from "./types.js";
import { pinOnlyHint } from "./pin-only.js";
import {
  chooseBackendByModality,
  chooseBackendByRole,
  getCachedHealth,
  getConfigDir,
  loadAgentProviders,
  refreshPoolBackends,
} from "./backends.js";
import { createDefaultDispatcherRegistry } from "./dispatch-registry.js";
import {
  gitExtractPatch,
  makeSupervisorQwenSpawnEffects,
  qwenDispatchInputShape,
  QwenDispatchError,
  runQwenDispatch,
  selectHarvester,
} from "./dispatch-tool.js";
import { callerSuppliedWorktree, executorManagedWorktree, worktreeDiffersFromBase, worktreePath } from "./worktree.js";
import { QwenSession } from "./session.js";
import { sweepAgenticSettingsDirs } from "./agentic-settings.js";
import { checkQwenCliVersion } from "./cli-version.js";
import {
  createPool,
  reapSweep,
  removeSession,
  spawnSession,
  type SessionPool,
} from "./pool.js";
import { setupShutdown } from "./shutdown.js";
import {
  createSessionSettings,
  effectiveDefaultExtensions,
  settingsDispatchGates,
  type SessionSettingsView,
} from "./session-settings.js";
import { createSettingsPage, registerSettingsTool, toSettingsBackendRows } from "./settings-page.js";
import {
  createInstalledExtensionsCache,
  disableExtension,
  enableExtension,
  ExtensionLifecycleError,
  ExtensionResolutionError,
  installExtension,
  listInstalledExtensions,
  resolveExtensions,
  resolveQwenRealBin,
  resolveWrapperPath,
  uninstallExtension,
  updateExtensions,
  type EnableDisableResult,
  type ExtensionInfo,
  type InstallExtensionResult,
  type InstalledExtensionsCache,
  type UninstallExtensionResult,
  type UpdateExtensionsResult,
} from "./extensions.js";
import {
  dispatchVisionOneshot,
  type VisionImageInput,
  type VisionOneshotOpts,
  type VisionOneshotResult,
} from "./vision.js";
import {
  formatChatPrelude,
  formatTextPrelude,
  ThreadStore,
} from "./threads.js";
import { dispatchEmbed, type EmbedOpts, type EmbedResult } from "./embed.js";
import { dispatchRerank, type RerankOpts, type RerankResult } from "./rerank.js";
import { dispatchChat, type ChatOpts, type ChatResult } from "./chat.js";
import {
  dispatchTokenize,
  type TokenizeOpts,
  type TokenizeResult,
} from "./tokenize.js";

/**
 * Progress emitter passed as second arg to long-running tool handlers.
 * Tool registrations construct one per call from the MCP request's
 * `_meta.progressToken` (when present); handlers call `emit(...)` at
 * meaningful checkpoints. No-op when the client didn't supply a token.
 *
 * Keeping this as a plain callback rather than threading the entire
 * MCP `extra` object into pure handler code keeps the createToolHandlers
 * surface testable without an MCP transport (tests inject a vi.fn()).
 */
export type ProgressEmitter = (event: {
  progress: number;
  total?: number;
  message?: string;
}) => void;

const NOOP_PROGRESS: ProgressEmitter = () => {};

const log = createLogger("qwen-agent-server");

// ─────────────────────────────────────────────────────────────────
// not-found poll result
//
// PollResult.error.code union is "backend_offline"|"backend_internal"|"timeout".
// task_id_not_found is a supervisor-level sentinel, not a backend error. We
// extend the return type of qwen_poll to accommodate this case without altering
// the canonical PollResult type in types.ts.

type NotFoundPollResult = Omit<PollResult, "error"> & {
  error: { code: "task_id_not_found"; message: string };
};

// ─────────────────────────────────────────────────────────────────
// qwen_spawn opts schema
//
// Extracted to a top-level export so tests can parse payloads against it
// directly without needing a live MCP transport. The same schema is wired
// into mcpServer.registerTool registration in main(). Keep these in sync.

export const qwenSpawnOptsSchema = z.object({
  backend: z.string().optional(),
  tier: z.enum(["local", "remote"]).optional(),
  capacity: z.enum(["fast", "heavy"]).optional(),
  write_authority: z.boolean().optional(),
  allow_subagents: z.boolean().optional(),
  system: z.string().optional(),
  prior_context: z.object({
    conversation_summary: z.string(),
    last_user_message: z.string().optional(),
    prior_session_id: z.string().optional(),
  }).optional(),
  // Must be an absolute path: it is handed verbatim to the inner Qwen Code
  // subprocess as its working directory. A relative path would resolve
  // against the supervisor's cwd (not the caller's intent) and silently
  // run the agent in the wrong tree. Reject at the schema boundary rather
  // than fail opaquely downstream (RDR-006 40v.1 stacked-review hardening).
  cwd: z.string().refine(isAbsolute, { message: "cwd must be an absolute path" }).optional(),
  // positive (not nonnegative): a per-turn output floor of 0 is meaningless;
  // "no floor" is expressed by omitting the field. Keeps the schema honest with
  // the session.ts `> 0` guard (else 0 passes validation then is silently
  // dropped).
  max_output_tokens: z.number().int().positive().optional(),
  // Inner-Qwen HOME override (40v.13). Absolute path; isolates the inner
  // model's config from the operator's real ~/.qwen without touching the
  // supervisor's own HOME (which resolves the backend registry).
  home: z.string().refine(isAbsolute, { message: "home must be an absolute path" }).optional(),
  extensions: z.object({
    enable: z.array(z.string()).optional(),
    disable: z.array(z.string()).optional(),
    only: z.array(z.string()).optional(),
  }).optional(),
  max_context_tokens: z.number().int().nonnegative().optional(),
  max_tool_calls: z.number().int().nonnegative().optional(),
  thinking_mode: z.boolean().optional(),
  json_schema: z.record(z.string(), z.unknown()).optional(),
  // RDR-013 Item1: per-spawn MCP servers forwarded to the inner qwen-code agent.
  // Accepts the JSON-serializable CLI shapes (stdio/SSE/HTTP). REJECTS the
  // in-process `type: "sdk"` shape which carries a live McpServer instance that
  // cannot cross the MCP wire — safeParse fails (a validation error, NOT a
  // silent strip). The CLI shapes have NO `type` field; only the SDK shape has
  // `type: "sdk"`, so the rule is "reject any entry whose type === 'sdk'".
  mcpServers: z.record(
    z.string(),
    z.object({
      command: z.string().optional(),
      args: z.array(z.string()).optional(),
      env: z.record(z.string(), z.string()).optional(),
      cwd: z.string().optional(),
      url: z.string().optional(),
      httpUrl: z.string().optional(),
      headers: z.record(z.string(), z.string()).optional(),
      tcp: z.string().optional(),
      timeout: z.number().optional(),
      trust: z.boolean().optional(),
      description: z.string().optional(),
      includeTools: z.array(z.string()).optional(),
      excludeTools: z.array(z.string()).optional(),
      extensionName: z.string().optional(),
      type: z.string().optional(),
    }).superRefine((val, ctx) => {
      if (val.type === "sdk") {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          message: "type: 'sdk' (in-process MCP server) cannot cross the MCP wire — use stdio/SSE/HTTP config instead",
          path: ["type"],
        });
      }
    }),
  ).optional(),
  // RDR-013 Item1: per-spawn subagent definitions forwarded to the inner
  // qwen-code agent. Only reachable when allow_subagents === true (session.ts
  // emits a WARN otherwise). Matches the SDK's SubagentConfig shape.
  agents: z.array(z.object({
    name: z.string(),
    description: z.string(),
    tools: z.array(z.string()).optional(),
    systemPrompt: z.string(),
    level: z.literal("session"),
    filePath: z.string().optional(),
    model: z.string().optional(),
    runConfig: z.object({
      max_time_minutes: z.number().optional(),
      max_turns: z.number().optional(),
    }).optional(),
    color: z.string().optional(),
    isBuiltin: z.boolean().optional(),
  })).optional(),
  // RDR-014: opt-in agent-lsp code-intelligence provider. When true, the
  // supervisor synthesizes an agent-lsp mcpServers entry + symbol-graph
  // guidance + a max_tool_calls default (see applyCodeIntel). Boolean only;
  // explicit false === unset (byte-for-byte unchanged path). Non-boolean
  // rejected at the schema boundary.
  codeIntel: z.boolean().optional(),
}).optional();

type RawSpawnOpts = z.infer<typeof qwenSpawnOptsSchema>;

/**
 * Translate the Zod-parsed opts payload into a Partial<SpawnOpts>,
 * stripping undefined fields to satisfy `exactOptionalPropertyTypes`.
 *
 * Exported for testability — production wiring in main() funnels every
 * qwen_spawn invocation through this helper.
 */
export function buildSpawnOptsFromRaw(rawOpts: RawSpawnOpts): Partial<SpawnOpts> {
  const spawnOpts: Partial<SpawnOpts> = {};
  if (rawOpts === undefined) return spawnOpts;

  if (rawOpts.backend !== undefined) spawnOpts.backend = rawOpts.backend;
  if (rawOpts.tier !== undefined) spawnOpts.tier = rawOpts.tier;
  if (rawOpts.capacity !== undefined) spawnOpts.capacity = rawOpts.capacity;
  if (rawOpts.write_authority !== undefined) spawnOpts.write_authority = rawOpts.write_authority;
  if (rawOpts.allow_subagents !== undefined) spawnOpts.allow_subagents = rawOpts.allow_subagents;
  if (rawOpts.system !== undefined) spawnOpts.system = rawOpts.system;
  if (rawOpts.prior_context !== undefined) {
    const pc = rawOpts.prior_context;
    spawnOpts.prior_context = { conversation_summary: pc.conversation_summary };
    if (pc.last_user_message !== undefined) spawnOpts.prior_context.last_user_message = pc.last_user_message;
    if (pc.prior_session_id !== undefined) spawnOpts.prior_context.prior_session_id = pc.prior_session_id;
  }
  if (rawOpts.extensions !== undefined) {
    const ext: NonNullable<SpawnOpts["extensions"]> = {};
    if (rawOpts.extensions.enable !== undefined) ext.enable = rawOpts.extensions.enable;
    if (rawOpts.extensions.disable !== undefined) ext.disable = rawOpts.extensions.disable;
    if (rawOpts.extensions.only !== undefined) ext.only = rawOpts.extensions.only;
    spawnOpts.extensions = ext;
  }
  if (rawOpts.cwd !== undefined) spawnOpts.cwd = rawOpts.cwd;
  if (rawOpts.home !== undefined) spawnOpts.home = rawOpts.home;
  if (rawOpts.max_output_tokens !== undefined) spawnOpts.max_output_tokens = rawOpts.max_output_tokens;
  if (rawOpts.max_context_tokens !== undefined) spawnOpts.max_context_tokens = rawOpts.max_context_tokens;
  if (rawOpts.max_tool_calls !== undefined) spawnOpts.max_tool_calls = rawOpts.max_tool_calls;
  if (rawOpts.thinking_mode !== undefined) spawnOpts.thinking_mode = rawOpts.thinking_mode;
  if (rawOpts.json_schema !== undefined) spawnOpts.json_schema = rawOpts.json_schema;
  // RDR-013 Item1: forward per-spawn MCP servers and subagents.
  if (rawOpts.mcpServers !== undefined) spawnOpts.mcpServers = rawOpts.mcpServers as Record<string, import("@qwen-code/sdk").McpServerConfig>;
  if (rawOpts.agents !== undefined) spawnOpts.agents = rawOpts.agents as import("@qwen-code/sdk").SubagentConfig[];
  // RDR-014: carry the opt-in flag through; expansion happens in applyCodeIntel
  // at the tool-handler boundary (NOT here — buildSpawnOptsFromRaw is a pure
  // raw→resolved translation; codeIntel synthesis needs process.cwd() fallback
  // and emits a WARN, both of which belong at the call site).
  if (rawOpts.codeIntel !== undefined) spawnOpts.codeIntel = rawOpts.codeIntel;
  return spawnOpts;
}

// ── RDR-014: codeIntel (agent-lsp) opt-in expansion ──────────────────────────
//
// Reserved key for the synthesized agent-lsp server. NOT the generic `lsp` a
// caller might use for their own language-server integration.
const CODEINTEL_LSP_KEY = "agent-lsp";

// High-signal read-only navigation allow-list, pinned from agent-lsp v0.15.0's
// advertised tool set (it exposes 65 tools — wander risk). includeTools is
// ENFORCED at MCP discovery on the BARE tool name (RDR-014 RF-4, bead
// qwen-coprocessor-stack-60v): a tool absent from this list is never registered
// and the inner model never sees it. Covers the spike's working set plus the
// location-yielding tools (find_symbol/go_to_definition/get_symbol_source/
// find_callers) that fix the spike's "graph nodes won't convert to file:line"
// friction. Excludes every editing/execution/session/skill/cache tool, plus
// blast_radius (used in the spike but it is write-impact analysis, not read
// navigation — reconsidered for Item1 per the RF-4 memo and deliberately kept
// out; re-add here if a read-nav need for it surfaces).
const CODEINTEL_INCLUDE_TOOLS: readonly string[] = [
  "start_lsp",
  "list_symbols",
  "find_symbol",
  "find_references",
  "find_callers",
  "inspect_symbol",
  "explore_symbol",
  "go_to_definition",
  "get_symbol_source",
  "get_diagnostics",
];

// The spike's working cap: clean context_exceeded abort observed at 13/12 with
// room to do real work. Applied ONLY when the caller left max_tool_calls
// undefined (0 is the explicit "unbounded" sentinel — preserved; see C1).
const CODEINTEL_DEFAULT_MAX_TOOL_CALLS = 12;

// Symbol-graph guidance. agent-lsp returns a scored symbol-GRAPH, not raw
// file:line; the spike's GLM looped trying to convert graph nodes to locations.
// Coupled to the server injection (suppressed on caller collision).
const CODEINTEL_GUIDANCE = [
  "## Code intelligence (agent-lsp)",
  "",
  "You have an `agent-lsp` MCP server connected for code navigation. Key facts:",
  "",
  "- agent-lsp returns a scored symbol-GRAPH (e.g. `@NNN <kind> <name> SCORE lsp_resolved`),",
  "  NOT plain `file:line`. Resolved file paths live ON the graph nodes.",
  "- Call `start_lsp` FIRST — every other tool errors with \"LSP client not",
  "  initialized\" until you do. Pass `root_dir` = the directory that holds the",
  "  build manifest (`package.json`/`tsconfig.json`, `go.mod`, `Cargo.toml`,",
  "  `pyproject.toml`, …). This is normally your working directory; in a monorepo",
  "  whose root has NO manifest it is a SUBDIRECTORY under it, not the repo root.",
  "  If `start_lsp` itself returns \"No Project\", your `root_dir` has no manifest —",
  "  fix it and re-call `start_lsp`. Pass `ready_timeout_seconds: 30` (raise to",
  "  60–120 for large repos) so indexing finishes before you query, and `scope`",
  "  to a subdir on a large monorepo to keep it fast.",
  "- `find_symbol` is a WORKSPACE-symbol search. If `start_lsp` SUCCEEDED but",
  "  `find_symbol` returns \"No Project\" or empty (typescript-language-server does",
  "  this until a file in the project is open), open one known file first with",
  "  `list_symbols` on its path, then retry `find_symbol` — do NOT fall back to",
  "  text grep. (`list_symbols` is the reliable opener; `go_to_definition` /",
  "  `get_symbol_source` need a position you do not have yet.)",
  "- Use `list_symbols` for a file outline (large token savings vs reading the whole file).",
  "- To get a concrete location for a symbol, use `find_symbol`, `go_to_definition`,",
  "  or `get_symbol_source` — these resolve to file paths. Use `find_references` /",
  "  `find_callers` for usages, and `inspect_symbol` / `explore_symbol` for detail.",
  "- Do NOT loop trying to reformat graph output into file:line by hand — call the",
  "  location-yielding tool above instead.",
].join("\n");

/**
 * RDR-014: expand `opts.codeIntel === true` into the three RDR-013-shaped inputs
 * (agent-lsp mcpServers entry + symbol-graph guidance + max_tool_calls default).
 *
 * Mutates and returns the resolved opts in place. No-op unless
 * `opts.codeIntel === true`. Invariants (do not regress):
 *  - reserved key is `agent-lsp`; caller-supplied `agent-lsp` wins (kept
 *    untouched, WARN emitted), and on that collision the guidance is SUPPRESSED
 *    too (C2 coupling) — the guidance names agent-lsp's tools specifically.
 *  - includeTools uses BARE tool names (enforced match, RF-4).
 *  - the synthesized server cwd resolves to the session cwd, falling back to
 *    process.cwd() (matches session.ts:286) since opts.cwd may be unset here.
 *  - max_tool_calls default applies ONLY when `=== undefined` (0 = unbounded
 *    sentinel, preserved — never a `??`/falsy coalesce; this is the C1 guard).
 */
export function applyCodeIntel(opts: Partial<SpawnOpts>): Partial<SpawnOpts> {
  if (opts.codeIntel !== true) return opts;

  const callerHasLspKey =
    opts.mcpServers !== undefined && opts.mcpServers[CODEINTEL_LSP_KEY] !== undefined;

  if (callerHasLspKey) {
    // Caller-wins: keep theirs, warn, and SUPPRESS guidance (C2 coupling).
    log.warn(
      {
        event_type: "codeintel_lsp_key_present",
        backend_id: opts.backend ?? null,
        // Surface the budget side-effect: the max_tool_calls default below is
        // applied regardless of this collision (the caller opted into
        // codeIntel), so an operator debugging an early context_exceeded on
        // their own server sees WHY here. Null when the caller set it.
        max_tool_calls_default_applied: opts.max_tool_calls === undefined,
      },
      `codeIntel: true but caller already supplied an '${CODEINTEL_LSP_KEY}' mcpServers ` +
        "entry; keeping caller's server untouched and suppressing the synthesized " +
        "guidance (it describes agent-lsp's tool surface specifically). NOTE: the " +
        `max_tool_calls default (${CODEINTEL_DEFAULT_MAX_TOOL_CALLS}) still applies ` +
        "unless you set max_tool_calls explicitly — it is tuned for the agent-lsp " +
        "workload, not your server.",
    );
  } else {
    // Inject the agent-lsp stdio server scoped to the high-signal allow-list.
    const agentLspConfig: import("@qwen-code/sdk").McpServerConfig = {
      command: "uvx",
      args: ["agent-lsp"],
      cwd: opts.cwd ?? process.cwd(),
      includeTools: [...CODEINTEL_INCLUDE_TOOLS],
    };
    opts.mcpServers = { ...(opts.mcpServers ?? {}), [CODEINTEL_LSP_KEY]: agentLspConfig };
    // Fold guidance into opts.system so the existing buildSystemPrompt(opts.system, …)
    // (session.ts:225) picks it up with no signature change; caller `task` untouched.
    opts.system =
      opts.system !== undefined && opts.system !== ""
        ? `${opts.system}\n\n${CODEINTEL_GUIDANCE}`
        : CODEINTEL_GUIDANCE;
  }

  // Budget default — independent of the collision branch (the caller opted into
  // codeIntel either way). C1: `=== undefined` ONLY; a caller `0` stays `0`.
  if (opts.max_tool_calls === undefined) {
    opts.max_tool_calls = CODEINTEL_DEFAULT_MAX_TOOL_CALLS;
  }

  return opts;
}

// ─────────────────────────────────────────────────────────────────
// Tool handlers factory
//
// Separated from MCP server wiring so tests can call handlers directly
// without binding a real transport.

// ── toWireResult helper for MCP wire boundary (bead kan) ────────
/**
 * Check if a result is the in-band error envelope for MCP wire output.
 * The error envelope is { error: { code: string, message: string } } with
 * error being the ONLY own key.
 */
function isErrorEnvelope(result: unknown): boolean {
  if (result === null || typeof result !== "object") {
    return false;
  }
  const keys = Object.keys(result);
  if (keys.length !== 1 || keys[0] !== "error") {
    return false;
  }
  const errorVal = (result as Record<string, unknown>)["error"];
  if (errorVal === null || typeof errorVal !== "object") {
    return false;
  }
  return typeof (errorVal as Record<string, unknown>)["code"] === "string";
}

/**
 * Prepare a result for the MCP wire.
 * Returns { content: [{ type: "text", text: JSON.stringify(result) }] }.
 * When result is the in-band error envelope, sets isError: true on the MCP result.
 */
export function toWireResult(result: unknown): { content: Array<{ type: "text"; text: string }>; isError?: true } {
  const text = JSON.stringify(result);
  if (isErrorEnvelope(result)) {
    return { content: [{ type: "text" as const, text }], isError: true };
  }
  return { content: [{ type: "text" as const, text }] };
}

export type ToolHandlers = {
  qwen_spawn: (args: { task: string; opts?: Partial<SpawnOpts> }) => Promise<SpawnResult | { error: { code: string; message: string } }>;
  qwen_poll: (args: { task_id: string; opts?: PollOpts }) => Promise<PollResult | NotFoundPollResult>;
  qwen_send: (args: { task_id: string; message: string }) => Promise<{ ack: boolean }>;
  qwen_stop: (args: { task_id: string }) => Promise<{ ack: boolean }>;
  qwen_backends: (args: Record<string, never>) => Promise<BackendInfo[]>;
  /**
   * Read-only listing of live sessions in the pool with their state,
   * last-polled timestamp, turns completed, and live budget counters.
   * Operator overview surface (also consumed by `/qwen-stack:status`).
   * RDR-002 v0.7 amendment.
   */
  qwen_sessions: (args: Record<string, never>) => Promise<SessionInfo[]>;
  /**
   * Stateless single-turn dispatch: spawn → wait until idle/complete →
   * optional JSON parse + retry → stop → return. Schema-aware where
   * `opts.json_schema` is supplied. Designed as the supervisor-side
   * shape that drop-in-replaces `claude -p --json-schema` for nexus
   * operator dispatch (RDR-002 v0.8 amendment).
   */
  qwen_oneshot: (
    args: {
      task: string;
      opts?: Partial<SpawnOpts> & {
        timeout_ms?: number;
        max_attempts?: number;
        continuation_id?: string;
      };
    },
    progress?: ProgressEmitter,
  ) => Promise<OneshotResult>;
  /**
   * Stateless multimodal dispatch: POST directly to a backend's
   * /v1/chat/completions with mixed text + image content, bypassing
   * the @qwen-code/sdk path (which has no ImageBlock and is text-only).
   *
   * Prerequisite: the chosen backend must be running llama-server with
   * `--mmproj <projector>.gguf`. Without it the backend returns an
   * "image input is not supported" error which the supervisor surfaces
   * as `error.code="backend_no_mmproj"`.
   *
   * Backend selection mirrors qwen_spawn's chooseBackend logic; pass
   * `opts.backend` to pin to a specific backend id.
   */
  qwen_oneshot_vision: (
    args: {
      task: string;
      images: VisionImageInput[];
      opts?: VisionOneshotOpts & { backend?: string; continuation_id?: string };
    },
    progress?: ProgressEmitter,
  ) => Promise<VisionOneshotResult>;
  /**
   * Stateless DIRECT text chat dispatch (bead 5h5). POSTs system+user
   * straight to a backend's /v1/chat/completions — no @qwen-code/sdk, no
   * agentic harness, no tools. The fast, crash-free path for operator
   * dispatch (extract/summarize/classify/judge/answer). Routes to a
   * 'text' (or, as fallback, 'multimodal') backend; pin a general-instruct
   * model via `opts.backend`. Use qwen_oneshot/qwen_spawn instead for
   * actual coding-agent work (file edits, multi-step tools).
   */
  qwen_chat: (args: {
    task: string;
    opts?: ChatOpts & { backend?: string; role?: string; continuation_id?: string };
  }) => Promise<ChatResult>;
  /**
   * Stateless embeddings dispatch. POSTs to a backend's /v1/embeddings
   * (OpenAI-compat). Requires a backend declared with
   * `modality: 'embedding'` or pinned via `opts.backend`.
   */
  qwen_embed: (args: {
    texts: string[];
    opts?: EmbedOpts & { backend?: string };
  }) => Promise<EmbedResult>;
  /**
   * Stateless reranking dispatch. POSTs to a backend's /v1/rerank.
   * Requires a backend declared with `modality: 'rerank'` or pinned
   * via `opts.backend`.
   */
  qwen_rerank: (args: {
    query: string;
    documents: string[];
    opts?: RerankOpts & { backend?: string };
  }) => Promise<RerankResult>;
  /**
   * Exact token-count for any text/multimodal backend's loaded model.
   * Hits llama-server's /tokenize (NOT under /v1). Used for pre-flight
   * budget arithmetic and chunk sizing.
   */
  qwen_tokenize: (args: {
    content: string;
    opts?: TokenizeOpts & { backend?: string };
  }) => Promise<TokenizeResult>;
  /**
   * Read-only listing of installed extensions, with version / path /
   * source / enabled-state and declared commands/skills/agents/MCP
   * servers. Shells out to `qwen extensions list` per call (no cache);
   * cost is one process spawn — fine for an interactive listing and
   * keeps results fresh.
   */
  qwen_extensions: (args: Record<string, never>) => Promise<ExtensionInfo[]>;
  /**
   * Triggers a fresh shell-out to `qwen extensions list` and replaces
   * the in-process cache contents. Affects future spawns only —
   * running sessions see no change (RDR-002 §drain semantics).
   *
   * Available iff a cache was wired into createToolHandlers (production
   * main() always wires one). The `QWEN_ADMIN_TOOLS` env var no longer
   * gates this — RDR-002 amendment 2026-05-09: in a single-operator
   * stdio supervisor talking to a local Claude Code there is no
   * untrusted-client surface to protect against.
   */
  qwen_reload_extensions?: (args: Record<string, never>) => Promise<{ size: number; names: string[] }>;

  // ── W2 lifecycle mutation tools (bead 3su.14) ──────────────────
  //
  // All five are optional — registered iff a cache was wired into
  // createToolHandlers, mirroring qwen_reload_extensions above. Every
  // mutation must reload that cache on success (bead Work item 4;
  // resolveExtensions' step-6 validation would otherwise reject a
  // just-installed extension's name until an explicit reload), so a
  // handler with no cache to reload has no way to honour the contract.
  // Enforcement of the Phase 0 remote gate (QWEN_ALLOW_REMOTE_INSTALL)
  // and --scope validation lives in extensions.ts, called before any
  // exec; these handlers only translate its typed errors into the
  // `{ error: { code, message } }` wire envelope used throughout this
  // interface — see createToolHandlers for the tool-shape decision
  // (one MCP tool per verb, not a single action-multiplexed tool).

  /** Install an extension. Local sources are ungated; remote sources
   *  (git/npm/marketplace) are refused unless QWEN_ALLOW_REMOTE_INSTALL=1
   *  is set in the supervisor's environment. */
  qwen_extension_install?: (args: {
    source: string;
  }) => Promise<InstallExtensionResult | { error: { code: string; message: string } }>;
  /** Uninstall (upstream subcommand) an installed extension by name.
   *  "remove" is the operator-facing verb (RDR-002 §Layer 1 table); this
   *  handler performs the remove→uninstall translation. */
  qwen_extension_remove?: (args: {
    name: string;
  }) => Promise<UninstallExtensionResult | { error: { code: string; message: string } }>;
  /** Enable an installed extension. `scope` defaults to "user" when
   *  omitted — an explicit supervisor default, not inherited from
   *  upstream's own default (upstream defaults enable to ALL scopes).
   *  Only "user" | "workspace" are accepted. */
  qwen_extension_enable?: (args: {
    name: string;
    scope?: string;
  }) => Promise<EnableDisableResult | { error: { code: string; message: string } }>;
  /** Disable an installed extension. `scope` defaults to "user" when
   *  omitted (matches upstream's own default for disable, made explicit
   *  rather than silently inherited). Only "user" | "workspace" are
   *  accepted; "system" | "systemdefaults" are rejected (upstream
   *  silently downgrades them to "user"). */
  qwen_extension_disable?: (args: {
    name: string;
    scope?: string;
  }) => Promise<EnableDisableResult | { error: { code: string; message: string } }>;
  /** Update one or more installed extensions. Omit `names` to update
   *  every installed extension — still one `qwen extensions update
   *  <name>` exec per extension, never a raw `--all`. Each target is
   *  classified via its .qwen-extension-install.json before any exec;
   *  refusals (missing/unknown metadata, ungated remote source) are
   *  reported per-item in the response rather than thrown. */
  qwen_extension_update?: (args: {
    names?: string[];
  }) => Promise<UpdateExtensionsResult | { error: { code: string; message: string } }>;

  /** True once shutdown has begun — spawn-initiating tools reject with a
   *  `shutting_down` envelope (RDR-008 P2: qwen_dispatch mirrors this). */
  isShuttingDown: () => boolean;
  /** Test-only: flip the shutting_down flag. */
  __setShuttingDown: (v: boolean) => void;
};

export function createToolHandlers(
  existingPool?: SessionPool,
  installedExtensionsCache?: InstalledExtensionsCache,
  threadStore?: ThreadStore,
  // Read-only view of the settings-page state (bead 9sm2). Handlers only ever
  // receive the view: the writer belongs to the settings page alone.
  sessionSettings?: SessionSettingsView,
): ToolHandlers {
  const pool = existingPool ?? createPool();
  // One thread store per handler set. In production main() one is wired
  // explicitly; tests omit the arg to get a default (no-reaper) instance.
  const threads = threadStore ?? new ThreadStore({ reap_interval_ms: 0 });
  let shuttingDown = false;

  // ── qwen_spawn ─────────────────────────────────────────────

  const qwen_spawn: ToolHandlers["qwen_spawn"] = async ({ task, opts = {} }) => {
    if (shuttingDown) {
      log.warn({ event_type: "spawn_rejected" }, "qwen_spawn rejected: server shutting down");
      return {
        error: { code: "shutting_down", message: "server is shutting down; cannot spawn new sessions" },
      };
    }

    // RDR-002 step 6 — pre-spawn validation. Only run when an installed-
    // extensions cache is wired (production main()). Tests that don't
    // supply a cache skip resolution and fall through to default SDK
    // behaviour. Mirrors the shutting_down envelope shape (server.ts
    // lines just above) — caller never sees an McpError throw for
    // caller-supplied invalid input.
    let resolvedExtensions: import("./extensions.js").ResolveExtensionsResult | undefined;
    if (installedExtensionsCache !== undefined) {
      try {
        // Page value if set from the settings page, else env/config (bead 9sm2).
        const sessionDefault = effectiveDefaultExtensions(sessionSettings, process.env).value;
        resolvedExtensions = resolveExtensions(
          opts.extensions,
          sessionDefault,
          installedExtensionsCache.get(),
        );
      } catch (err) {
        if (err instanceof ExtensionResolutionError) {
          log.warn(
            { event_type: "spawn_rejected", reason: "extension_resolution", err: err.message },
            "qwen_spawn rejected: extension resolution",
          );
          return {
            error: { code: "spawn_error", message: err.message },
          };
        }
        throw err;
      }
    }

    // Hot-reload the backend list from env / config file before each
    // spawn so operator edits via `/qwen-backends add|remove` apply
    // without restarting the supervisor. Existing sessions stay pinned
    // to their backend (RDR-001 §Q3) — only this fresh spawn sees the
    // new list.
    refreshPoolBackends(pool);

    // Note: budget defaults (env / config / backend.ctx_size /
    // hardcoded) are filled inside pool.spawnSession after the backend
    // is chosen, so the per-backend ctx_size tier can apply
    // (RDR-002 v0.7 amendment).

    let session;
    try {
      session = await spawnSession(pool, task, opts, resolvedExtensions);
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      log.warn({ event_type: "spawn_no_backend", err: message }, "spawnSession failed");
      throw new McpError(ErrorCode.InternalError, message);
    }

    return { task_id: session.task_id, chosen_backend: session.backend.id };
  };

  // ── qwen_poll ──────────────────────────────────────────────

  const qwen_poll: ToolHandlers["qwen_poll"] = async ({ task_id, opts }) => {
    const session = pool.sessions.get(task_id);
    if (!session) {
      return {
        state: "error",
        recent_events: [],
        more_events_available: false,
        latest_event_id: "",
        error: { code: "task_id_not_found" as const, message: `task_id ${task_id} not found; session may have been evicted` },
      } satisfies NotFoundPollResult;
    }

    session.last_polled_at = Date.now();

    // Build PollOpts, omitting undefined fields to satisfy exactOptionalPropertyTypes
    const pollOpts: PollOpts = {};
    if (opts?.since !== undefined) pollOpts.since = opts.since;
    if (opts?.max_events !== undefined) pollOpts.max_events = opts.max_events;

    const realSession = session as unknown as QwenSession;
    return realSession.poll(pollOpts);
  };

  // ── qwen_send ──────────────────────────────────────────────

  const qwen_send: ToolHandlers["qwen_send"] = async ({ task_id, message }) => {
    const session = pool.sessions.get(task_id);
    if (!session) {
      throw new McpError(ErrorCode.InvalidParams, `task_id ${task_id} not found`);
    }

    const realSession = session as unknown as QwenSession;
    realSession.send(message);
    return { ack: true };
  };

  // ── qwen_stop ──────────────────────────────────────────────

  const qwen_stop: ToolHandlers["qwen_stop"] = async ({ task_id }) => {
    const session = pool.sessions.get(task_id);
    if (!session) {
      // Idempotent: stopping a non-existent session is fine
      return { ack: false };
    }

    session.stop();
    removeSession(pool, task_id);

    log.info(
      { task_id, event_type: "stop", state: session.state },
      "session stopped via qwen_stop",
    );

    return { ack: true };
  };

  // ── qwen_backends ─────────────────────────────────────────

  const qwen_backends: ToolHandlers["qwen_backends"] = async () => {
    // Hot-reload from env / config file so operator edits surface in
    // the next list call without restarting the supervisor.
    refreshPoolBackends(pool);
    // One pass over the live session map to count routed sessions
    // per backend — load visibility for operator dashboards. O(n)
    // in pool.sessions; cheap relative to the per-backend health
    // probes below.
    const sessionsByBackend = new Map<string, number>();
    for (const pooled of pool.sessions.values()) {
      const id = pooled.backend.id;
      sessionsByBackend.set(id, (sessionsByBackend.get(id) ?? 0) + 1);
    }
    const results = await Promise.all(
      pool.backends.map(async (b) => {
        const healthy = await getCachedHealth(b);
        const info: BackendInfo = {
          id: b.id,
          url: b.url,
          model: b.model,
          tier: b.tier,
          capacity: b.capacity,
          healthy,
          active_sessions: sessionsByBackend.get(b.id) ?? 0,
          ...(b.modality !== undefined ? { modality: b.modality } : {}),
          ...(b.pin_only !== undefined ? { pin_only: b.pin_only } : {}),
          ...(b.expected_build !== undefined ? { expected_build: b.expected_build } : {}),
        };
        return info;
      }),
    );
    return results;
  };

  // ── qwen_sessions (live overview) ──────────────────────────

  const qwen_sessions: ToolHandlers["qwen_sessions"] = async () => {
    const out: SessionInfo[] = [];
    for (const [task_id, pooled] of pool.sessions) {
      const real = pooled as unknown as QwenSession;
      out.push({
        task_id,
        backend_id: pooled.backend.id,
        state: real.state,
        last_polled_at: pooled.last_polled_at,
        turns_completed: real.turns_completed,
        budget: real.budgetStats(),
      });
    }
    return out;
  };

  // ── qwen_oneshot (stateless dispatch, RDR-002 v0.8 amendment) ──
  //
  // Single-turn wrapper around spawn + poll-until-done + optional
  // JSON.parse + stop. The schema-aware return shape exists to drop
  // into nexus operator dispatch as a Qwen alternative to `claude -p
  // --json-schema`. The supervisor itself does not run a full Ajv
  // validator; callers either rely on Qwen3.6's instruction-following
  // (system-prompt directive in session.ts) or post-validate.
  // Validation-failure retry is bounded by `max_attempts` so a model
  // that consistently emits prose doesn't burn budget infinitely.

  const ONESHOT_POLL_INTERVAL_MS = 250;

  const qwen_oneshot: ToolHandlers["qwen_oneshot"] = async (
    { task, opts },
    progress = NOOP_PROGRESS,
  ) => {
    const oneshot_start = Date.now();
    const timeout_ms = opts?.timeout_ms ?? 300_000;
    const max_attempts = Math.max(1, opts?.max_attempts ?? 1);
    // Strip the oneshot-specific fields before forwarding to qwen_spawn.
    const spawnOpts: Partial<SpawnOpts> = { ...opts };
    delete (spawnOpts as Record<string, unknown>)["timeout_ms"];
    delete (spawnOpts as Record<string, unknown>)["max_attempts"];
    delete (spawnOpts as Record<string, unknown>)["continuation_id"];

    // Thread resolution. If continuation_id is supplied, fetch prior
    // turns and prepend as a text prelude to the task. Always allocate
    // a thread id (new or existing) so the caller can chain on success.
    const thread = threads.resolve(opts?.continuation_id);
    const prelude = formatTextPrelude(thread.turns);
    const effective_task = prelude.length > 0 ? `${prelude}${task}` : task;
    const continuation_id = thread.id;

    let attempts = 0;
    let last_task_id = "";
    let last_state: import("./types.js").SessionState = "error";
    let last_result: string | undefined;
    let last_budget: import("./types.js").SessionBudgetStats | undefined;
    let last_error: OneshotResult["error"];

    while (attempts < max_attempts) {
      attempts++;
      progress({
        progress: attempts - 1,
        total: max_attempts,
        message: `attempt ${attempts}/${max_attempts}: spawning`,
      });

      const spawn = await qwen_spawn({ task: effective_task, opts: spawnOpts });
      if ("error" in spawn) {
        last_error = { code: "session_error", message: spawn.error.message };
        break;
      }
      last_task_id = spawn.task_id;

      // Per-attempt timeout origin. NOT to be confused with
      // `oneshot_start` (function-scope, total wall-clock for elapsed_ms).
      const attempt_start = Date.now();
      // Poll until idle/complete/error/timeout.
      let polled: PollResult;
      // eslint-disable-next-line no-constant-condition
      while (true) {
        polled = await qwen_poll({ task_id: last_task_id, opts: {} }) as PollResult;
        last_state = polled.state;
        last_budget = polled.budget;

        if (polled.state === "idle" || polled.state === "complete") {
          last_result = polled.last_message;
          break;
        }
        if (polled.state === "error") {
          last_error = {
            code: "session_error",
            message: polled.error?.message ?? "session aborted without message",
          };
          break;
        }
        if (Date.now() - attempt_start > timeout_ms) {
          last_error = {
            code: "timeout",
            message: `oneshot timed out after ${timeout_ms}ms (state=${polled.state})`,
          };
          break;
        }
        await new Promise((resolve) => setTimeout(resolve, ONESHOT_POLL_INTERVAL_MS));
      }

      // Always stop the session — oneshot is stateless by contract.
      await qwen_stop({ task_id: last_task_id });

      if (last_error?.code === "session_error" || last_error?.code === "timeout") {
        // Don't retry on session errors / timeouts; those are real failures
        // and retrying is expensive.
        break;
      }

      // Idle/complete reached. If schema requested, try to parse.
      if (last_result === undefined || last_result === "") {
        last_error = { code: "no_result", message: "session ended with no assistant message" };
        break; // retrying won't help if model produced nothing
      }
      // Qwen CLI passes upstream HTTP failures through to stdout as
      // "[API Error: ...]" / "[Stream Error: ...]" / "[Tool Error: ...]"
      // and exits 0. Without detecting these we'd report ok:true with an
      // error string as the answer. Don't retry — upstream failures
      // (auth, model not loaded, server-side config) won't self-heal in
      // the next 30 s and retrying burns tokens.
      const upstream = matchUpstreamCliError(last_result);
      if (upstream !== undefined) {
        last_error = { code: "upstream_api_error", message: upstream };
        break;
      }
      if (spawnOpts.json_schema === undefined) {
        // No schema requested → success on first reach.
        threads.append(continuation_id, { role: "user", content: task });
        threads.append(continuation_id, { role: "assistant", content: last_result });
        return {
          ok: true,
          task_id: last_task_id,
          attempts,
          state: last_state,
          result: last_result,
          ...(last_budget !== undefined ? { budget: last_budget } : {}),
          elapsed_ms: Date.now() - oneshot_start,
          continuation_id,
          ...(thread.was_reset ? { continuation_reset: true } : {}),
        };
      }
      // Defensive: Qwen3.6 frequently wraps schema-conforming JSON in
      // markdown code fences (```json ... ```) despite the system-prompt
      // directive. Strip them before JSON.parse — the content is right;
      // it's just wearing a jacket. Observed in v0.8.0 bench (5/5 cases).
      const stripped = stripCodeFences(last_result);
      try {
        const parsed = JSON.parse(stripped);
        threads.append(continuation_id, { role: "user", content: task });
        threads.append(continuation_id, { role: "assistant", content: last_result });
        return {
          ok: true,
          task_id: last_task_id,
          attempts,
          state: last_state,
          result: last_result,
          parsed,
          ...(last_budget !== undefined ? { budget: last_budget } : {}),
          elapsed_ms: Date.now() - oneshot_start,
          continuation_id,
          ...(thread.was_reset ? { continuation_reset: true } : {}),
        };
      } catch (err) {
        last_error = {
          code: "validation_failed",
          message: `JSON.parse failed: ${err instanceof Error ? err.message : String(err)}`,
        };
        // fall through to retry (if attempts remain)
      }
    }

    // Exhausted attempts or hit a terminal error. We do NOT append
    // failed turns to the thread — there's no useful "assistant" turn
    // to carry forward — but we still emit the continuation_id so the
    // caller can chain another attempt or recover the thread.
    return {
      ok: false,
      task_id: last_task_id,
      attempts,
      state: last_state,
      ...(last_result !== undefined ? { result: last_result } : {}),
      ...(last_error !== undefined ? { error: last_error } : {}),
      ...(last_budget !== undefined ? { budget: last_budget } : {}),
      elapsed_ms: Date.now() - oneshot_start,
      continuation_id,
    };
  };

  // ── qwen_oneshot_vision (multimodal direct-HTTP dispatch) ──
  //
  // Bypasses the SDK / Qwen CLI subprocess entirely. POSTs OpenAI-compat
  // multimodal content arrays directly to a backend's /v1/chat/completions.
  // The chosen backend must be running llama-server with --mmproj loaded
  // or the call fails with backend_no_mmproj.

  const qwen_oneshot_vision: ToolHandlers["qwen_oneshot_vision"] = async (
    { task, images, opts },
    progress = NOOP_PROGRESS,
  ) => {
    if (shuttingDown) {
      return {
        ok: false,
        elapsed_ms: 0,
        backend_id: "",
        error: { code: "backend_error", message: "supervisor shutting down" },
      };
    }
    if (!Array.isArray(images) || images.length === 0) {
      return {
        ok: false,
        elapsed_ms: 0,
        backend_id: "",
        error: {
          code: "backend_error",
          message: "qwen_oneshot_vision requires at least one image",
        },
      };
    }

    // Vision requires a backend whose loaded model can accept image
    // inputs (llama-server with --mmproj). Route by modality directly
    // rather than through chooseBackend (which targets text chat).
    // See bead qwen-coprocessor-stack-w63.
    //
    // RDR-007 M2=NO: no `taskKind` is threaded here, so the `schemaSynth`
    // exclude is NOT evaluated on the dedicated vision path even when
    // `opts.json_schema` is set. The sole multimodal backend (vision-mac) is
    // MLX (no_schema); excluding it would fail the request rather than degrade
    // it, and vision callers are expected to pin. The schema is silently
    // dropped by MLX, as pre-RDR-007. (The qwen_chat multimodal FALLBACK does
    // thread schemaSynth and so DOES exclude vision-mac — see qwen_chat.)
    const backend = await chooseBackendByModality(
      pool.backends,
      "multimodal",
      opts?.backend,
    );
    if (!backend) {
      return {
        ok: false,
        elapsed_ms: 0,
        backend_id: "",
        error: {
          code: "backend_error",
          message: opts?.backend
            ? `no backend matches pin "${opts.backend}"`
            : "no multimodal backends configured (need modality:'multimodal')" +
              pinOnlyHint(pool.backends, "opts.backend", ["multimodal"]),
        },
      };
    }
    // Pin bypasses the modality filter in chooseBackendByModality so the
    // caller's authority is respected — but for vision the upstream will
    // fail with the misleading "image input is not supported" hint
    // (surfaced as backend_no_mmproj after a roundtrip). Reject the
    // mismatch upfront with a specific code. Matches the
    // qwen_embed/qwen_rerank pattern at the equivalent sites below.
    if (opts?.backend !== undefined && (backend.modality ?? "text") !== "multimodal") {
      return {
        ok: false,
        elapsed_ms: 0,
        backend_id: backend.id,
        error: {
          code: "wrong_modality",
          message: `backend "${backend.id}" has modality=${backend.modality ?? "text"}, not 'multimodal'`,
        },
      };
    }

    const dispatchOpts: VisionOneshotOpts = { ...opts };
    delete (dispatchOpts as { backend?: unknown }).backend;
    delete (dispatchOpts as { continuation_id?: unknown }).continuation_id;

    // Thread resolution. continuation_id is optional; either way we
    // allocate one and return it on success.
    const thread = threads.resolve(opts?.continuation_id);
    const prior_messages = formatChatPrelude(thread.turns);
    const continuation_id = thread.id;

    progress({ progress: 0, total: 1, message: `dispatching to ${backend.id}` });
    const result = await dispatchVisionOneshot(
      backend,
      task,
      images,
      dispatchOpts,
      prior_messages,
    );
    progress({
      progress: 1,
      total: 1,
      message: result.ok ? "done" : `error: ${result.error?.code}`,
    });

    if (result.ok && typeof result.result === "string") {
      threads.append(continuation_id, {
        role: "user",
        content: task,
        had_images: true,
      });
      threads.append(continuation_id, {
        role: "assistant",
        content: result.result,
      });
    }
    return {
      ...result,
      continuation_id,
      ...(thread.was_reset ? { continuation_reset: true } : {}),
    };
  };

  // ── qwen_embed / qwen_rerank / qwen_tokenize ────────────────
  //
  // All three bypass the SDK and POST directly to llama-server
  // endpoints. Embed and rerank require backends declared with the
  // corresponding modality; tokenize accepts any text/multimodal
  // backend (the tokenizer is colocated with the loaded model).

  // ── qwen_chat (direct text chat dispatch, bead 5h5) ─────────
  //
  // The text twin of qwen_oneshot_vision: POSTs straight to
  // /v1/chat/completions, bypassing the SDK / qwen-code agentic harness.
  // Fast + crash-free for operator dispatch. Routes to a 'text' backend
  // (multimodal as fallback), honouring an opts.backend pin.

  const qwen_chat: ToolHandlers["qwen_chat"] = async ({ task, opts }) => {
    const elapsed_start = Date.now();
    if (shuttingDown) {
      return {
        ok: false,
        elapsed_ms: 0,
        backend_id: "",
        error: { code: "backend_error", message: "supervisor shutting down" },
      };
    }
    if (typeof task !== "string" || task.length === 0) {
      return {
        ok: false,
        elapsed_ms: 0,
        backend_id: "",
        error: { code: "backend_error", message: "task must be a non-empty string" },
      };
    }
    refreshPoolBackends(pool);
    // Direct chat runs on any chat-capable model; route to a 'text'
    // backend, falling back to 'multimodal' (a vision model also serves
    // text). Honour an explicit pin verbatim. No agentic harness, so —
    // unlike qwen_oneshot — this does NOT crash coder-box (bead 081).
    // Resolution precedence: explicit id pin > explicit role > default
    // (text, multimodal fallback). Role is the operator's explicit routing
    // lever (bead k8j): e.g. role="general"/"reasoning" → the 35B,
    // role="code" → the Coder-Next pool, without hardcoding backend ids.
    let backend: import("./types.js").Backend | null = null;
    if (opts?.backend !== undefined) {
      backend = pool.backends.find((b) => b.id === opts.backend) ?? null;
    } else if (opts?.role !== undefined && opts.role !== "") {
      // NOTE (RDR-007): the role path does NOT evaluate AgentProvider.excludes
      // (chooseBackendByRole passes kind=null to select()) — role is a soft
      // routing hint, not a capability gate. So a backend tagged e.g.
      // excludes:["schemaSynth"] in P2 remains reachable via role routing, the
      // same way an explicit opts.backend pin bypasses excludes. If qwen_chat
      // ever carries json_schema, the exclude would NOT fire on this path.
      backend = await chooseBackendByRole(pool.backends, opts.role);
    } else {
      // RDR-007 P2: a json_schema chat is a `schemaSynth` task, so classify and
      // thread the kind into modality selection — this excludes `no_schema`
      // (MLX) backends from the UNPINNED text/multimodal path (the rot the guard
      // closes). Only pass `opts` when json_schema is present: classifyTask reads
      // a bare `{opts:{}}` as the AGENTIC surface (→ agenticLoop); qwen_chat is a
      // chat surface, so absent a schema we classify via modality (→ chat).
      const kind = classifyTask(
        opts?.json_schema !== undefined
          ? { opts: { json_schema: opts.json_schema } }
          : { modality: "text" },
      );
      backend =
        (await chooseBackendByModality(pool.backends, "text", undefined, getCachedHealth, kind)) ??
        (await chooseBackendByModality(pool.backends, "multimodal", undefined, getCachedHealth, kind));
    }
    if (!backend) {
      return {
        ok: false,
        elapsed_ms: Date.now() - elapsed_start,
        backend_id: "",
        error: {
          code: "backend_error",
          message: opts?.backend
            ? `no backend matches pin "${opts.backend}"`
            : opts?.role
              ? `no healthy backend advertises role "${opts.role}"`
              : "no healthy text/multimodal backend available" +
                pinOnlyHint(pool.backends, "opts.backend or opts.role"),
        },
      };
    }

    const dispatchOpts: ChatOpts = { ...opts };
    delete (dispatchOpts as { backend?: unknown }).backend;
    delete (dispatchOpts as { role?: unknown }).role;
    delete (dispatchOpts as { continuation_id?: unknown }).continuation_id;

    const thread = threads.resolve(opts?.continuation_id);
    const prior_messages = formatChatPrelude(thread.turns);
    const continuation_id = thread.id;

    const result = await dispatchChat(backend, task, dispatchOpts, prior_messages);

    if (result.ok && typeof result.result === "string") {
      threads.append(continuation_id, { role: "user", content: task });
      threads.append(continuation_id, { role: "assistant", content: result.result });
    }
    return {
      ...result,
      continuation_id,
      ...(thread.was_reset ? { continuation_reset: true } : {}),
    };
  };

  const qwen_embed: ToolHandlers["qwen_embed"] = async ({ texts, opts }) => {
    const elapsed_start = Date.now();
    if (!Array.isArray(texts) || texts.length === 0) {
      return {
        ok: false,
        elapsed_ms: 0,
        backend_id: "",
        error: { code: "backend_error", message: "texts must be a non-empty array" },
      };
    }
    refreshPoolBackends(pool);
    const backend = await chooseBackendByModality(
      pool.backends,
      "embedding",
      opts?.backend,
    );
    if (!backend) {
      return {
        ok: false,
        elapsed_ms: Date.now() - elapsed_start,
        backend_id: "",
        error: {
          code: "backend_error",
          message: opts?.backend
            ? `no backend matches pin "${opts.backend}"`
            : "no backend declared with modality='embedding'" +
              pinOnlyHint(pool.backends, "opts.backend", ["embedding"]),
        },
      };
    }
    if (opts?.backend !== undefined && (backend.modality ?? "text") !== "embedding") {
      return {
        ok: false,
        elapsed_ms: Date.now() - elapsed_start,
        backend_id: backend.id,
        error: {
          code: "wrong_modality",
          message: `backend "${backend.id}" has modality=${backend.modality ?? "text"}, not 'embedding'`,
        },
      };
    }
    const dispatchOpts: EmbedOpts = { ...opts };
    delete (dispatchOpts as { backend?: unknown }).backend;
    return dispatchEmbed(backend, texts, dispatchOpts);
  };

  const qwen_rerank: ToolHandlers["qwen_rerank"] = async ({
    query,
    documents,
    opts,
  }) => {
    const elapsed_start = Date.now();
    if (typeof query !== "string" || query.length === 0) {
      return {
        ok: false,
        elapsed_ms: 0,
        backend_id: "",
        error: { code: "backend_error", message: "query must be a non-empty string" },
      };
    }
    if (!Array.isArray(documents) || documents.length === 0) {
      return {
        ok: false,
        elapsed_ms: 0,
        backend_id: "",
        error: {
          code: "backend_error",
          message: "documents must be a non-empty array",
        },
      };
    }
    refreshPoolBackends(pool);
    const backend = await chooseBackendByModality(
      pool.backends,
      "rerank",
      opts?.backend,
    );
    if (!backend) {
      return {
        ok: false,
        elapsed_ms: Date.now() - elapsed_start,
        backend_id: "",
        error: {
          code: "backend_error",
          message: opts?.backend
            ? `no backend matches pin "${opts.backend}"`
            : "no backend declared with modality='rerank'" +
              pinOnlyHint(pool.backends, "opts.backend", ["rerank"]),
        },
      };
    }
    if (opts?.backend !== undefined && (backend.modality ?? "text") !== "rerank") {
      return {
        ok: false,
        elapsed_ms: Date.now() - elapsed_start,
        backend_id: backend.id,
        error: {
          code: "wrong_modality",
          message: `backend "${backend.id}" has modality=${backend.modality ?? "text"}, not 'rerank'`,
        },
      };
    }
    const dispatchOpts: RerankOpts = { ...opts };
    delete (dispatchOpts as { backend?: unknown }).backend;
    return dispatchRerank(backend, query, documents, dispatchOpts);
  };

  const qwen_tokenize: ToolHandlers["qwen_tokenize"] = async ({ content, opts }) => {
    const elapsed_start = Date.now();
    if (typeof content !== "string") {
      return {
        ok: false,
        elapsed_ms: 0,
        backend_id: "",
        error: { code: "backend_error", message: "content must be a string" },
      };
    }
    refreshPoolBackends(pool);
    // Tokenize accepts any text/multimodal backend. Honour pin; otherwise
    // try 'text', then 'multimodal'. We do NOT route to embedding /
    // rerank backends — their tokenizer endpoint may be disabled
    // depending on llama-server build flags.
    let backend: import("./types.js").Backend | null = null;
    if (opts?.backend !== undefined) {
      backend = pool.backends.find((b) => b.id === opts.backend) ?? null;
    } else {
      // Exclude no_tokenize backends (MLX/non-llama.cpp lack /tokenize → 404).
      // Tokenizers are model-specific, so we only do this for UNPINNED routing;
      // an explicit pin is honoured verbatim. See bead id7.
      const tokPool = pool.backends.filter((b) => b.no_tokenize !== true);
      backend =
        (await chooseBackendByModality(tokPool, "text")) ??
        (await chooseBackendByModality(tokPool, "multimodal"));
    }
    if (!backend) {
      return {
        ok: false,
        elapsed_ms: Date.now() - elapsed_start,
        backend_id: "",
        error: {
          code: "backend_error",
          message: opts?.backend
            ? `no backend matches pin "${opts.backend}"`
            : "no healthy text/multimodal backend with /tokenize available" +
              pinOnlyHint(pool.backends.filter((b) => b.no_tokenize !== true), "opts.backend"),
        },
      };
    }
    const dispatchOpts: TokenizeOpts = { ...opts };
    delete (dispatchOpts as { backend?: unknown }).backend;
    return dispatchTokenize(backend, content, dispatchOpts);
  };

  // ── qwen_extensions (read-only listing) ────────────────────

  const qwen_extensions: ToolHandlers["qwen_extensions"] = async () => {
    if (!pool.qwenRealBin) {
      log.warn(
        { event_type: "qwen_extensions_no_bin" },
        "qwen_extensions called but pool.qwenRealBin is unset; returning empty list",
      );
      return [];
    }
    try {
      return await listInstalledExtensions(pool.qwenRealBin);
    } catch (err) {
      log.warn(
        { event_type: "qwen_extensions_exec_failed", err: err instanceof Error ? err.message : String(err) },
        "qwen extensions list shell-out failed",
      );
      return [];
    }
  };

  // ── qwen_reload_extensions ─────────────────────────────────
  //
  // RDR-002 amendment 2026-05-09: ungated. Single-operator stdio
  // supervisor; the prior QWEN_ADMIN_TOOLS gate solved a
  // multi-tenant-untrusted-client problem we don't have. Available
  // whenever a cache was wired into createToolHandlers (production
  // main() always wires one).

  let qwen_reload_extensions: ToolHandlers["qwen_reload_extensions"] | undefined;
  if (installedExtensionsCache !== undefined) {
    qwen_reload_extensions = async () => {
      const newSet = await installedExtensionsCache.reload();
      const names = Array.from(newSet);
      log.info(
        { event_type: "extensions_reloaded", size: names.length },
        "installed-extensions cache reloaded",
      );
      return { size: names.length, names };
    };
  }

  // ── qwen_extension_install / remove / enable / disable / update ──
  //
  // Tool-shape decision (bead 3su.14, recorded per its explicit
  // requirement — reject/choose named, not defaulted silently):
  //
  //   CHOSEN: one MCP tool per verb — qwen_extension_install,
  //   qwen_extension_remove, qwen_extension_enable,
  //   qwen_extension_disable, qwen_extension_update. Singular
  //   "extension" distinguishes them from the existing plural
  //   qwen_extensions (read-only listing) and qwen_reload_extensions
  //   (cache reload) tools.
  //
  //   REJECTED: a single action-multiplexed tool (e.g.
  //   qwen_extension_manage with an `action` enum + a discriminated-
  //   union args shape covering all five verbs). Rejected because:
  //     (a) ToolAnnotations (readOnlyHint/destructiveHint/
  //         idempotentHint/openWorldHint) are per-TOOL, not per-call.
  //         A multiplexed tool could only carry one blanket annotation
  //         set covering the WORST case across every action —
  //         destructiveHint would have to read true even for enable/
  //         disable, which are actually non-destructive and idempotent.
  //         Five tools let each carry the annotations that actually
  //         describe it (see the registration block in main() for the
  //         concrete per-verb sets) — the same "reduce the surface,
  //         improve selection precision" argument RDR-002 already makes
  //         for per-session extension loadouts, applied to tool shape.
  //     (b) Discoverability: five small, precisely-typed Zod shapes are
  //         easier for Claude to pick correctly than one tool whose
  //         schema is a big discriminated union the caller must also
  //         get right on top of picking the tool itself.
  //     (c) No real schema-size saving: a single multiplexed tool would
  //         still need five internal branches, so multiplexing buys
  //         nothing here that isn't paid back in per-tool clarity.
  //
  // Every mutation handler is gated on `installedExtensionsCache !==
  // undefined` (mirrors qwen_reload_extensions above) because every one
  // must reload that cache on success. A mutation's own exec failure
  // (ExtensionLifecycleError, or any other exec-boundary error) is
  // translated to the wire error envelope; a reload failure AFTER an
  // already-successful mutation is logged and swallowed rather than
  // turning a real success into a reported failure — the extension WAS
  // installed/removed/enabled/disabled/updated; only the cache's view
  // of it is stale until the next reload.

  function extensionErrorEnvelope(err: unknown): { error: { code: string; message: string } } {
    if (err instanceof ExtensionLifecycleError) {
      return { error: { code: err.code, message: err.message } };
    }
    return {
      error: {
        code: "exec_failed",
        message: err instanceof Error ? err.message : String(err),
      },
    };
  }

  let qwen_extension_install: ToolHandlers["qwen_extension_install"] | undefined;
  let qwen_extension_remove: ToolHandlers["qwen_extension_remove"] | undefined;
  let qwen_extension_enable: ToolHandlers["qwen_extension_enable"] | undefined;
  let qwen_extension_disable: ToolHandlers["qwen_extension_disable"] | undefined;
  let qwen_extension_update: ToolHandlers["qwen_extension_update"] | undefined;

  if (installedExtensionsCache !== undefined) {
    const cache = installedExtensionsCache;

    const reloadCacheOrWarn = async (context: string): Promise<void> => {
      try {
        await cache.reload();
      } catch (err) {
        log.warn(
          {
            event_type: "extensions_cache_reload_failed",
            context,
            err: err instanceof Error ? err.message : String(err),
          },
          "installed-extensions cache reload failed after a successful mutation",
        );
      }
    };

    qwen_extension_install = async ({ source }) => {
      try {
        const result = await installExtension(pool.qwenRealBin, source);
        await reloadCacheOrWarn("install");
        return result;
      } catch (err) {
        return extensionErrorEnvelope(err);
      }
    };

    qwen_extension_remove = async ({ name }) => {
      try {
        // installedNames is required by uninstallExtension (bead 3su.16
        // code-review remediation) — cache.get() is always in scope here
        // since this handler only exists when a cache was wired in.
        const result = await uninstallExtension(pool.qwenRealBin, name, cache.get());
        await reloadCacheOrWarn("remove");
        return result;
      } catch (err) {
        return extensionErrorEnvelope(err);
      }
    };

    qwen_extension_enable = async ({ name, scope }) => {
      try {
        const opts: { scope?: string } = {};
        if (scope !== undefined) opts.scope = scope;
        const result = await enableExtension(pool.qwenRealBin, name, cache.get(), opts);
        await reloadCacheOrWarn("enable");
        return result;
      } catch (err) {
        return extensionErrorEnvelope(err);
      }
    };

    qwen_extension_disable = async ({ name, scope }) => {
      try {
        const opts: { scope?: string } = {};
        if (scope !== undefined) opts.scope = scope;
        const result = await disableExtension(pool.qwenRealBin, name, cache.get(), opts);
        await reloadCacheOrWarn("disable");
        return result;
      } catch (err) {
        return extensionErrorEnvelope(err);
      }
    };

    qwen_extension_update = async ({ names }) => {
      try {
        const installed = await listInstalledExtensions(pool.qwenRealBin);
        const result = await updateExtensions(pool.qwenRealBin, installed, names ?? "all");
        if (result.items.some((item) => item.status === "updated")) {
          await reloadCacheOrWarn("update");
        }
        return result;
      } catch (err) {
        return extensionErrorEnvelope(err);
      }
    };
  }

  return {
    qwen_spawn,
    qwen_poll,
    qwen_send,
    qwen_stop,
    qwen_backends,
    qwen_sessions,
    qwen_oneshot,
    qwen_oneshot_vision,
    qwen_chat,
    qwen_embed,
    qwen_rerank,
    qwen_tokenize,
    qwen_extensions,
    ...(qwen_reload_extensions !== undefined ? { qwen_reload_extensions } : {}),
    ...(qwen_extension_install !== undefined ? { qwen_extension_install } : {}),
    ...(qwen_extension_remove !== undefined ? { qwen_extension_remove } : {}),
    ...(qwen_extension_enable !== undefined ? { qwen_extension_enable } : {}),
    ...(qwen_extension_disable !== undefined ? { qwen_extension_disable } : {}),
    ...(qwen_extension_update !== undefined ? { qwen_extension_update } : {}),
    isShuttingDown: () => shuttingDown,
    __setShuttingDown: (v: boolean) => { shuttingDown = v; },
  };
}

// ─────────────────────────────────────────────────────────────────
// MCP server wiring (production entrypoint)

/**
 * Build a ProgressEmitter bound to the current MCP request. When the
 * client supplied a `_meta.progressToken`, emitted events are forwarded
 * as `notifications/progress`. When no token is present (the common
 * case for non-streaming clients), every call is a no-op.
 *
 * The MCP SDK's `extra.sendNotification` is shaped to accept the
 * `notifications/progress` schema; we widen `extra` to `unknown` and
 * narrow inside to keep this helper agnostic of the SDK's exact
 * RequestHandlerExtra type (which changes across minor versions).
 */
function makeProgressEmitter(extra: unknown): ProgressEmitter {
  const x = extra as {
    _meta?: { progressToken?: string | number };
    sendNotification?: (n: unknown) => Promise<void> | void;
  } | undefined;
  const token = x?._meta?.progressToken;
  if (token === undefined || typeof x?.sendNotification !== "function") {
    return NOOP_PROGRESS;
  }
  const send = x.sendNotification.bind(x);
  return ({ progress, total, message }) => {
    try {
      void send({
        method: "notifications/progress",
        params: {
          progressToken: token,
          progress,
          ...(total !== undefined ? { total } : {}),
          ...(message !== undefined ? { message } : {}),
        },
      });
    } catch {
      // Progress notifications are best-effort; never let an emission
      // failure abort the underlying tool call.
    }
  };
}

async function main(): Promise<void> {
  log.info("qwen-agent-server starting");

  // RDR-002 §The wrapper-script bridge — fail-fast at startup if the
  // real qwen binary cannot be located. An operator who hasn't installed
  // Qwen Code can't recover later by registering more sessions; only
  // by fixing the install. Resolve once here and stash on the pool.
  const qwenRealBin = resolveQwenRealBin(process.env);
  const wrapperPath = resolveWrapperPath();
  log.info(
    { qwen_real_bin: qwenRealBin, wrapper_path: wrapperPath },
    "extension bridge resolved",
  );

  // Bead yrv7 (design risk 4): say once if the bridged qwen-code binary is outside
  // the versions the agentic provider pin was tested on. Async, bounded, advisory.
  void checkQwenCliVersion(qwenRealBin);

  // Prime the installed-extensions cache once at startup. Exec errors
  // propagate; unparseable output degrades to an empty cache + warn
  // (RDR-002 audit-note #4 — no hard-brick on routine SDK output drift).
  const installedExtensionsCache = await createInstalledExtensionsCache(qwenRealBin);
  log.info(
    { event_type: "extensions_cache_loaded", size: installedExtensionsCache.size() },
    "installed-extensions cache primed",
  );

  const pool = createPool({ qwenRealBin, wrapperPath });
  // Bead yrv7: remove per-spawn qwen-code settings directories that a supervisor
  // killed without cleanup left in the temp dir (own prefix, dead pid only).
  sweepAgenticSettingsDirs();
  // Per-session settings from the human-operated settings page (bead 9sm2).
  // In memory only. Everything the model can reach gets the read-only `view`;
  // the `writer` goes to the settings page and nowhere else.
  const sessionSettings = createSessionSettings();
  const handlers = createToolHandlers(pool, installedExtensionsCache, undefined, sessionSettings.view);
  const settingsPage = createSettingsPage({
    view: sessionSettings.view,
    writer: sessionSettings.writer,
    loadProviders: loadAgentProviders,
    listBackends: async () => {
      refreshPoolBackends(pool);
      return toSettingsBackendRows(pool.backends, getCachedHealth);
    },
    installedExtensions: () => [...installedExtensionsCache.get()].sort(),
  });

  const mcpServer = new McpServer({
    name: "qwen-agent-server",
    version: SUPERVISOR_VERSION,
  });

  // ── Register tools with Zod schemas ───────────────────────

  mcpServer.registerTool(
    "qwen_spawn",
    {
      description: "Spawn a new Qwen Code session. Returns task_id and chosen_backend immediately; inference runs async.",
      inputSchema: {
        task: z.string().min(1, "task must be non-empty").describe("The task/prompt to run"),
        opts: qwenSpawnOptsSchema,
      },
    },
    async (args) => {
      const spawnOpts = applyCodeIntel(buildSpawnOptsFromRaw(args.opts));
      const result = await handlers.qwen_spawn({ task: args.task, opts: spawnOpts });
      return toWireResult(result);
    },
  );

  mcpServer.registerTool(
    "qwen_poll",
    {
      description: "Poll a session for events and current state. Pass opts.since as the previous latest_event_id for incremental reads.",
      inputSchema: {
        task_id: z.string().describe("Session task ID returned by qwen_spawn"),
        opts: z.object({
          since: z.string().optional().describe("Event cursor: only return events with id > since"),
          max_events: z.number().int().positive().optional().describe("Cap on events per call (default 16)"),
        }).optional(),
      },
      annotations: { readOnlyHint: true },
    },
    async (args) => {
      const pollOpts: PollOpts = {};
      if (args.opts?.since !== undefined) pollOpts.since = args.opts.since;
      if (args.opts?.max_events !== undefined) pollOpts.max_events = args.opts.max_events;
      const result = await handlers.qwen_poll({
        task_id: args.task_id,
        opts: pollOpts,
      });
      return toWireResult(result);
    },
  );

  mcpServer.registerTool(
    "qwen_send",
    {
      description: "Push the next user message into a running or idle session. Wakes idle sessions for the next turn.",
      inputSchema: {
        task_id: z.string().describe("Session task ID"),
        message: z.string().min(1, "message must be non-empty").describe("The answer or message to deliver"),
      },
    },
    async (args) => {
      const result = await handlers.qwen_send(args);
      return toWireResult(result);
    },
  );

  mcpServer.registerTool(
    "qwen_stop",
    {
      description: "Stop and remove a session. Idempotent — stopping an unknown task_id returns { ack: false }.",
      inputSchema: {
        task_id: z.string().describe("Session task ID to stop"),
      },
    },
    async (args) => {
      const result = await handlers.qwen_stop(args);
      return toWireResult(result);
    },
  );

  mcpServer.registerTool(
    "qwen_backends",
    {
      description: "List configured backends and their cached health status.",
      inputSchema: {},
      annotations: { readOnlyHint: true },
    },
    async (_args) => {
      const result = await handlers.qwen_backends({});
      return toWireResult(result);
    },
  );

  mcpServer.registerTool(
    "qwen_extensions",
    {
      description: "List installed Qwen Code extensions with version, path, source, enabled state, and declared commands/skills/agents/MCP servers. Read-only.",
      inputSchema: {},
      annotations: { readOnlyHint: true },
    },
    async (_args) => {
      const result = await handlers.qwen_extensions({});
      return toWireResult(result);
    },
  );

  mcpServer.registerTool(
    "qwen_sessions",
    {
      description: "List live sessions in the pool with state, last-polled timestamp, turns completed, and live budget counters. Read-only operator overview.",
      inputSchema: {},
      annotations: { readOnlyHint: true },
    },
    async (_args) => {
      const result = await handlers.qwen_sessions({});
      return toWireResult(result);
    },
  );

  mcpServer.registerTool(
    "qwen_oneshot",
    {
      description: "Stateless single-turn dispatch: spawn → wait until idle → optional JSON parse + retry → stop → return. Schema-aware where opts.json_schema is supplied. Drop-in shape for nexus operator dispatch as a Qwen alternative to `claude -p --json-schema`.",
      inputSchema: {
        task: z.string().describe("Prompt for the inner Qwen"),
        opts: qwenSpawnOptsSchema.unwrap().extend({
          timeout_ms: z.number().int().positive().optional().describe("Per-attempt hard limit in ms; default 300000. Note: with max_attempts > 1 the returned OneshotResult.elapsed_ms (total wall-clock across all attempts) can exceed this; do not use elapsed_ms > timeout_ms as a timeout signal."),
          max_attempts: z.number().int().positive().optional().describe("Retry on JSON-parse failure; default 1"),
          continuation_id: z.string().optional().describe("Thread id returned by a prior call's OneshotResult.continuation_id; the supervisor prepends prior turns to this task. Omit for a fresh thread. Threads live in-process only (3h TTL, 20-turn cap, no cross-process persistence). The returned continuation_id is always present so callers can chain — even on failure."),
        }).optional(),
      },
    },
    async (args, extra) => {
      const baseOpts = applyCodeIntel(buildSpawnOptsFromRaw(args.opts));
      const oneshotOpts: Partial<SpawnOpts> & { timeout_ms?: number; max_attempts?: number; continuation_id?: string } = { ...baseOpts };
      if (args.opts?.timeout_ms !== undefined) oneshotOpts.timeout_ms = args.opts.timeout_ms;
      if (args.opts?.max_attempts !== undefined) oneshotOpts.max_attempts = args.opts.max_attempts;
      if (args.opts?.continuation_id !== undefined) oneshotOpts.continuation_id = args.opts.continuation_id;
      const progress = makeProgressEmitter(extra);
      const result = await handlers.qwen_oneshot(
        { task: args.task, opts: oneshotOpts },
        progress,
      );
      return toWireResult(result);
    },
  );

  // ── qwen_settings (bead 9sm2) ──
  //
  // Read-only: returns the settings page URL + current effective settings. It
  // cannot change them; only the page's HTTP POST can (see settings-page.ts).
  registerSettingsTool(mcpServer, settingsPage);

  // ── qwen_dispatch (RDR-008 P2) ──
  //
  // The agentic-dispatch operator: resolve a dispatcher from the P1 registry,
  // run a one-shot task in the caller-supplied worktree, return AgentResult.
  // base_commit is explicit at this boundary and threaded to the git-diff
  // harvester (which always diffs vs base, never HEAD; source-only). The registry is built
  // per-call because base_commit is per-call (see dispatch-registry.ts).
  mcpServer.registerTool(
    "qwen_dispatch",
    {
      description: "Agentic dispatch (RDR-008/009/010): OPT-IN PER SESSION — the supervisor must have been started with QWEN_DISPATCH_ENABLE=1, or the user must have enabled it on this session's settings page (tool qwen_settings, skill /qwen-stack:dispatch), or this returns error code dispatch_not_enabled. Run a one-shot agentic task on a local-Qwen agent, return {artifacts: Artifact[], turns, outcome, cost} (artifacts kinds: patch|value|entity|tier). base_commit is required. Select `harvest` (default 'patch'): 'patch' = the source git-diff (coding runs; the git-diff harvester diffs base_commit, never HEAD, source-only); 'value' = the leaf's structured finalMessage as one {kind:'value'} (non-code leaves, e.g. a planner returning JSON); 'both' = git-diff + value. Resolves a dispatcher by the agent-cli provider's agentKind. Supply exactly ONE worktree spec: `worktree` (caller-supplied path; caller owns lifecycle) OR `repo` (owner/name; the executor materializes a per-instance worktree at base_commit and cleans it up). A write-authorised run that ends without changing the worktree gets one follow-up message; if it is still unchanged and did not reply NO_CHANGES_NEEDED the outcome is 'error'.",
      inputSchema: qwenDispatchInputShape,
    },
    async (args, extra) => {
      // Mirror the spawn-initiating tools' shutdown envelope (consistent error
      // surface; qwen_dispatch spawns a session under the hood).
      if (handlers.isShuttingDown()) {
        return toWireResult({
          error: { code: "shutting_down", message: "server is shutting down; cannot dispatch" },
        });
      }
      // Bead ht9: a dispatch runs for minutes, so emit MCP progress
      // notifications to defer the client's request timeout. No-op when the
      // client sent no progressToken (makeProgressEmitter returns NOOP_PROGRESS).
      const progress = makeProgressEmitter(extra);
      // RDR-010 P2: select the harvester from the `harvest` input (default
      // "patch" — coding runs unchanged). Resolved here at the tool layer and
      // injected; AgentTask / Dispatch stay untouched.
      //
      // Bead q5mj: the worktree the run edits is only known when the strategy
      // resolver below picks it (caller-supplied path, or the executor-managed
      // per-instance path). `effectiveWorktree` is filled there; the
      // `worktreeChanged` probe reads it lazily (the dispatcher only calls the
      // probe after the worktree is prepared). Undefined → true, fail open.
      let effectiveWorktree: string | undefined;
      const effects = makeSupervisorQwenSpawnEffects(
        {
          qwen_spawn: handlers.qwen_spawn,
          qwen_poll: handlers.qwen_poll,
          // The dispatch removes its session on every exit path (bead qad)
          // instead of leaving it idle/running until the periodic reaper sweep.
          qwen_stop: handlers.qwen_stop,
          // Bead q5mj: the one no-change nudge is delivered through qwen_send.
          qwen_send: handlers.qwen_send,
        },
        gitExtractPatch,
        {
          harvest: selectHarvester(args.harvest ?? "patch", gitExtractPatch),
          // Bead n8c: dispatch owns the worktree, so the agent gets write
          // authority unless the caller opts out (read-only value runs).
          writeAuthority: args.write_authority ?? true,
          // Bead ht9: the dispatcher emits start / in-flight / end progress.
          progress,
          // Bead q5mj: honest empty-run detection. Forwarded to the effects only
          // for a write-authorised run (makeSupervisorQwenSpawnEffects gates it).
          worktreeChanged: () =>
            effectiveWorktree === undefined
              ? Promise.resolve(true)
              : worktreeDiffersFromBase(effectiveWorktree, args.base_commit),
        },
      );
      // Worktree strategy selection (RDR-008 dps): `repo` → executor-managed
      // (shared bare mirror + per-instance worktree under the config dir, cleaned
      // up after); else caller-supplied `worktree`. The XOR is enforced in
      // runQwenDispatch.
      const wtCacheRoot = join(getConfigDir(), "worktrees", "cache");
      const wtWorkRoot = join(getConfigDir(), "worktrees", "work");
      try {
        const result = await runQwenDispatch(args, {
          // Settings-page value if set, else the env/config rules (bead 9sm2).
          ...settingsDispatchGates(sessionSettings.view, loadAgentProviders),
          backendIds: () => pool.backends.map((b) => b.id),
          resolveDispatch: (provider, baseCommit) =>
            createDefaultDispatcherRegistry({ qwenSpawn: effects, baseCommit }).resolve(provider),
          resolveWorktree: (input) => {
            if (input.repo !== undefined) {
              // Bead q5mj: the per-instance worktree path is deterministic given
              // the id, so record it here for the `worktreeChanged` probe before
              // prepare() materializes it.
              const instanceId = randomUUID();
              effectiveWorktree = worktreePath(instanceId, wtWorkRoot);
              return executorManagedWorktree({
                repo: input.repo,
                baseCommit: input.base_commit,
                instanceId,
                cacheRoot: wtCacheRoot,
                workRoot: wtWorkRoot,
                ...(input.repo_url !== undefined ? { repoUrl: input.repo_url } : {}),
              });
            }
            // runQwenDispatch enforces the repo-XOR-worktree invariant before
            // invoking this resolver, so worktree is defined here. Guard with the
            // typed error anyway rather than a `!` that silently relies on a
            // distant check.
            if (input.worktree === undefined) {
              throw new QwenDispatchError(
                "invalid_worktree_spec",
                `qwen_dispatch requires exactly one of "worktree" or "repo"; got neither.`,
              );
            }
            effectiveWorktree = input.worktree;
            return callerSuppliedWorktree(input.worktree);
          },
        });
        return toWireResult(result);
      } catch (err) {
        if (err instanceof QwenDispatchError) {
          return toWireResult({ error: { code: err.code, message: err.message } });
        }
        throw err;
      }
    },
  );

  // ── qwen_oneshot_vision MCP wire ──
  //
  // Direct-HTTP multimodal dispatch; bypasses the SDK because the SDK's
  // ContentBlock union has no ImageBlock. Backend must be running with
  // --mmproj loaded (see scripts/start-stack.sh and
  // scripts/launch-llama-vulkan.cmd in this repo for the launch shape).
  const visionImageInputSchema = z.union([
    z.object({
      path: z.string().describe("Filesystem path readable by the supervisor process."),
      mime: z.string().optional().describe("MIME type override; inferred from extension if omitted."),
    }),
    z.object({
      url: z.string().describe("http(s):// or data: URL passed through verbatim."),
    }),
    z.object({
      base64: z.string().describe("Raw base64-encoded image bytes (no data: prefix)."),
      mime: z.string().describe("MIME type, e.g. image/png, image/jpeg, image/webp."),
    }),
  ]);

  mcpServer.registerTool(
    "qwen_oneshot_vision",
    {
      description: "Stateless multimodal dispatch: image(s) + text → JSON-or-text response. Bypasses the SDK (which is text-only) and POSTs OpenAI-compat content arrays directly to a backend's /v1/chat/completions. The chosen backend must be running llama-server with --mmproj loaded; otherwise the call fails with error.code='backend_no_mmproj'.",
      inputSchema: {
        task: z.string().describe("Text prompt accompanying the image(s)."),
        images: z.array(visionImageInputSchema).min(1).describe("One or more images. Discriminated union of {path}, {url}, or {base64,mime}."),
        opts: z.object({
          json_schema: z.record(z.string(), z.unknown()).optional().describe("JSON Schema constraint; emitted as response_format.json_schema."),
          timeout_ms: z.number().int().positive().optional().describe("Per-request timeout in ms; default 300000."),
          max_tokens: z.number().int().positive().optional().describe("Max tokens to generate; default 2048."),
          temperature: z.number().min(0).max(2).optional().describe("Sampling temperature; default 0.3."),
          system: z.string().optional().describe("Optional system-role prefix."),
          no_think: z.boolean().optional().describe("Prepend /no_think to suppress Qwen thinking-mode reasoning; default true."),
          grammar: z.string().optional().describe("GBNF grammar string for token-by-token output enforcement (llama-server `grammar` field). Strictly stronger than json_schema (which is post-hoc validated). Use for non-JSON constrained output or when json_schema validation has been observed to fail. Vision-only — qwen_oneshot's SDK path cannot accept GBNF; this is an architectural constraint, not a gap."),
          backend: z.string().optional().describe("Pin to a specific backend by id; defaults to chooseBackend selection."),
          continuation_id: z.string().optional().describe("Thread id from a prior qwen_oneshot or qwen_oneshot_vision call. Prior turns are injected as messages[] entries before the current user turn; images from prior turns are NOT carried forward in v1 (a `[image attached]` placeholder is emitted). Same thread store as qwen_oneshot — cross-tool threading works."),
        }).optional(),
      },
    },
    async (args, extra) => {
      const progress = makeProgressEmitter(extra);
      const result = await handlers.qwen_oneshot_vision(
        {
          task: args.task,
          images: args.images as VisionImageInput[],
          ...(args.opts !== undefined ? { opts: args.opts as VisionOneshotOpts & { backend?: string; continuation_id?: string } } : {}),
        },
        progress,
      );
      return toWireResult(result);
    },
  );

  mcpServer.registerTool(
    "qwen_chat",
    {
      description: "Stateless DIRECT text chat dispatch: system+user → text/JSON response, POSTed straight to a backend's /v1/chat/completions. Bypasses the qwen-code agentic harness entirely — much faster and crash-free for operator/general dispatch (extract, summarize, classify, judge, answer). Routes to a 'text' backend (multimodal fallback); pin a general-instruct model via opts.backend. For actual coding-agent work (file edits, multi-step tools) use qwen_oneshot / qwen_spawn instead.",
      inputSchema: {
        task: z.string().describe("The prompt / instruction for the model."),
        opts: z.object({
          timeout_ms: z.number().int().positive().optional().describe("Per-request timeout in ms; default 120000."),
          max_tokens: z.number().int().positive().optional().describe("Max tokens to generate; default 2048."),
          temperature: z.number().min(0).max(2).optional().describe("Sampling temperature; default 0.3."),
          system: z.string().optional().describe("Optional system-role prefix."),
          no_think: z.boolean().optional().describe("Prepend /no_think to suppress Qwen reasoning-mode thinking; default true."),
          json_schema: z.record(z.string(), z.unknown()).optional().describe("JSON Schema constraint; emitted as response_format.json_schema and the content is parsed into result.parsed."),
          grammar: z.string().optional().describe("GBNF grammar for token-by-token output enforcement (llama-server `grammar`)."),
          backend: z.string().optional().describe("Pin to a specific backend by id (highest precedence). Default: weighted text-backend selection, multimodal fallback."),
          role: z.string().optional().describe("Explicit operator role to route by (e.g. 'general'/'reasoning' → a general-instruct model, 'code' → the coding pool). Resolves to a healthy backend whose configured `roles` includes this. Ignored if `backend` is also set. See bead k8j."),
          continuation_id: z.string().optional().describe("Thread id from a prior qwen_chat / qwen_oneshot / qwen_oneshot_vision call; prior turns are prepended. Same in-process thread store (3h TTL, 20-turn cap)."),
          model: z.string().optional().describe("Per-request model override. When set to a non-empty string, the outgoing request uses THIS model id instead of the backend's configured model. Lets a single backend URL (e.g. an OpenRouter endpoint) serve many models without separate backend entries."),
        }).optional(),
      },
    },
    async (args) => {
      const result = await handlers.qwen_chat({
        task: args.task,
        ...(args.opts !== undefined ? { opts: args.opts as ChatOpts & { backend?: string; role?: string; continuation_id?: string } } : {}),
      });
      return toWireResult(result);
    },
  );

  // ── qwen_embed / qwen_rerank / qwen_tokenize MCP wires ──
  //
  // Surface llama-server's /v1/embeddings, /v1/rerank, /tokenize as
  // first-class MCP tools. Each bypasses the SDK because the SDK is
  // text-chat only. Backend selection is modality-based — operator
  // declares which loaded model serves which role.

  mcpServer.registerTool(
    "qwen_embed",
    {
      description: "Generate embeddings for one or many text inputs via /v1/embeddings. Routes to a backend declared with modality='embedding' (e.g. bge-m3, qwen3-embedding-0.6b). Order of returned embeddings matches the input order.",
      inputSchema: {
        texts: z.array(z.string()).min(1).describe("One or more text inputs to embed."),
        opts: z.object({
          timeout_ms: z.number().int().positive().optional().describe("Per-request timeout in ms; default 60000."),
          encoding_format: z.enum(["float", "base64"]).optional().describe("'float' (default) returns number[]; 'base64' is a llama-server passthrough."),
          backend: z.string().optional().describe("Pin to a specific backend by id; bypasses modality routing."),
        }).optional(),
      },
      annotations: { readOnlyHint: true },
    },
    async (args) => {
      const result = await handlers.qwen_embed({
        texts: args.texts,
        ...(args.opts !== undefined ? { opts: args.opts as EmbedOpts & { backend?: string } } : {}),
      });
      return toWireResult(result);
    },
  );

  mcpServer.registerTool(
    "qwen_rerank",
    {
      description: "Rerank documents by relevance to a query via /v1/rerank. Routes to a backend declared with modality='rerank' (e.g. qwen3-reranker, bge-reranker). Results are sorted by relevance_score descending; the original input index is preserved on each result.",
      inputSchema: {
        query: z.string().describe("Query against which documents will be scored."),
        documents: z.array(z.string()).min(1).describe("Documents to rerank."),
        opts: z.object({
          timeout_ms: z.number().int().positive().optional().describe("Per-request timeout in ms; default 60000."),
          top_n: z.number().int().positive().optional().describe("Return only the top-N results server-side."),
          return_documents: z.boolean().optional().describe("If true, include each document's text in its result entry; default false."),
          backend: z.string().optional().describe("Pin to a specific backend by id."),
        }).optional(),
      },
      annotations: { readOnlyHint: true },
    },
    async (args) => {
      const result = await handlers.qwen_rerank({
        query: args.query,
        documents: args.documents,
        ...(args.opts !== undefined ? { opts: args.opts as RerankOpts & { backend?: string } } : {}),
      });
      return toWireResult(result);
    },
  );

  mcpServer.registerTool(
    "qwen_tokenize",
    {
      description: "Return exact token IDs and count for `content` against a backend's loaded model. Hits llama-server's /tokenize endpoint (sits outside /v1). Used for pre-flight budget arithmetic and chunk sizing. Routes to any healthy text/multimodal backend (embedding/rerank backends are excluded).",
      inputSchema: {
        content: z.string().describe("Text to tokenize."),
        opts: z.object({
          timeout_ms: z.number().int().positive().optional().describe("Per-request timeout in ms; default 30000."),
          add_special: z.boolean().optional().describe("Include the model's special tokens (BOS etc) in the output; default false."),
          with_pieces: z.boolean().optional().describe("Also return token pieces (string form) under result.pieces; default false."),
          backend: z.string().optional().describe("Pin to a specific backend by id."),
        }).optional(),
      },
      annotations: { readOnlyHint: true },
    },
    async (args) => {
      const result = await handlers.qwen_tokenize({
        content: args.content,
        ...(args.opts !== undefined ? { opts: args.opts as TokenizeOpts & { backend?: string } } : {}),
      });
      return toWireResult(result);
    },
  );

  // RDR-002 amendment 2026-05-09: ungated. Available whenever a cache
  // was wired into createToolHandlers (production main() always wires
  // one). Single-operator stdio supervisor; no untrusted-client surface
  // to protect against.
  if (handlers.qwen_reload_extensions !== undefined) {
    const reloadHandler = handlers.qwen_reload_extensions;
    mcpServer.registerTool(
      "qwen_reload_extensions",
      {
        description: "Reload the supervisor's installed-extensions cache from `qwen extensions list`. Affects future spawns; running sessions are unaffected.",
        inputSchema: {},
      },
      async (_args) => {
        const result = await reloadHandler({});
        return toWireResult(result);
      },
    );
    log.info("qwen_reload_extensions tool registered");
  }

  // ── qwen_extension_install / remove / enable / disable / update ──
  //
  // Tool-shape decision recorded in createToolHandlers above (one MCP
  // tool per verb, rejected alternative: a single action-multiplexed
  // tool). Per-tool ToolAnnotations reflect the concrete verb rather
  // than a blanket worst-case — this precision is the point of the
  // per-verb shape. Registered whenever the corresponding handler
  // exists (mirrors qwen_reload_extensions's conditional-registration
  // pattern immediately above).

  if (handlers.qwen_extension_install !== undefined) {
    const installHandler = handlers.qwen_extension_install;
    mcpServer.registerTool(
      "qwen_extension_install",
      {
        description: "Install a Qwen Code extension from a local path, git URL, npm @scope/name, owner/repo shorthand, or marketplace url:name. Local sources are ungated; any remote source is refused unless QWEN_ALLOW_REMOTE_INSTALL=1 is set in the supervisor's environment. Reloads the installed-extensions cache on success.",
        inputSchema: {
          source: z.string().min(1, "source must be non-empty")
            .describe("Extension source: local filesystem path, git URL, npm @scope/name, owner/repo, or marketplace url:name."),
        },
        annotations: { destructiveHint: false, idempotentHint: false, openWorldHint: true, readOnlyHint: false },
      },
      async (args) => {
        const result = await installHandler(args);
        return toWireResult(result);
      },
    );
    log.info("qwen_extension_install tool registered");
  }

  if (handlers.qwen_extension_remove !== undefined) {
    const removeHandler = handlers.qwen_extension_remove;
    mcpServer.registerTool(
      "qwen_extension_remove",
      {
        description: "Remove (uninstall) an installed Qwen Code extension by name. Reloads the installed-extensions cache on success.",
        inputSchema: {
          name: z.string().min(1, "name must be non-empty")
            .describe("Installed extension's config.name (case-insensitive)."),
        },
        annotations: { destructiveHint: true, idempotentHint: false, openWorldHint: false, readOnlyHint: false },
      },
      async (args) => {
        const result = await removeHandler(args);
        return toWireResult(result);
      },
    );
    log.info("qwen_extension_remove tool registered");
  }

  if (handlers.qwen_extension_enable !== undefined) {
    const enableHandler = handlers.qwen_extension_enable;
    mcpServer.registerTool(
      "qwen_extension_enable",
      {
        description: "Enable an installed Qwen Code extension. scope defaults to 'user' when omitted — an explicit supervisor default, NOT upstream's own default (upstream defaults enable to ALL scopes). Only 'user'/'workspace' are accepted; 'system'/'systemdefaults' are rejected (upstream silently downgrades them to 'user'). Reloads the installed-extensions cache on success.",
        inputSchema: {
          name: z.string().min(1, "name must be non-empty")
            .describe("Installed extension's config.name (case-insensitive)."),
          scope: z.enum(["user", "workspace"]).optional()
            .describe("Defaults to 'user' when omitted."),
        },
        annotations: { destructiveHint: false, idempotentHint: true, openWorldHint: false, readOnlyHint: false },
      },
      async (args) => {
        const handlerArgs: { name: string; scope?: string } = { name: args.name };
        if (args.scope !== undefined) handlerArgs.scope = args.scope;
        const result = await enableHandler(handlerArgs);
        return toWireResult(result);
      },
    );
    log.info("qwen_extension_enable tool registered");
  }

  if (handlers.qwen_extension_disable !== undefined) {
    const disableHandler = handlers.qwen_extension_disable;
    mcpServer.registerTool(
      "qwen_extension_disable",
      {
        description: "Disable an installed Qwen Code extension. scope defaults to 'user' when omitted (matches upstream's own default for disable, made explicit rather than inherited). Only 'user'/'workspace' are accepted; 'system'/'systemdefaults' are rejected (upstream silently downgrades them to 'user'). Reloads the installed-extensions cache on success.",
        inputSchema: {
          name: z.string().min(1, "name must be non-empty")
            .describe("Installed extension's config.name (case-insensitive)."),
          scope: z.enum(["user", "workspace"]).optional()
            .describe("Defaults to 'user' when omitted."),
        },
        annotations: { destructiveHint: false, idempotentHint: true, openWorldHint: false, readOnlyHint: false },
      },
      async (args) => {
        const handlerArgs: { name: string; scope?: string } = { name: args.name };
        if (args.scope !== undefined) handlerArgs.scope = args.scope;
        const result = await disableHandler(handlerArgs);
        return toWireResult(result);
      },
    );
    log.info("qwen_extension_disable tool registered");
  }

  if (handlers.qwen_extension_update !== undefined) {
    const updateHandler = handlers.qwen_extension_update;
    mcpServer.registerTool(
      "qwen_extension_update",
      {
        description: "Update one or more installed Qwen Code extensions. Omit names to update every installed extension — still executed one at a time per extension (never a raw --all). Each target is classified via its .qwen-extension-install.json before any exec; missing/unrecognized metadata and ungated remote sources are reported as per-item refusals in the response, not thrown. Reloads the installed-extensions cache when at least one item updates successfully.",
        inputSchema: {
          names: z.array(z.string().min(1)).optional()
            .describe("Extension names to update; omit to update every installed extension."),
        },
        annotations: { destructiveHint: true, idempotentHint: false, openWorldHint: true, readOnlyHint: false },
      },
      async (args) => {
        const handlerArgs: { names?: string[] } = {};
        if (args.names !== undefined) handlerArgs.names = args.names;
        const result = await updateHandler(handlerArgs);
        return toWireResult(result);
      },
    );
    log.info("qwen_extension_update tool registered");
  }

  // ── Reaper interval ─────────────────────────────────────────
  const reaperInterval = setInterval(() => {
    reapSweep(pool);
  }, 5 * 60 * 1000);
  // CRITICAL: unref() so the interval doesn't keep the process alive
  reaperInterval.unref();

  // ── Signal handlers ─────────────────────────────────────────
  const { handleSignal } = setupShutdown(
    mcpServer,
    pool,
    process.exit,
    // Activate the tool-handler shutdown guard so qwen_spawn/vision/chat reject
    // new work immediately on signal (the closure flag is otherwise never set).
    () => handlers.__setShuttingDown(true),
    // Stop the settings page listener with the rest of the shutdown (bead 9sm2).
    () => settingsPage.close(),
  );

  process.on("SIGTERM", () => {
    clearInterval(reaperInterval);
    void handleSignal("SIGTERM");
  });
  process.on("SIGINT", () => {
    clearInterval(reaperInterval);
    void handleSignal("SIGINT");
  });

  // ── Connect transport ───────────────────────────────────────
  const transport = new StdioServerTransport();
  await mcpServer.connect(transport);

  log.info("qwen-agent-server ready on stdio");
}

/**
 * Strip surrounding markdown code fences from a candidate JSON string.
 * Qwen3.6 frequently wraps schema-conforming output in ```json ... ```
 * (or plain ```) despite system-prompt directives forbidding it. The
 * content is right; defending against the jacket is cheaper than
 * fighting the model. Returns the input unchanged if no fences are
 * detected — `JSON.parse` then runs on the original.
 *
 * Recognises:
 *   - ```json\n{...}\n```
 *   - ```\n{...}\n```
 *   - leading/trailing whitespace around the fence
 *   - a single trailing newline before the closing fence
 *
 * Does NOT attempt heroics: if the input has prose before/after the
 * fences, or multiple fenced blocks, or unbalanced fences, returns
 * the original. The retry loop in qwen_oneshot is the safety net.
 */
// The Qwen CLI surfaces upstream HTTP / streaming / tool failures by
// writing a bracketed sentinel to stdout and exiting 0. Without
// recognising the shape, the supervisor would forward the error string
// as the assistant's answer with ok:true. Match an exact-prefix sentinel
// at the start of the trimmed message; if a model legitimately wraps
// its own answer in a `[API Error: ...]` quote it won't be at the head
// of the message.
const UPSTREAM_CLI_ERROR_PREFIXES = ["[API Error:", "[Stream Error:", "[Tool Error:"] as const;
export function matchUpstreamCliError(raw: string): string | undefined {
  const trimmed = raw.trimStart();
  for (const prefix of UPSTREAM_CLI_ERROR_PREFIXES) {
    if (trimmed.startsWith(prefix)) {
      const end = trimmed.indexOf("]");
      const inner = end > prefix.length ? trimmed.slice(prefix.length, end).trim() : trimmed;
      return `${prefix.slice(1, -1)}: ${inner}`.trim();
    }
  }
  return undefined;
}

export function stripCodeFences(raw: string): string {
  const trimmed = raw.trim();
  // Match: optional language tag, body, closing fence. Anchored at
  // both ends to refuse mid-prose stripping.
  const m = /^```(?:json|JSON)?\s*\n([\s\S]*?)\n?```$/.exec(trimmed);
  if (m && m[1] !== undefined) return m[1].trim();
  return raw;
}

// Only run main when executed directly (not when imported for testing).
//
// Must be robust to being launched via a bin symlink (npx / `npm i -g` /
// node_modules/.bin), where process.argv[1] is the symlink path
// (".../qwen-agent-server"), NOT ".../server.js". The previous endsWith
// check failed for every symlinked invocation -> main() never ran ->
// silent exit 0 (the npx-delivery breakage). Resolve realpaths and compare
// to this module's own path; fall back to a name check if realpath fails.
function isEntrypoint(): boolean {
  const argv1 = process.argv[1];
  if (!argv1) return false;
  try {
    return realpathSync(argv1) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return (
      argv1.endsWith("server.js") ||
      argv1.endsWith("server.ts") ||
      argv1.endsWith("qwen-agent-server")
    );
  }
}
const isMain = isEntrypoint();
if (isMain) {
  main().catch((err) => {
    log.error({ err }, "fatal startup error");
    process.exit(1);
  });
}
