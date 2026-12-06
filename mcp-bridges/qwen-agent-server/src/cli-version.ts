// SPDX-License-Identifier: MIT
//
// cli-version.ts — startup check of the real qwen-code binary (bead yrv7,
// design risk 4).
//
// The agentic pin rides on qwen-code internals (the system settings file, the
// modelProviders replace strategy, the per-entry generationConfig). They are
// verified only against the versions in TESTED_QWEN_CLI_VERSIONS. When the
// bridge path runs an untested binary the supervisor says so once; it never
// blocks or fails a spawn. The SDK's bundled CLI is fixed by package-lock.json
// and is checked by tests/integration/agentic-provider.test.ts instead.

import { execFile } from "node:child_process";
import { createLogger } from "./log.js";

const log = createLogger("cli-version");

/** qwen-code versions tests/integration/agentic-provider.test.ts passes on: the SDK's bundled CLI and the Homebrew binary. */
export const TESTED_QWEN_CLI_VERSIONS: readonly string[] = ["0.15.2", "0.15.6"];

const TIMEOUT_MS = 5_000;

const checked = new Map<string, Promise<string | undefined>>();

/**
 * Run `<bin> --version` once per process per binary and WARN
 * `agentic_cli_version_untested` when the version is outside the tested set.
 * Resolves to the reported version, or undefined when it could not be read
 * (WARN `agentic_cli_version_unreadable`). Never rejects, never throws.
 */
export function checkQwenCliVersion(bin: string): Promise<string | undefined> {
  const prior = checked.get(bin);
  if (prior !== undefined) return prior;
  const p = new Promise<string | undefined>((resolve) => {
    try {
      execFile(bin, ["--version"], { timeout: TIMEOUT_MS, encoding: "utf8" }, (err, stdout) => {
        const version = /\d+\.\d+\.\d+(?:[-+][\w.]+)?/.exec(String(stdout))?.[0];
        if (err || version === undefined) {
          log.warn(
            { event_type: "agentic_cli_version_unreadable", qwen_real_bin: bin, err: err?.message },
            "could not read the qwen-code version; the agentic provider pin is unverified on this binary",
          );
          resolve(undefined);
          return;
        }
        if (!TESTED_QWEN_CLI_VERSIONS.includes(version)) {
          log.warn(
            { event_type: "agentic_cli_version_untested", qwen_real_bin: bin, version, tested: TESTED_QWEN_CLI_VERSIONS },
            "qwen-code version is outside the tested set; the agentic provider pin (per-spawn system settings) is unverified on it",
          );
        }
        resolve(version);
      });
    } catch (err) {
      log.warn(
        { event_type: "agentic_cli_version_unreadable", qwen_real_bin: bin, err: err instanceof Error ? err.message : String(err) },
        "could not run the qwen-code binary for its version",
      );
      resolve(undefined);
    }
  });
  checked.set(bin, p);
  return p;
}

/** Test helper: forget the per-process cache. */
export function _resetCliVersionCache(): void {
  checked.clear();
}
