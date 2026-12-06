// SPDX-License-Identifier: MIT
//
// Agentic provider routing (beads yrv7, cimn; design C2).
//
// Drives the REAL spawn path (QwenSession -> @qwen-code/sdk query() -> a
// qwen-code CLI -> HTTP) against a loopback capture server and asserts what
// reaches the wire: the backend's OpenRouter `provider` object and custom
// headers on the agentic (tool-calling) request, the backend's own URL even
// when user/project qwen-code settings carry a modelProviders entry for the
// same model id, and the generation-config interactions the design names.
//
// Two legs, each run against the same cases:
//   - bundled:  the CLI shipped inside @qwen-code/sdk (no wrapper).
//   - homebrew: the installed `qwen` binary behind scripts/qwen-extensions-wrapper.sh
//               (the bridged path, QWEN_REAL_BIN). Skipped, with an asserted skip
//               count, when no such binary exists.
//
// No real HOME, project, or settings file is touched: every case runs with a
// temp HOME (opts.home) and a temp cwd. Needs no model server.

import "./epipe-guard.js"; // swallow benign SDK-teardown EPIPE (see module)
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import {
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  statSync,
  writeFileSync,
} from "node:fs";
import { createServer, type IncomingMessage, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { execFileSync } from "node:child_process";
import { QwenSession, type SpawnInfra } from "../../src/session.js";
import { TESTED_QWEN_CLI_VERSIONS } from "../../src/cli-version.js";
import type { Backend, SpawnOpts } from "../../src/types.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const WRAPPER = resolve(HERE, "..", "..", "scripts", "qwen-extensions-wrapper.sh");
const BUNDLED_CLI = resolve(HERE, "..", "..", "node_modules", "@qwen-code", "sdk", "dist", "cli", "cli.js");
const HOMEBREW_BIN = [process.env["QWEN_REAL_BIN"], "/opt/homebrew/bin/qwen", "/usr/local/bin/qwen"].find(
  (p): p is string => p !== undefined && p !== "" && existsSync(p),
);

const PIN = { order: ["friendli/zdr", "wafer"], allow_fallbacks: false };
const MODEL = "z-ai/glm-5.2";

// ─────────────────────────────────────────────────────────────────
// Loopback capture server

interface Captured {
  path: string;
  headers: IncomingMessage["headers"];
  body: Record<string, unknown>;
}

type Responder = (n: number, body: Record<string, unknown>) => string;

function sse(chunks: unknown[]): string {
  return chunks.map((c) => `data: ${JSON.stringify(c)}\n\n`).join("") + "data: [DONE]\n\n";
}
const base = { id: "chatcmpl-1", object: "chat.completion.chunk", created: 1, model: MODEL };
const usage = { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 };

function textReply(text = "ok"): string {
  return sse([
    { ...base, choices: [{ index: 0, delta: { role: "assistant", content: text }, finish_reason: null }] },
    { ...base, choices: [{ index: 0, delta: {}, finish_reason: "stop" }], usage },
  ]);
}

function toolCallReply(name: string, args: Record<string, unknown>): string {
  return sse([
    {
      ...base,
      choices: [
        {
          index: 0,
          delta: {
            role: "assistant",
            tool_calls: [{ index: 0, id: "call_1", type: "function", function: { name, arguments: JSON.stringify(args) } }],
          },
          finish_reason: null,
        },
      ],
    },
    { ...base, choices: [{ index: 0, delta: {}, finish_reason: "tool_calls" }], usage },
  ]);
}

interface Capture {
  url: string; // .../v1
  requests: Captured[];
  close(): Promise<void>;
}

async function startCapture(responder: Responder): Promise<Capture> {
  const requests: Captured[] = [];
  const server: Server = createServer((req, res) => {
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer) => chunks.push(c));
    req.on("end", () => {
      let body: Record<string, unknown> = {};
      try {
        body = JSON.parse(Buffer.concat(chunks).toString("utf8")) as Record<string, unknown>;
      } catch {
        /* non-JSON request: keep {} */
      }
      requests.push({ path: req.url ?? "", headers: req.headers, body });
      res.writeHead(200, { "content-type": "text/event-stream" });
      res.end(responder(requests.length, body));
    });
  });
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
  const port = (server.address() as AddressInfo).port;
  return {
    url: `http://127.0.0.1:${port}/v1`,
    requests,
    close: () => new Promise<void>((r) => { server.close(() => r()); server.closeAllConnections(); }),
  };
}

const textOnly: Responder = () => textReply();

// ─────────────────────────────────────────────────────────────────
// Case scaffolding

const tmpRoots: string[] = [];
function tmp(prefix: string): string {
  const d = mkdtempSync(join(tmpdir(), `yrv7-it-${prefix}-`));
  tmpRoots.push(d);
  return d;
}

function writeJson(path: string, v: unknown): void {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, JSON.stringify(v));
}

/** A modelProviders entry pointing at a dead port: if it wins, nothing is captured. */
const decoy = (model: string) => ({
  modelProviders: { openai: [{ id: model, envKey: "OPENAI_API_KEY", baseUrl: "http://127.0.0.1:9/v1" }] },
  $version: 3,
});

interface Env {
  home: string;
  cwd: string;
}

/** Temp HOME + cwd, seeded with a user AND a project settings file that try to hijack the backend. */
function hijackedEnv(model: string, userExtra: Record<string, unknown> = {}): Env {
  const home = tmp("home");
  const cwd = tmp("cwd");
  writeJson(join(home, ".qwen", "settings.json"), {
    ...decoy(model),
    model: { generationConfig: { extra_body: { provider: { only: ["deepinfra"] }, enable_thinking: true } } },
    ...userExtra,
  });
  writeJson(join(cwd, ".qwen", "settings.json"), decoy(model));
  return { home, cwd };
}

function backendFor(url: string, over: Partial<Backend> = {}): Backend {
  return {
    id: "glm-openrouter",
    url,
    model: MODEL,
    tier: "remote",
    capacity: "heavy",
    provider: PIN,
    headers: { "X-Title": "qwen-coprocessor-stack" },
    ...over,
  };
}

async function waitFor(pred: () => boolean, ms: number, what: string): Promise<void> {
  const end = Date.now() + ms;
  while (!pred()) {
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await new Promise((r) => setTimeout(r, 100));
  }
}

interface Leg {
  name: string;
  infra: SpawnInfra | undefined;
}

let executed = 0;
let refusals = 0;
const versions: Record<string, string> = {};

/** Run one session to its first idle (or error) and stop it. */
async function runSession(
  leg: Leg,
  backend: Backend,
  env: Env,
  opts: Partial<SpawnOpts> = {},
  during?: (s: QwenSession) => void,
): Promise<QwenSession> {
  const s = new QwenSession(
    backend,
    "say hi",
    { write_authority: false, allow_subagents: false, cwd: env.cwd, home: env.home, ...opts },
    leg.infra,
  );
  try {
    await waitFor(() => s.state === "idle" || s.state === "error", 60_000, "session idle");
    expect(s.state, JSON.stringify(s.poll({}).recent_events.slice(-3))).toBe("idle");
    during?.(s);
  } finally {
    s.stop();
  }
  executed++;
  return s;
}

function providerOf(r: Captured): unknown {
  return r.body["provider"];
}

// ─────────────────────────────────────────────────────────────────

const legs: Array<{ name: string; make: () => Leg | undefined }> = [
  { name: "bundled", make: () => ({ name: "bundled", infra: undefined }) },
  {
    name: "homebrew",
    make: () => (HOMEBREW_BIN ? { name: "homebrew", infra: { qwenRealBin: HOMEBREW_BIN, wrapperPath: WRAPPER } } : undefined),
  },
];

const savedEnv: Record<string, string | undefined> = {};
beforeAll(() => {
  for (const k of ["QWEN_CODE_SYSTEM_SETTINGS_PATH", "QWEN_CODE_SYSTEM_DEFAULTS_PATH"]) {
    savedEnv[k] = process.env[k];
    delete process.env[k];
  }
});
afterAll(() => {
  for (const [k, v] of Object.entries(savedEnv)) {
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
  for (const d of tmpRoots) rmSync(d, { recursive: true, force: true });
});

for (const { name, make } of legs) {
  const leg = make();
  const d = leg ? describe : describe.skip;
  d(`agentic provider routing: ${name} CLI`, () => {
    it("runs a tested qwen-code version", () => {
      // bundled: fixed by package-lock (the SDK's own CLI); homebrew: whatever is installed
      const out = leg!.infra
        ? execFileSync(leg!.infra.qwenRealBin, ["--version"], { encoding: "utf8" })
        : execFileSync("node", [BUNDLED_CLI, "--version"], { encoding: "utf8" });
      const v = /\d+\.\d+\.\d+/.exec(out)?.[0];
      console.warn(`[agentic-provider] ${name} qwen-code --version: ${v}`);
      expect(v).toBeDefined();
      versions[name] = v!;
      expect(TESTED_QWEN_CLI_VERSIONS).toContain(v);
      if (name === "bundled") expect(v).toBe("0.15.2");
    }, 30_000);

    it("refuses the spawn when an existing admin system settings file is not $version 3 (fail closed)", () => {
      const sysFile = join(tmp("sys-old"), "settings.json");
      writeJson(sysFile, { tools: { exclude: ["glob"] } }); // no $version: the CLI would migrate it in place
      const before = readFileSync(sysFile, "utf8");
      process.env["QWEN_CODE_SYSTEM_SETTINGS_PATH"] = sysFile;
      try {
        const env = hijackedEnv(MODEL);
        expect(
          () =>
            new QwenSession(
              backendFor("http://127.0.0.1:9/v1"),
              "say hi",
              { write_authority: false, allow_subagents: false, cwd: env.cwd, home: env.home },
              leg!.infra,
            ),
        ).toThrow(/"glm-openrouter".*"\$version": 3/);
        expect(readFileSync(sysFile, "utf8")).toBe(before);
        refusals++;
      } finally {
        delete process.env["QWEN_CODE_SYSTEM_SETTINGS_PATH"];
      }
    });

    it("pins provider and custom headers on a tool-call turn, over hijacking user and project settings", async () => {
      const env = hijackedEnv(MODEL);
      const cap = await startCapture((n) =>
        n === 1 ? toolCallReply("list_directory", { path: env.cwd }) : textReply("done"),
      );
      try {
        const settingsFile: { path?: string; mode?: number } = {};
        const s = await runSession(leg!, backendFor(cap.url), env, {}, (sess) => {
          const p = sess.agenticSettingsPath;
          if (p !== undefined) {
            settingsFile.path = p;
            settingsFile.mode = statSync(p).mode & 0o777;
          }
        });

        // every request reached OUR url (the decoy at :9 would capture nothing) ...
        expect(cap.requests.length).toBeGreaterThanOrEqual(2);
        for (const r of cap.requests) {
          expect(r.path).toBe("/v1/chat/completions");
          // ... carried exactly the backend's pin: no `only`, no enable_thinking from user settings
          expect(providerOf(r)).toEqual(PIN);
          expect(r.body["enable_thinking"]).toBeUndefined();
          expect(r.headers["x-title"]).toBe("qwen-coprocessor-stack");
        }
        // the first request declares tools; the last is a tool-call follow-up carrying the tool result
        expect(Array.isArray(cap.requests[0]!.body["tools"])).toBe(true);
        const msgs = cap.requests.at(-1)!.body["messages"] as Array<{ role: string }>;
        expect(msgs.some((m) => m.role === "tool")).toBe(true);

        // the per-spawn file: 0600 in a private dir, no key, gone after stop()
        expect(settingsFile.mode).toBe(0o600);
        expect(settingsFile.path).toBeDefined();
        expect(existsSync(settingsFile.path!)).toBe(false);
        expect(s.agenticSettingsPath).toBeUndefined();
      } finally {
        await cap.close();
      }
    }, 120_000);

    it("a backend with neither provider nor headers still reaches its own url (cimn)", async () => {
      const cap = await startCapture(textOnly);
      try {
        const b = backendFor(cap.url, { id: "plain" });
        delete b.provider;
        delete b.headers;
        await runSession(leg!, b, hijackedEnv(MODEL));
        expect(cap.requests.length).toBeGreaterThanOrEqual(1);
        for (const r of cap.requests) {
          // user extra_body (provider.only, enable_thinking) must not leak into the request
          expect(r.body["provider"]).toBeUndefined();
          expect(r.body["enable_thinking"]).toBeUndefined();
          expect(r.headers["x-title"]).toBeUndefined();
        }
      } finally {
        await cap.close();
      }
    }, 120_000);

    it("a deepseek model id (DeepSeek provider class) carries the pin", async () => {
      const cap = await startCapture(textOnly);
      const model = "deepseek/deepseek-v4-pro-0813";
      try {
        await runSession(leg!, backendFor(cap.url, { model }), hijackedEnv(model));
        expect(cap.requests.length).toBeGreaterThanOrEqual(1);
        for (const r of cap.requests) {
          expect(providerOf(r)).toEqual(PIN);
          expect(r.headers["x-title"]).toBe("qwen-coprocessor-stack");
        }
      } finally {
        await cap.close();
      }
    }, 120_000);

    it("merges, not drops, an existing system settings file and system-defaults.json", async () => {
      const cap = await startCapture(textOnly);
      const sysDir = tmp("sys");
      const sysFile = join(sysDir, "settings.json");
      const sysBody = { $version: 3, tools: { exclude: ["glob"] } };
      writeJson(sysFile, sysBody);
      writeJson(join(sysDir, "system-defaults.json"), { $version: 3, tools: { exclude: ["web_fetch"] } });
      process.env["QWEN_CODE_SYSTEM_SETTINGS_PATH"] = sysFile;
      try {
        await runSession(leg!, backendFor(cap.url), hijackedEnv(MODEL));
        expect(cap.requests.length).toBeGreaterThan(0);
        for (const r of cap.requests) {
          expect(providerOf(r)).toEqual(PIN); // ours applied ...
          const tools = (r.body["tools"] as Array<{ function: { name: string } }>).map((t) => t.function.name);
          expect(tools).toContain("read_file"); // (the tool list is real)
          expect(tools).not.toContain("glob"); // ... the admin file still applies
          expect(tools).not.toContain("web_fetch"); // ... and so does system-defaults.json
        }
        // the admin's own file is never modified
        expect(JSON.parse(readFileSync(sysFile, "utf8"))).toEqual(sysBody);
      } finally {
        delete process.env["QWEN_CODE_SYSTEM_SETTINGS_PATH"];
        await cap.close();
      }
    }, 120_000);

    it("user generationConfig does not apply to an agentic spawn; max_output_tokens does", async () => {
      const userSampling = {
        model: { generationConfig: { samplingParams: { max_tokens: 111, temperature: 0.5 } } },
      };
      // Design C2 expected an absent field to fall through from user settings. At runtime
      // qwen-code takes every generationConfig field from the provider entry, so the
      // user's samplingParams never reach the request (measured on both CLIs).
      let cap = await startCapture(textOnly);
      try {
        await runSession(leg!, backendFor(cap.url), hijackedEnv(MODEL, userSampling));
        expect(cap.requests.length).toBeGreaterThan(0);
        for (const r of cap.requests) {
          expect(r.body["max_tokens"]).not.toBe(111);
          expect(r.body["temperature"]).toBeUndefined();
        }
      } finally {
        await cap.close();
      }
      // the supervisor's max_output_tokens (QWEN_CODE_MAX_OUTPUT_TOKENS) still reaches the request
      cap = await startCapture(textOnly);
      try {
        await runSession(leg!, backendFor(cap.url), hijackedEnv(MODEL, userSampling), { max_output_tokens: 222 });
        expect(cap.requests.length).toBeGreaterThan(0);
        for (const r of cap.requests) {
          expect(r.body["max_tokens"]).toBe(222);
          expect(providerOf(r)).toEqual(PIN);
        }
      } finally {
        await cap.close();
      }
    }, 120_000);

    it("passes no CLI credential flag, so updateCredentials cannot clear the provider fields", async () => {
      const cap = await startCapture(textOnly);
      const shimDir = tmp("shim");
      const argvLog = join(shimDir, "argv.txt");
      const shim = join(shimDir, "qwen-shim.sh");
      const target = leg!.infra ? leg!.infra.qwenRealBin : `node ${BUNDLED_CLI}`;
      // records argv, then runs this leg's CLI unchanged
      writeFileSync(shim, `#!/usr/bin/env bash\nprintf '%s\\n' "$@" > '${argvLog}'\nexec ${target} "$@"\n`);
      chmodSync(shim, 0o755);
      try {
        // route through a recording shim on both legs (the wrapper's own job is exec)
        const shimLeg: Leg = { name: leg!.name, infra: { qwenRealBin: shim, wrapperPath: WRAPPER } };
        await runSession(shimLeg, backendFor(cap.url), hijackedEnv(MODEL));
        const argv = readFileSync(argvLog, "utf8");
        expect(argv).not.toMatch(/--openai-api-key|--openai-base-url|--api-key|--base-url/);
        expect(argv).toContain("--auth-type");
        expect(cap.requests.length).toBeGreaterThan(0);
        for (const r of cap.requests) expect(providerOf(r)).toEqual(PIN);
      } finally {
        await cap.close();
      }
    }, 180_000);

    it("a subagent (opts.agents) inherits the parent's pin", async () => {
      const cap = await startCapture((n) =>
        n === 1
          ? toolCallReply("agent", { description: "greet", prompt: "say hi", subagent_type: "greeter" })
          : textReply("hi"),
      );
      try {
        await runSession(leg!, backendFor(cap.url), hijackedEnv(MODEL), {
          allow_subagents: true,
          agents: [{ name: "greeter", description: "says hi", systemPrompt: "Say hi.", level: "session" as const }],
        });
        // parent turn, subagent turn(s), parent follow-up
        expect(cap.requests.length).toBeGreaterThanOrEqual(3);
        for (const r of cap.requests) expect(providerOf(r)).toEqual(PIN);
      } finally {
        await cap.close();
      }
    }, 120_000);
  });
}

describe("agentic provider routing: non-vacuity", () => {
  it("ran every leg that could run; skips are only the absent homebrew binary", () => {
    const ran = legs.length - (HOMEBREW_BIN ? 0 : 1);
    // runSession() calls per leg: 7 tests, 2 runs in the samplingParams case
    expect(executed).toBe(ran * 8);
    expect(refusals).toBe(ran);
    expect(Object.keys(versions).sort()).toEqual(HOMEBREW_BIN ? ["bundled", "homebrew"] : ["bundled"]);
    if (!HOMEBREW_BIN) console.warn("[agentic-provider] no homebrew qwen binary: homebrew leg skipped (1 leg)");
  });
});
