// SPDX-License-Identifier: MIT
//
// Unit tests for the per-spawn qwen-code system settings file (beads yrv7,
// cimn). Real filesystem in temp dirs; the CLI-facing behavior is covered by
// tests/integration/agentic-provider.test.ts.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  existsSync,
  readdirSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  statSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { spawnSync } from "node:child_process";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { Backend } from "../src/types.js";

const logCapture = vi.hoisted(() => ({ lines: [] as unknown[][] }));
vi.mock("../src/log.js", () => {
  const make = () => {
    const rec = (...args: unknown[]) => {
      logCapture.lines.push(args);
    };
    return { info: rec, warn: rec, error: rec, debug: rec, trace: rec, fatal: rec, child: () => make() };
  };
  return { createLogger: () => make() };
});

import {
  AgenticSettingsError,
  _cleanupAllAgenticSettings,
  buildAgenticEntry,
  defaultSystemSettingsPath,
  parseJsonc,
  sweepAgenticSettingsDirs,
  writeAgenticSettings,
} from "../src/agentic-settings.js";

const BACKEND: Backend = {
  id: "glm-openrouter",
  url: "https://openrouter.ai/api/v1",
  model: "z-ai/glm-5.2",
  tier: "remote",
  capacity: "heavy",
  api_key: "sk-secret-do-not-write",
  provider: { order: ["friendli/zdr", "wafer"], allow_fallbacks: false },
  headers: { "X-Title": "qwen-coprocessor-stack" },
};

let root: string;
beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), "agentic-settings-test-"));
  logCapture.lines.length = 0;
});
afterEach(() => {
  _cleanupAllAgenticSettings();
  rmSync(root, { recursive: true, force: true });
});

const warns = (event: string) =>
  logCapture.lines.filter((a) => (a[0] as { event_type?: string })?.event_type === event);

/** write() with an environment that names a settings path inside `root` (so the real system file is never read). */
function write(backend: Backend, env: NodeJS.ProcessEnv = {}) {
  return writeAgenticSettings({
    backend,
    env: { QWEN_CODE_SYSTEM_SETTINGS_PATH: join(root, "no-such-system", "settings.json"), ...env },
    tmp: root,
  });
}
const read = (p: string) => JSON.parse(readFileSync(p, "utf8")) as Record<string, any>;

describe("buildAgenticEntry", () => {
  it("carries id, envKey, baseUrl, provider and headers", () => {
    const { entry, refusedHeaders, providerRefused } = buildAgenticEntry(BACKEND);
    expect(entry).toEqual({
      id: "z-ai/glm-5.2",
      envKey: "OPENAI_API_KEY",
      baseUrl: "https://openrouter.ai/api/v1",
      generationConfig: {
        extra_body: { provider: BACKEND.provider },
        customHeaders: { "X-Title": "qwen-coprocessor-stack" },
      },
    });
    expect(refusedHeaders).toEqual([]);
    expect(providerRefused).toBe(false);
  });

  it("always writes extra_body and customHeaders, empty when the backend declares neither (cimn)", () => {
    const { provider: _p, headers: _h, ...bare } = BACKEND;
    const { entry } = buildAgenticEntry(bare);
    expect(entry.generationConfig).toEqual({ extra_body: {}, customHeaders: {} });
    expect(entry.id).toBe(BACKEND.model);
    expect(entry.baseUrl).toBe(BACKEND.url);
  });

  it("treats a non-object or empty provider as absent", () => {
    for (const provider of ["friendli", ["a"], {}, null]) {
      const { entry } = buildAgenticEntry({ ...BACKEND, provider } as unknown as Backend);
      expect(entry.generationConfig.extra_body).toEqual({});
    }
  });

  it("refuses credential-like header names, any case, and keeps the rest", () => {
    const refused = [
      "Authorization",
      "X-API-Key",
      "api-key",
      "apikey",
      "Cookie",
      "Proxy-Authorization",
      "X-Auth-Token",
      "x-goog-api-key",
      "X-Session-Id",
      "X-Client-Secret",
      "X-Password",
      "X-Credentials",
    ];
    const kept = { "X-Title": "ok", "HTTP-Referer": "https://example.com", "X-Custom-Tag": "1" };
    const headers = { ...Object.fromEntries(refused.map((n) => [n, "v"])), ...kept };
    const { entry, refusedHeaders } = buildAgenticEntry({ ...BACKEND, headers });
    expect(entry.generationConfig.customHeaders).toEqual(kept);
    expect(refusedHeaders.map((r) => r.name)).toEqual(refused);
    expect(new Set(refusedHeaders.map((r) => r.reason))).toEqual(new Set(["credential_header"]));
  });

  it("refuses a header value containing '$' (the CLI would expand it from its environment)", () => {
    const { entry, refusedHeaders } = buildAgenticEntry({
      ...BACKEND,
      headers: { "X-Leak": "$OPENROUTER_API_KEY", "X-Brace": "a${HOME}b", "X-Title": "ok" },
    });
    expect(entry.generationConfig.customHeaders).toEqual({ "X-Title": "ok" });
    expect(refusedHeaders.map((r) => [r.name, r.reason])).toEqual([
      ["X-Leak", "dollar_in_value"],
      ["X-Brace", "dollar_in_value"],
    ]);
  });

  it("refuses a non-string header value", () => {
    const { refusedHeaders, entry } = buildAgenticEntry({
      ...BACKEND,
      headers: { "X-N": 5 as unknown as string },
    });
    expect(entry.generationConfig.customHeaders).toEqual({});
    expect(refusedHeaders).toEqual([{ name: "X-N", reason: "not_a_string" }]);
  });

  it("leaves a provider out when any string in it contains '$'", () => {
    const { entry, providerRefused } = buildAgenticEntry({
      ...BACKEND,
      provider: { order: ["$HOME"], allow_fallbacks: false },
    });
    expect(providerRefused).toBe(true);
    expect(entry.generationConfig.extra_body).toEqual({});
  });
});

describe("writeAgenticSettings", () => {
  it("writes a 0600 file in a 0700 directory, $version 3, one openai entry, and never the key", () => {
    const h = write(BACKEND, { OPENAI_API_KEY: "sk-in-env-too" });
    expect(statSync(h.dir).mode & 0o777).toBe(0o700);
    expect(statSync(h.path).mode & 0o777).toBe(0o600);
    expect(h.dir.startsWith(join(root, `qwen-agentic-${process.pid}-`))).toBe(true);
    const text = readFileSync(h.path, "utf8");
    expect(text).not.toContain("sk-secret-do-not-write");
    expect(text).not.toContain("sk-in-env-too");
    const f = read(h.path);
    expect(f["$version"]).toBe(3);
    expect(f["modelProviders"]["openai"]).toHaveLength(1);
    expect(f["modelProviders"]["openai"][0]).toMatchObject({
      id: "z-ai/glm-5.2",
      envKey: "OPENAI_API_KEY",
      baseUrl: "https://openrouter.ai/api/v1",
    });
  });

  it("is chmod 0600 even under a permissive umask", () => {
    const old = process.umask(0o000);
    try {
      const h = write(BACKEND);
      expect(statSync(h.path).mode & 0o777).toBe(0o600);
      expect(statSync(h.dir).mode & 0o777).toBe(0o700);
    } finally {
      process.umask(old);
    }
  });

  it("cleanup removes the directory and is idempotent", () => {
    const h = write(BACKEND);
    expect(existsSync(h.path)).toBe(true);
    h.cleanup();
    expect(existsSync(h.dir)).toBe(false);
    expect(() => h.cleanup()).not.toThrow();
  });

  it("gives each call its own directory", () => {
    const a = write(BACKEND);
    const b = write(BACKEND);
    expect(a.dir).not.toBe(b.dir);
  });

  it("WARNs by name, not value, for refused headers", () => {
    write({
      ...BACKEND,
      headers: { Authorization: "Bearer sk-hunter2", "X-Leak": "$SECRET" },
    });
    const h = warns("agentic_header_refused");
    expect(h.map((a) => (a[0] as { header_name: string }).header_name)).toEqual(["Authorization", "X-Leak"]);
    expect(JSON.stringify(logCapture.lines)).not.toContain("hunter2");
    expect(JSON.stringify(logCapture.lines)).not.toContain("$SECRET");
  });

  it("returns the entry it wrote, after refusals", () => {
    const h = write({ ...BACKEND, headers: { Authorization: "x", "X-Title": "t" } });
    expect(h.entry.generationConfig.customHeaders).toEqual({ "X-Title": "t" });
    expect(read(h.path)["modelProviders"]["openai"][0]).toEqual(h.entry);
  });

  describe("fails closed", () => {
    const leftovers = () => readdirSync(root).filter((n) => n.startsWith("qwen-agentic-"));

    it("refuses a provider containing '$', naming the backend, writing nothing", () => {
      expect(() => write({ ...BACKEND, provider: { order: ["$HOME"] } })).toThrow(AgenticSettingsError);
      expect(() => write({ ...BACKEND, provider: { order: ["$HOME"] } })).toThrow(/"glm-openrouter".*provider.*\$/);
      expect(leftovers()).toEqual([]);
    });

    it("refuses '$' in backend.model and backend.url", () => {
      expect(() => write({ ...BACKEND, model: "m/$X" })).toThrow(/"glm-openrouter".*backend\.model/);
      expect(() => write({ ...BACKEND, url: "https://h/${P}/v1" })).toThrow(/backend\.url/);
      expect(leftovers()).toEqual([]);
    });

    it("refuses an existing admin file that is not $version 3, and one that does not parse", () => {
      const d = join(root, "admin");
      mkdirSync(d);
      const f = join(d, "settings.json");
      const env = { QWEN_CODE_SYSTEM_SETTINGS_PATH: f };
      for (const [text, why] of [
        ['{"tools":{"exclude":["glob"]}}', /not "\$version": 3/],
        ['{"$version":2}', /not "\$version": 3/],
        ["[1]", /not "\$version": 3/],
        ["{ not json", /cannot be read or parsed/],
      ] as const) {
        writeFileSync(f, text);
        expect(() => writeAgenticSettings({ backend: BACKEND, env, tmp: root })).toThrow(why);
        expect(() => writeAgenticSettings({ backend: BACKEND, env, tmp: root })).toThrow(/"glm-openrouter"/);
        expect(readFileSync(f, "utf8")).toBe(text);
      }
      expect(leftovers()).toEqual([]);
    });

    it("refuses, and removes its directory, when system-defaults.json cannot be copied", () => {
      const d = join(root, "admin2");
      mkdirSync(d);
      writeFileSync(join(d, "settings.json"), '{"$version":3}');
      mkdirSync(join(d, "system-defaults.json")); // a directory: copyFileSync fails
      expect(() =>
        writeAgenticSettings({ backend: BACKEND, env: { QWEN_CODE_SYSTEM_SETTINGS_PATH: join(d, "settings.json") }, tmp: root }),
      ).toThrow();
      expect(leftovers()).toEqual([]);
    });

    it("still only WARNs for a refused header", () => {
      const h = write({ ...BACKEND, headers: { Authorization: "x", "X-Leak": "$HOME" } });
      expect(h.entry.generationConfig.customHeaders).toEqual({});
      expect(warns("agentic_header_refused")).toHaveLength(2);
    });
  });

  it("throws when the temp directory is unusable", () => {
    const blocker = join(root, "not-a-dir");
    writeFileSync(blocker, "x");
    expect(() => writeAgenticSettings({ backend: BACKEND, env: {}, tmp: blocker })).toThrow();
  });
});

describe("writeAgenticSettings: an existing system settings file", () => {
  function adminDir(): string {
    const d = join(root, "admin");
    mkdirSync(d);
    return d;
  }

  it("merges our entry into a copy; the admin file is never modified", () => {
    const d = adminDir();
    const sysFile = join(d, "settings.json");
    const original =
      '// admin controls\n{\n  "$version": 3,\n  "tools": { "exclude": ["glob"] }, /* keep */\n' +
      '  "model": { "name": "http://not-a-comment" },\n' +
      '  "modelProviders": { "anthropic": [{ "id": "claude-x" }], "openai": [{ "id": "other-model" }, { "id": "z-ai/glm-5.2", "baseUrl": "http://admin-old" }] }\n}\n';
    writeFileSync(sysFile, original);
    const h = writeAgenticSettings({ backend: BACKEND, env: { QWEN_CODE_SYSTEM_SETTINGS_PATH: sysFile }, tmp: root });
    const f = read(h.path);
    expect(f["tools"]).toEqual({ exclude: ["glob"] });
    expect(f["model"]).toEqual({ name: "http://not-a-comment" });
    expect(f["$version"]).toBe(3);
    expect(f["modelProviders"]["anthropic"]).toEqual([{ id: "claude-x" }]);
    // the admin's other openai entry stays; their entry for OUR model id is replaced by ours
    const openai = f["modelProviders"]["openai"] as Array<{ id: string; baseUrl?: string }>;
    expect(openai.map((e) => e.id)).toEqual(["other-model", "z-ai/glm-5.2"]);
    expect(openai[1]!.baseUrl).toBe(BACKEND.url);
    expect(readFileSync(sysFile, "utf8")).toBe(original);
  });

  it("copies the sibling system-defaults.json next to our file", () => {
    const d = adminDir();
    writeFileSync(join(d, "settings.json"), '{"$version":3}');
    writeFileSync(join(d, "system-defaults.json"), '{"$version":3,"tools":{"exclude":["web_fetch"]}}');
    const h = writeAgenticSettings({
      backend: BACKEND,
      env: { QWEN_CODE_SYSTEM_SETTINGS_PATH: join(d, "settings.json") },
      tmp: root,
    });
    const copy = join(h.dir, "system-defaults.json");
    expect(read(copy)).toEqual({ $version: 3, tools: { exclude: ["web_fetch"] } });
    expect(statSync(copy).mode & 0o777).toBe(0o600);
  });

  it("finds system-defaults.json beside the settings path even when the settings file is absent", () => {
    const d = adminDir();
    writeFileSync(join(d, "system-defaults.json"), '{"$version":3}');
    const h = writeAgenticSettings({
      backend: BACKEND,
      env: { QWEN_CODE_SYSTEM_SETTINGS_PATH: join(d, "settings.json") },
      tmp: root,
    });
    expect(existsSync(join(h.dir, "system-defaults.json"))).toBe(true);
  });

  it("does not copy defaults when QWEN_CODE_SYSTEM_DEFAULTS_PATH already points elsewhere", () => {
    const d = adminDir();
    writeFileSync(join(d, "settings.json"), '{"$version":3}');
    writeFileSync(join(d, "system-defaults.json"), '{"$version":3}');
    const h = writeAgenticSettings({
      backend: BACKEND,
      env: {
        QWEN_CODE_SYSTEM_SETTINGS_PATH: join(d, "settings.json"),
        QWEN_CODE_SYSTEM_DEFAULTS_PATH: join(d, "elsewhere.json"),
      },
      tmp: root,
    });
    expect(existsSync(join(h.dir, "system-defaults.json"))).toBe(false);
  });
});

describe("defaultSystemSettingsPath and parseJsonc", () => {
  it("honours the env var, else the platform default", () => {
    expect(defaultSystemSettingsPath({ QWEN_CODE_SYSTEM_SETTINGS_PATH: "/x/s.json" }, "darwin")).toBe("/x/s.json");
    expect(defaultSystemSettingsPath({}, "darwin")).toBe("/Library/Application Support/QwenCode/settings.json");
    expect(defaultSystemSettingsPath({}, "linux")).toBe("/etc/qwen-code/settings.json");
    expect(defaultSystemSettingsPath({}, "win32")).toBe("C:\\ProgramData\\qwen-code\\settings.json");
  });

  it("strips comments but not '//' or '/*' inside strings", () => {
    expect(parseJsonc('// a\n{"u":"http://x/*y*/", /* b */ "v":1, "w":"q\\"//"}')).toEqual({
      u: "http://x/*y*/",
      v: 1,
      w: 'q"//',
    });
  });
});

describe("sweepAgenticSettingsDirs", () => {
  function deadPid(): number {
    const r = spawnSync(process.execPath, ["-e", "process.stdout.write(String(process.pid))"], { encoding: "utf8" });
    return Number(r.stdout);
  }
  const mk = (name: string): string => {
    const d = join(root, name);
    mkdirSync(d);
    writeFileSync(join(d, "settings.json"), "{}");
    return d;
  };

  it("removes directories of dead pids and nothing else", () => {
    const dead = mk(`qwen-agentic-${deadPid()}-abc123`);
    const own = mk(`qwen-agentic-${process.pid}-abc123`);
    const parent = mk(`qwen-agentic-${process.ppid}-abc123`); // alive: another supervisor's live spawn
    const unrelated = mk("something-else");
    const noPid = mk("qwen-agentic-xyz");
    const target = mk("symlink-target");
    const link = join(root, `qwen-agentic-${deadPid()}-link`);
    symlinkSync(target, link);

    expect(sweepAgenticSettingsDirs(root)).toBe(1);
    expect(existsSync(dead)).toBe(false);
    for (const kept of [own, parent, unrelated, noPid, target]) expect(existsSync(kept)).toBe(true);
    expect(existsSync(join(target, "settings.json"))).toBe(true); // never followed a symlink
    expect(existsSync(link)).toBe(true);
  });

  it("returns 0 for a missing temp dir", () => {
    expect(sweepAgenticSettingsDirs(join(root, "missing"))).toBe(0);
  });
});
