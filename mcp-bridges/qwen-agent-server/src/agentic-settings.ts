// SPDX-License-Identifier: MIT
//
// agentic-settings.ts — the per-spawn qwen-code system settings file (beads
// yrv7, cimn; design C2).
//
// The agentic path (qwen_spawn / qwen_oneshot / qwen_dispatch) runs a qwen-code
// CLI that makes the HTTP request itself. `@qwen-code/sdk` has no body or header
// channel, so the supervisor hands the CLI a SYSTEM settings file
// (QWEN_CODE_SYSTEM_SETTINGS_PATH) carrying one `modelProviders.openai` entry for
// the chosen backend:
//
//   - `generationConfig.extra_body` carries the backend's OpenRouter `provider`
//     object and `generationConfig.customHeaders` its custom headers, so both
//     reach the tool-calling request.
//   - The system layer is applied last and `modelProviders` replaces (not merges)
//     across layers, so no user or project `.qwen/settings.json` entry for the same
//     model id can redirect the backend's URL or key (cimn). The entry is written
//     for EVERY agentic spawn for that reason, not only when provider or headers
//     are set.
//   - `extra_body` and `customHeaders` are always written (possibly `{}`). At
//     runtime qwen-code takes EVERY generationConfig field from the entry
//     (ModelsConfig.applyResolvedModelDefaults), so no user, project or admin
//     `model.generationConfig` (extra_body, samplingParams, timeout, ...) applies
//     to an agentic spawn; measured on 0.15.2 and 0.15.6. Writing the two fields
//     explicitly keeps that true if a later qwen-code falls through per field, as
//     resolveGenerationConfig does on paper.
//
// The API key is never written: `envKey` names OPENAI_API_KEY, which the session
// puts in the CLI's environment.

import {
  chmodSync,
  copyFileSync,
  existsSync,
  lstatSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { createLogger } from "./log.js";
import { declaredProvider } from "./openai-compat.js";
import type { Backend } from "./types.js";

const log = createLogger("agentic-settings");

/** Directory prefix; the owning supervisor pid follows, so the startup sweep can tell orphans from live spawns. */
const DIR_PREFIX = "qwen-agentic-";

/**
 * Header names that look like they carry a credential; refused for the settings
 * file (it is not a credential channel). A substring match, any case, so
 * `X-Auth-Token`, `apikey`, `x-goog-api-key` and `X-Session-Id` are all caught.
 * `X-Title` and `HTTP-Referer` (attribution) do not match.
 */
const CREDENTIAL_HEADER = /auth|key|token|secret|cookie|password|credential|session/i;

export interface AgenticEntry {
  id: string;
  envKey: "OPENAI_API_KEY";
  baseUrl: string;
  generationConfig: {
    extra_body: Record<string, unknown>;
    customHeaders: Record<string, string>;
  };
}

export interface BuiltEntry {
  entry: AgenticEntry;
  /** Header names left out, with the reason. Names only: values are never logged. */
  refusedHeaders: Array<{ name: string; reason: "credential_header" | "dollar_in_value" | "not_a_string" }>;
  /** True when a declared provider was left out because a string in it contains `$`. */
  providerRefused: boolean;
}

/**
 * The `modelProviders.openai` entry for a backend. Pure.
 *
 * The CLI expands `$VAR` / `${VAR}` in every settings string, from its own
 * environment, which is how a header value could carry a secret into a request.
 * A header value or a provider string containing `$` is therefore refused, as is
 * any credential-looking header name.
 */
export function buildAgenticEntry(backend: Backend): BuiltEntry {
  const refusedHeaders: BuiltEntry["refusedHeaders"] = [];
  const customHeaders: Record<string, string> = {};
  for (const [name, value] of Object.entries(backend.headers ?? {})) {
    if (CREDENTIAL_HEADER.test(name)) {
      refusedHeaders.push({ name, reason: "credential_header" });
    } else if (typeof value !== "string") {
      refusedHeaders.push({ name, reason: "not_a_string" });
    } else if (value.includes("$")) {
      refusedHeaders.push({ name, reason: "dollar_in_value" });
    } else {
      customHeaders[name] = value;
    }
  }

  const extra_body: Record<string, unknown> = {};
  let providerRefused = false;
  const provider = declaredProvider(backend);
  if (provider !== undefined) {
    if (JSON.stringify(provider).includes("$")) providerRefused = true;
    else extra_body["provider"] = provider;
  }

  const entry: AgenticEntry = {
    id: backend.model,
    envKey: "OPENAI_API_KEY",
    baseUrl: backend.url,
    generationConfig: { extra_body, customHeaders },
  };
  return { entry, refusedHeaders, providerRefused };
}

/** qwen-code's default system settings path (cli.js getSystemSettingsPath). */
export function defaultSystemSettingsPath(
  env: NodeJS.ProcessEnv = process.env,
  platform: NodeJS.Platform = process.platform,
): string {
  const fromEnv = env["QWEN_CODE_SYSTEM_SETTINGS_PATH"];
  if (fromEnv !== undefined && fromEnv !== "") return fromEnv;
  if (platform === "darwin") return "/Library/Application Support/QwenCode/settings.json";
  if (platform === "win32") return "C:\\ProgramData\\qwen-code\\settings.json";
  return "/etc/qwen-code/settings.json";
}

/** JSON with `//` and block comments, as qwen-code reads its settings files. */
export function parseJsonc(text: string): unknown {
  let out = "";
  let i = 0;
  let inStr = false;
  while (i < text.length) {
    const c = text[i]!;
    const n = text[i + 1];
    if (inStr) {
      out += c;
      if (c === "\\") {
        out += n ?? "";
        i += 2;
        continue;
      }
      if (c === '"') inStr = false;
      i++;
    } else if (c === '"') {
      inStr = true;
      out += c;
      i++;
    } else if (c === "/" && n === "/") {
      while (i < text.length && text[i] !== "\n") i++;
    } else if (c === "/" && n === "*") {
      i += 2;
      while (i < text.length && !(text[i] === "*" && text[i + 1] === "/")) i++;
      i += 2;
    } else {
      out += c;
      i++;
    }
  }
  return JSON.parse(out);
}

function isObject(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

export interface AgenticSettings {
  /** Directory holding the file; mode 0700, removed by `cleanup()`. */
  dir: string;
  /** The settings file to hand the CLI as QWEN_CODE_SYSTEM_SETTINGS_PATH. */
  path: string;
  /** The entry as written: what the spawn actually carries (after any refusals). */
  entry: AgenticEntry;
  /** Idempotent. */
  cleanup(): void;
}

const live = new Set<AgenticSettings>();

export interface WriteOpts {
  backend: Backend;
  /** The supervisor's environment (for an existing system settings file); default process.env. */
  env?: NodeJS.ProcessEnv;
  platform?: NodeJS.Platform;
  /** Parent of the per-spawn directory; default os.tmpdir(). */
  tmp?: string;
}

/** A spawn the settings file cannot serve faithfully; the message names the backend and the reason. */
export class AgenticSettingsError extends Error {
  constructor(backend: Backend, reason: string) {
    super(`agentic spawn refused for backend "${backend.id}": ${reason}`);
    this.name = "AgenticSettingsError";
  }
}

/**
 * Write the per-spawn system settings file for `backend` and return a handle.
 *
 * FAILS CLOSED: it throws (before anything is written, or after removing what
 * was) rather than let a spawn run without what the backend declares:
 *   - `$` in `provider`, `model` or `url`: the CLI expands `$VAR` / `${VAR}` in
 *     every settings string from its own environment, so the value would not
 *     arrive as declared;
 *   - an existing admin system settings file (QWEN_CODE_SYSTEM_SETTINGS_PATH,
 *     else the platform default) that is not `$version: 3` or does not parse:
 *     it cannot be merged and the CLI would migrate it in place, so its admin
 *     controls would be lost;
 *   - any filesystem error, including an unreadable system-defaults.json.
 * Header refusals (credential-like names, `$` in a value) are not fatal: headers
 * are attribution, not a pin; they are left out with a WARN.
 *
 * A `$version: 3` admin file is copied in and our `modelProviders.openai` entry
 * merged into the copy (its other entries stay); its sibling system-defaults.json
 * is copied beside it (the CLI looks for it next to the settings file) unless
 * QWEN_CODE_SYSTEM_DEFAULTS_PATH already points elsewhere.
 */
export function writeAgenticSettings(w: WriteOpts): AgenticSettings {
  const env = w.env ?? process.env;
  const { backend } = w;
  const built = buildAgenticEntry(backend);

  for (const r of built.refusedHeaders) {
    log.warn(
      { event_type: "agentic_header_refused", backend_id: backend.id, header_name: r.name, reason: r.reason },
      "backend header left out of the agentic settings file",
    );
  }
  if (built.providerRefused) {
    throw new AgenticSettingsError(
      backend,
      "backend.provider contains '$', which qwen-code would expand from its environment; remove it from the provider object",
    );
  }
  for (const field of ["model", "url"] as const) {
    if (backend[field].includes("$")) {
      throw new AgenticSettingsError(
        backend,
        `backend.${field} contains '$', which qwen-code would expand from its environment`,
      );
    }
  }

  const existingPath = defaultSystemSettingsPath(env, w.platform);
  let base: Record<string, unknown> = {};
  if (existsSync(existingPath)) {
    let parsed: unknown;
    try {
      parsed = parseJsonc(readFileSync(existingPath, "utf8"));
    } catch (err) {
      throw new AgenticSettingsError(
        backend,
        `existing system settings file ${existingPath} cannot be read or parsed (${err instanceof Error ? err.message : String(err)}); ` +
          "fix or remove it, or point QWEN_CODE_SYSTEM_SETTINGS_PATH elsewhere",
      );
    }
    if (!isObject(parsed) || parsed["$version"] !== 3) {
      throw new AgenticSettingsError(
        backend,
        `existing system settings file ${existingPath} is not "$version": 3, so it cannot be merged and qwen-code would migrate it in place; ` +
          "upgrade it to version 3 or point QWEN_CODE_SYSTEM_SETTINGS_PATH elsewhere",
      );
    }
    base = parsed;
  }

  const modelProviders = isObject(base["modelProviders"]) ? base["modelProviders"] : {};
  const others = Array.isArray(modelProviders["openai"])
    ? (modelProviders["openai"] as unknown[]).filter((e) => !(isObject(e) && e["id"] === backend.model))
    : [];
  const settings = {
    ...base,
    $version: 3,
    modelProviders: { ...modelProviders, openai: [...others, built.entry] },
  };

  const dir = mkdtempSync(join(w.tmp ?? tmpdir(), `${DIR_PREFIX}${process.pid}-`));
  const handle: AgenticSettings = {
    dir,
    path: join(dir, "settings.json"),
    entry: built.entry,
    cleanup() {
      if (!live.delete(handle)) return;
      rmSync(dir, { recursive: true, force: true });
    },
  };
  live.add(handle);
  try {
    chmodSync(dir, 0o700);
    writeFileSync(handle.path, JSON.stringify(settings, null, 2), { mode: 0o600 });
    chmodSync(handle.path, 0o600);
    const defaultsEnv = env["QWEN_CODE_SYSTEM_DEFAULTS_PATH"];
    if (defaultsEnv === undefined || defaultsEnv === "") {
      const defaultsSrc = join(dirname(existingPath), "system-defaults.json");
      if (existsSync(defaultsSrc)) {
        const dst = join(dir, "system-defaults.json");
        copyFileSync(defaultsSrc, dst);
        chmodSync(dst, 0o600);
      }
    }
  } catch (err) {
    handle.cleanup();
    throw err;
  }
  return handle;
}

/**
 * Remove orphaned per-spawn directories left by supervisors that died without
 * cleaning up (SIGKILL, crash). Scoped to our own prefix; a directory is an orphan
 * only when it is a real directory (not a symlink) owned by this user and its
 * embedded pid is not a live process. Returns the number removed.
 */
export function sweepAgenticSettingsDirs(tmp: string = tmpdir()): number {
  let removed = 0;
  let names: string[];
  try {
    names = readdirSync(tmp);
  } catch {
    return 0;
  }
  const uid = typeof process.getuid === "function" ? process.getuid() : undefined;
  for (const name of names) {
    const m = /^qwen-agentic-(\d+)-/.exec(name);
    if (m === null) continue;
    const pid = Number(m[1]);
    if (pid === process.pid || pidAlive(pid)) continue;
    const full = join(tmp, name);
    try {
      const st = lstatSync(full);
      if (!st.isDirectory() || (uid !== undefined && st.uid !== uid)) continue;
      rmSync(full, { recursive: true, force: true });
      removed++;
    } catch {
      /* raced with another sweeper, or unreadable: leave it */
    }
  }
  if (removed > 0) {
    log.info({ event_type: "agentic_settings_sweep", removed }, "removed orphaned per-spawn settings directories");
  }
  return removed;
}

function pidAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return (err as NodeJS.ErrnoException).code === "EPERM";
  }
}

/** Test helper: remove every directory this process still holds. */
export function _cleanupAllAgenticSettings(): void {
  for (const h of [...live]) h.cleanup();
}
