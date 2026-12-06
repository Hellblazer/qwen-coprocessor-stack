// SPDX-License-Identifier: MIT
//
// Startup version check of the real qwen-code binary (bead yrv7, design risk 4).
// Uses stub binaries; never runs a real qwen.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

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

import { TESTED_QWEN_CLI_VERSIONS, _resetCliVersionCache, checkQwenCliVersion } from "../src/cli-version.js";

let dir: string;
beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), "cli-version-test-"));
  logCapture.lines.length = 0;
  _resetCliVersionCache();
});
afterEach(() => rmSync(dir, { recursive: true, force: true }));

function stub(name: string, body: string): string {
  const p = join(dir, name);
  writeFileSync(p, `#!/usr/bin/env bash\n${body}\n`);
  chmodSync(p, 0o755);
  return p;
}
const events = (e: string) => logCapture.lines.filter((a) => (a[0] as { event_type?: string })?.event_type === e);

describe("checkQwenCliVersion", () => {
  it("says nothing for each tested version", async () => {
    for (const v of TESTED_QWEN_CLI_VERSIONS) {
      expect(await checkQwenCliVersion(stub(`q-${v}`, `echo ${v}`))).toBe(v);
    }
    expect(logCapture.lines).toEqual([]);
  });

  it("WARNs agentic_cli_version_untested for another version", async () => {
    const bin = stub("q-new", "echo 0.16.0");
    expect(await checkQwenCliVersion(bin)).toBe("0.16.0");
    const w = events("agentic_cli_version_untested");
    expect(w).toHaveLength(1);
    expect(w[0]![0]).toMatchObject({ version: "0.16.0", tested: ["0.15.2", "0.15.6"], qwen_real_bin: bin });
  });

  it("runs the binary once per process", async () => {
    const counter = join(dir, "count");
    const bin = stub("q-count", `echo x >> '${counter}'; echo 0.16.0`);
    await checkQwenCliVersion(bin);
    await checkQwenCliVersion(bin);
    await checkQwenCliVersion(bin);
    const { readFileSync } = await import("node:fs");
    expect(readFileSync(counter, "utf8").trim().split("\n")).toHaveLength(1);
    expect(events("agentic_cli_version_untested")).toHaveLength(1);
  });

  it("never rejects: a missing binary, a failing one and garbage output WARN unreadable", async () => {
    expect(await checkQwenCliVersion(join(dir, "missing"))).toBeUndefined();
    expect(await checkQwenCliVersion(stub("q-fail", "exit 3"))).toBeUndefined();
    expect(await checkQwenCliVersion(stub("q-junk", "echo hello"))).toBeUndefined();
    expect(events("agentic_cli_version_unreadable")).toHaveLength(3);
    expect(events("agentic_cli_version_untested")).toHaveLength(0);
  });
});
