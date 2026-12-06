// SPDX-License-Identifier: MIT
//
// Tests for SessionPool — LRU eviction, reaper, and env-var overrides.
// All QwenSession construction is mocked; no SDK or network calls.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Backend } from "../src/types.js";

// ─────────────────────────────────────────────────────────────────
// Hoisted mock state — must be defined before vi.mock calls

const { mockSessions, MockSession, getMockCounter, resetMockCounter } = vi.hoisted(() => {
  let _counter = 0;
  const _sessions: Map<string, InstanceType<typeof MS>> = new Map();

  // The pool stores these as `PooledSession` (Map<string, PooledSession>), but
  // MS adds test-only control members (`stopCalled`, `setState`) absent from
  // that interface. `vi.mock` below replaces `QwenSession` wholesale, so a
  // retrieved session IS an MS at runtime — hence retrieval sites widen via
  // `as unknown as InstanceType<typeof MockSession>` to reach the mock members.
  // The double-cast is safe (not a silenced error); a single `as` would wrongly
  // require PooledSession to extend MS.
  class MS {
    readonly task_id: string;
    readonly backend: { id: string };
    last_polled_at: number = Date.now();
    private _state: "running" | "idle" | "complete" | "error" = "running";
    stopCalled = false;

    constructor(backend: { id: string; url: string; model: string; tier: string; capacity: string }, _prompt: string, _opts: unknown) {
      this.task_id = `q-mock-${++_counter}`;
      this.backend = backend;
      _sessions.set(this.task_id, this);
    }

    get state() { return this._state; }
    setState(s: MS["_state"]) { this._state = s; }

    stop() {
      this.stopCalled = true;
      this._state = "complete";
    }

    poll(_opts: unknown) {
      return {
        state: this._state,
        recent_events: [],
        more_events_available: false,
        latest_event_id: "",
      };
    }

    send(_msg: string) { /* noop */ }
  }

  return {
    mockSessions: _sessions,
    MockSession: MS,
    getMockCounter: () => _counter,
    resetMockCounter: () => { _counter = 0; _sessions.clear(); },
  };
});

const DEFAULT_BACKEND = {
  id: "local-27b",
  url: "http://localhost:8080/v1",
  model: "qwen3.6-27b-instruct",
  tier: "local" as const,
  capacity: "fast" as const,
};

// Mutable holder so a test can make chooseBackend return a headers-bearing
// backend (RDR-012 S2). Reset to the default in beforeEach.
const backendHolder = vi.hoisted(() => ({ current: null as unknown }));

// Capture pool log lines so the WARN-once can be asserted (RDR-012 S2).
const logCapture = vi.hoisted(() => ({ lines: [] as unknown[][] }));
vi.mock("../src/log.js", () => {
  const make = () => {
    const rec = (...args: unknown[]) => { logCapture.lines.push(args); };
    return { info: rec, warn: rec, error: rec, debug: rec, trace: rec, fatal: rec, child: () => make() };
  };
  return { createLogger: () => make() };
});

vi.mock("../src/session.js", () => ({
  QwenSession: MockSession,
  _resetEventSeq: () => { /* noop */ },
}));

// Mock backends so loadBackends() is predictable
vi.mock("../src/backends.js", () => {
  return {
    loadBackends: () => [backendHolder.current],
    chooseBackend: async () => backendHolder.current,
    getCachedHealth: async () => true,
    resetHealthCache: () => { /* noop */ },
    // pool.spawnSession calls this to fill in budget defaults after
    // backend choice (v0.7). Returns zero-disabled to match prior
    // behaviour for tests that don't exercise the budget surface.
    getSessionBudgetDefaults: () => ({ max_context_tokens: 0, max_tool_calls: 0 }),
  };
});

// ─────────────────────────────────────────────────────────────────
// Import pool functions AFTER mocks are set up

import {
  createPool,
  spawnSession,
  removeSession,
  lruEvict,
  reapSweep,
  warnAgenticHeadersDropped,
} from "../src/pool.js";

// ─────────────────────────────────────────────────────────────────
// Helpers

const LOCAL_BACKEND: Backend = {
  id: "local-27b",
  url: "http://localhost:8080/v1",
  model: "qwen3.6-27b-instruct",
  tier: "local",
  capacity: "fast",
};

// ─────────────────────────────────────────────────────────────────
// Tests

describe("SessionPool", () => {
  beforeEach(() => {
    resetMockCounter();
    backendHolder.current = { ...DEFAULT_BACKEND };
    logCapture.lines.length = 0;
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllEnvs();
  });

  // ── Cap defaults ────────────────────────────────────────────

  describe("cap defaults", () => {
    it("defaults to MAX_SESSIONS=3 when env var not set", () => {
      vi.stubEnv("QWEN_SUPERVISOR_MAX_SESSIONS", "");
      const pool = createPool();
      expect(pool.maxSessions).toBe(3);
    });

    it("reads MAX_SESSIONS from env var", () => {
      vi.stubEnv("QWEN_SUPERVISOR_MAX_SESSIONS", "5");
      const pool = createPool();
      expect(pool.maxSessions).toBe(5);
    });

    it("defaults to IDLE_TTL_MS=1800000 when env var not set", () => {
      vi.stubEnv("QWEN_SUPERVISOR_IDLE_TTL_MS", "");
      const pool = createPool();
      expect(pool.idleTtlMs).toBe(30 * 60 * 1000);
    });

    it("reads IDLE_TTL_MS from env var", () => {
      vi.stubEnv("QWEN_SUPERVISOR_IDLE_TTL_MS", "60000");
      const pool = createPool();
      expect(pool.idleTtlMs).toBe(60000);
    });
  });

  // ── LRU eviction ────────────────────────────────────────────

  describe("LRU eviction at cap", () => {
    it("does not evict when below cap", async () => {
      vi.stubEnv("QWEN_SUPERVISOR_MAX_SESSIONS", "3");
      const pool = createPool();

      await spawnSession(pool, "task A", {});
      await spawnSession(pool, "task B", {});
      // Two sessions, cap is 3 — no eviction yet
      expect(pool.sessions.size).toBe(2);
      const stoppedAny = [...pool.sessions.values()].some(
        (s) => (s as unknown as InstanceType<typeof MockSession>).stopCalled
      );
      expect(stoppedAny).toBe(false);
    });

    it("evicts completed sessions first at cap", async () => {
      vi.stubEnv("QWEN_SUPERVISOR_MAX_SESSIONS", "2");
      const pool = createPool();

      const s1 = await spawnSession(pool, "task A", {});
      const s2 = await spawnSession(pool, "task B", {});
      // Mark s1 as complete
      (pool.sessions.get(s1.task_id) as unknown as InstanceType<typeof MockSession>).setState("complete");

      // Spawn third — s1 should be evicted (complete before LRU)
      await spawnSession(pool, "task C", {});
      expect(pool.sessions.has(s1.task_id)).toBe(false);
      expect(pool.sessions.has(s2.task_id)).toBe(true);
    });

    it("evicts error sessions before LRU when multiple terminal states exist", async () => {
      vi.stubEnv("QWEN_SUPERVISOR_MAX_SESSIONS", "2");
      const pool = createPool();

      const s1 = await spawnSession(pool, "task A", {});
      const s2 = await spawnSession(pool, "task B", {});
      // Mark s2 as error
      (pool.sessions.get(s2.task_id) as unknown as InstanceType<typeof MockSession>).setState("error");

      await spawnSession(pool, "task C", {});
      // s2 should be evicted (error state)
      expect(pool.sessions.has(s2.task_id)).toBe(false);
      expect(pool.sessions.has(s1.task_id)).toBe(true);
    });

    it("evicts oldest by last_polled_at when no terminal sessions", async () => {
      vi.stubEnv("QWEN_SUPERVISOR_MAX_SESSIONS", "2");
      const pool = createPool();

      const s1 = await spawnSession(pool, "task A", {});
      // Advance time so s1 was polled long ago
      vi.setSystemTime(Date.now() + 1000);
      const s2 = await spawnSession(pool, "task B", {});
      // s1 has older last_polled_at
      const session1 = pool.sessions.get(s1.task_id) as unknown as InstanceType<typeof MockSession>;
      const session2 = pool.sessions.get(s2.task_id) as unknown as InstanceType<typeof MockSession>;
      // Force s1 to have older poll time
      session1.last_polled_at = Date.now() - 5000;
      session2.last_polled_at = Date.now();

      await spawnSession(pool, "task C", {});
      expect(pool.sessions.has(s1.task_id)).toBe(false);
      expect(pool.sessions.has(s2.task_id)).toBe(true);
    });

    it("calls stop() on evicted session", async () => {
      vi.stubEnv("QWEN_SUPERVISOR_MAX_SESSIONS", "1");
      const pool = createPool();

      const s1 = await spawnSession(pool, "task A", {});
      const evicted = pool.sessions.get(s1.task_id) as unknown as InstanceType<typeof MockSession>;
      expect(evicted).toBeDefined();

      await spawnSession(pool, "task B", {});
      expect(evicted.stopCalled).toBe(true);
    });
  });

  // ── Reaper ──────────────────────────────────────────────────

  describe("reaper sweep", () => {
    it("reaps idle sessions beyond TTL", async () => {
      vi.stubEnv("QWEN_SUPERVISOR_IDLE_TTL_MS", "60000");
      const pool = createPool();

      const s1 = await spawnSession(pool, "task A", {});
      const session1 = pool.sessions.get(s1.task_id) as unknown as InstanceType<typeof MockSession>;

      // Idle session past TTL — should be reaped.
      session1.setState("idle");
      session1.last_polled_at = Date.now() - 70000;

      reapSweep(pool);
      expect(pool.sessions.has(s1.task_id)).toBe(false);
      expect(session1.stopCalled).toBe(true);
    });

    it("does not reap sessions polled within TTL", async () => {
      vi.stubEnv("QWEN_SUPERVISOR_IDLE_TTL_MS", "60000");
      const pool = createPool();

      const s1 = await spawnSession(pool, "task A", {});
      const session1 = pool.sessions.get(s1.task_id) as unknown as InstanceType<typeof MockSession>;

      // Last polled 30 seconds ago (within 60s TTL)
      session1.setState("idle");
      session1.last_polled_at = Date.now() - 30000;

      reapSweep(pool);
      expect(pool.sessions.has(s1.task_id)).toBe(true);
      expect(session1.stopCalled).toBe(false);
    });

    it("does NOT reap running sessions even when poll-stale (cap is the backstop)", async () => {
      vi.stubEnv("QWEN_SUPERVISOR_IDLE_TTL_MS", "60000");
      const pool = createPool();

      const s1 = await spawnSession(pool, "task A", {});
      const session1 = pool.sessions.get(s1.task_id) as unknown as InstanceType<typeof MockSession>;

      // Running session, not polled in 70s — the inner Qwen could be in
      // a long tool call. Reaper must skip it; lruEvict is the backstop
      // when the pool is at cap.
      session1.setState("running");
      session1.last_polled_at = Date.now() - 70000;

      reapSweep(pool);
      expect(pool.sessions.has(s1.task_id)).toBe(true);
      expect(session1.stopCalled).toBe(false);
    });

    it("reaps stale terminal (complete/error) sessions", async () => {
      vi.stubEnv("QWEN_SUPERVISOR_IDLE_TTL_MS", "60000");
      const pool = createPool();

      const s1 = await spawnSession(pool, "task A", {});
      const s2 = await spawnSession(pool, "task B", {});
      const session1 = pool.sessions.get(s1.task_id) as unknown as InstanceType<typeof MockSession>;
      const session2 = pool.sessions.get(s2.task_id) as unknown as InstanceType<typeof MockSession>;

      session1.setState("complete");
      session2.setState("error");
      session1.last_polled_at = Date.now() - 70000;
      session2.last_polled_at = Date.now() - 70000;

      reapSweep(pool);
      expect(pool.sessions.has(s1.task_id)).toBe(false);
      expect(pool.sessions.has(s2.task_id)).toBe(false);
    });
  });

  // ── removeSession ───────────────────────────────────────────

  describe("removeSession", () => {
    it("removes a session from the pool", async () => {
      const pool = createPool();
      const s = await spawnSession(pool, "task A", {});
      removeSession(pool, s.task_id);
      expect(pool.sessions.has(s.task_id)).toBe(false);
    });

    it("is idempotent on unknown task_id", () => {
      const pool = createPool();
      expect(() => removeSession(pool, "nonexistent")).not.toThrow();
    });
  });

  // ── lruEvict directly ─────────────────────────────────────

  describe("lruEvict", () => {
    it("is a no-op when pool is below cap", async () => {
      vi.stubEnv("QWEN_SUPERVISOR_MAX_SESSIONS", "5");
      const pool = createPool();
      await spawnSession(pool, "task A", {});
      await spawnSession(pool, "task B", {});

      lruEvict(pool);
      expect(pool.sessions.size).toBe(2);
    });
  });

  // ── HTTP-Referer WARN-once (RDR-012 §Decision item 2, narrowed by bead yrv7) ──
  // The agentic path carries provider and custom headers through the per-spawn
  // settings file. The one header that does not arrive is HTTP-Referer on
  // openrouter.ai, which qwen-code's OpenRouter class overwrites.
  describe("warnAgenticHeadersDropped", () => {
    const OR_BACKEND: Backend = {
      ...LOCAL_BACKEND,
      id: "openrouter",
      url: "https://openrouter.ai/api/v1",
      headers: { "HTTP-Referer": "https://example.com", "X-Title": "app" },
    };

    const headerWarns = () =>
      logCapture.lines.filter(
        (a) => (a[0] as { event_type?: string })?.event_type === "agentic_headers_not_forwarded",
      );

    it("warns once for an openrouter.ai backend declaring HTTP-Referer, naming only that header", () => {
      const pool = createPool();
      warnAgenticHeadersDropped(pool, OR_BACKEND);
      const warns = headerWarns();
      expect(warns).toHaveLength(1);
      const fields = warns[0]![0] as { backend_id?: string; header_names?: string[] };
      expect(fields.backend_id).toBe("openrouter");
      expect(fields.header_names).toEqual(["HTTP-Referer"]);
      // header VALUES must never be logged.
      expect(JSON.stringify(warns)).not.toContain("https://example.com");
    });

    it("matches the header name case-insensitively and a subdomain of openrouter.ai", () => {
      const pool = createPool();
      warnAgenticHeadersDropped(pool, {
        ...OR_BACKEND,
        id: "or-lower",
        url: "https://eu.openrouter.ai/api/v1",
        headers: { "http-referer": "x" },
      });
      expect(headerWarns()).toHaveLength(1);
    });

    it("never warns for X-Title and other custom headers, which are forwarded", () => {
      const pool = createPool();
      warnAgenticHeadersDropped(pool, { ...OR_BACKEND, headers: { "X-Title": "app", "X-Custom": "1" } });
      expect(headerWarns()).toHaveLength(0);
    });

    it("never warns for HTTP-Referer on a non-openrouter.ai URL (qwen-code does not overwrite it there)", () => {
      const pool = createPool();
      warnAgenticHeadersDropped(pool, { ...OR_BACKEND, id: "together", url: "https://api.together.xyz/v1" });
      warnAgenticHeadersDropped(pool, { ...OR_BACKEND, id: "lookalike", url: "https://notopenrouter.ai/v1" });
      warnAgenticHeadersDropped(pool, { ...OR_BACKEND, id: "bad-url", url: "not a url" });
      expect(headerWarns()).toHaveLength(0);
    });

    it("never warns for a backend with no headers (or empty headers), or for provider alone", () => {
      const pool = createPool();
      warnAgenticHeadersDropped(pool, LOCAL_BACKEND); // no headers field
      warnAgenticHeadersDropped(pool, { ...LOCAL_BACKEND, id: "x", headers: {} });
      warnAgenticHeadersDropped(pool, {
        ...OR_BACKEND,
        id: "p",
        headers: {},
        provider: { order: ["friendli/zdr"], allow_fallbacks: false },
      });
      expect(headerWarns()).toHaveLength(0);
      // the provider is forwarded now, so the old agentic_provider_not_forwarded WARN is gone
      expect(
        logCapture.lines.filter(
          (a) => (a[0] as { event_type?: string })?.event_type === "agentic_provider_not_forwarded",
        ),
      ).toHaveLength(0);
    });

    it("does NOT warn again for the same backend.id (dedup at pool level), but does for another", () => {
      const pool = createPool();
      warnAgenticHeadersDropped(pool, OR_BACKEND);
      warnAgenticHeadersDropped(pool, OR_BACKEND);
      warnAgenticHeadersDropped(pool, OR_BACKEND);
      expect(headerWarns()).toHaveLength(1);
      warnAgenticHeadersDropped(pool, { ...OR_BACKEND, id: "together" });
      expect(headerWarns()).toHaveLength(2);
    });

    it("fires on the spawn path, once across multiple spawns to the same backend", async () => {
      backendHolder.current = OR_BACKEND;
      const pool = createPool();
      await spawnSession(pool, "task A", {});
      await spawnSession(pool, "task B", {});
      expect(headerWarns()).toHaveLength(1);
    });

    it("dedup survives a backend-list hot-reload (Set lives on the persistent pool)", async () => {
      // refreshPoolBackends() splices pool.backends in place — the pool object
      // (and its headersWarned Set) persists, so a same-id backend re-added by a
      // config hot-reload must NOT re-warn. Simulate the in-place list swap.
      backendHolder.current = OR_BACKEND;
      const pool = createPool();
      await spawnSession(pool, "task A", {});
      pool.backends.splice(0, pool.backends.length, { ...OR_BACKEND });
      await spawnSession(pool, "task B", {});
      expect(headerWarns()).toHaveLength(1);
    });
  });

  // ── pin_only hint in the no-backend error (bead 9jui) ──────

  describe("no backend available", () => {
    it("tells an unpinned caller that pin-only backends exist and how to select one", async () => {
      backendHolder.current = null;
      const pool = createPool();
      pool.backends.splice(0, pool.backends.length, { ...LOCAL_BACKEND, id: "paid", pin_only: true });
      await expect(spawnSession(pool, "task", {})).rejects.toThrow(/^no backend available; pin-only backends exist \[paid\].*opts\.backend/);
    });

    it("keeps the plain message without pin_only backends, and for a failed explicit pin", async () => {
      backendHolder.current = null;
      const pool = createPool();
      pool.backends.splice(0, pool.backends.length, { ...LOCAL_BACKEND });
      await expect(spawnSession(pool, "task", {})).rejects.toThrow(/^no backend available$/);
      pool.backends.splice(0, pool.backends.length, { ...LOCAL_BACKEND, id: "paid", pin_only: true });
      await expect(spawnSession(pool, "task", { backend: "nope" })).rejects.toThrow(/^no backend available$/);
    });
  });

  // used only to suppress TS unused-var warning
  void LOCAL_BACKEND;
  void getMockCounter;
  void mockSessions;
});
