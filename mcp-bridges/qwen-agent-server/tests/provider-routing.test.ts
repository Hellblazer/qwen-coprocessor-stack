// SPDX-License-Identifier: MIT
//
// Bead mxwm: a backend's `provider` (OpenRouter provider routing) is sent in
// the request body on every direct-HTTP tool, an absent field changes
// nothing, and the agentic path WARNs once per backend that it cannot carry it.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { dispatchChat } from "../src/chat.js";
import { dispatchEmbed } from "../src/embed.js";
import { dispatchRerank } from "../src/rerank.js";
import { dispatchTokenize } from "../src/tokenize.js";
import { dispatchVisionOneshot, type VisionImageInput } from "../src/vision.js";
import { withProviderRouting } from "../src/openai-compat.js";
import type { Backend } from "../src/types.js";

const PROVIDER = { order: ["friendli/zdr", "wafer"], allow_fallbacks: false };

const BASE: Backend = {
  id: "glm-openrouter",
  url: "http://test.local:1234/v1",
  model: "z-ai/glm-5.2",
  tier: "remote",
  capacity: "heavy",
};

function okResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

const CHAT_OK = { choices: [{ message: { content: "ok" } }] };

// One call per direct-HTTP tool. Each returns the parsed JSON body it sent.
const TOOLS: Array<{
  name: string;
  backend: Partial<Backend>;
  response: unknown;
  call: (b: Backend) => Promise<unknown>;
}> = [
  { name: "qwen_chat", backend: {}, response: CHAT_OK, call: (b) => dispatchChat(b, "hi") },
  {
    name: "qwen_oneshot_vision",
    backend: { modality: "multimodal" },
    response: CHAT_OK,
    call: (b) =>
      dispatchVisionOneshot(b, "what colour?", [
        { url: "data:image/png;base64,X" } as VisionImageInput,
      ]),
  },
  {
    name: "qwen_embed",
    backend: { modality: "embedding" },
    response: { data: [{ object: "embedding", index: 0, embedding: [0.1] }] },
    call: (b) => dispatchEmbed(b, ["hello"]),
  },
  {
    name: "qwen_rerank",
    backend: { modality: "rerank" },
    response: { results: [{ index: 0, relevance_score: 0.9 }] },
    call: (b) => dispatchRerank(b, "q", ["d"]),
  },
  {
    name: "qwen_tokenize",
    backend: {},
    response: { tokens: [1, 2, 3] },
    call: (b) => dispatchTokenize(b, "hello"),
  },
];

describe("provider routing on the direct-HTTP tools (mxwm)", () => {
  let fetchSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    fetchSpy = vi.spyOn(globalThis, "fetch");
  });

  afterEach(() => {
    fetchSpy.mockRestore();
  });

  function sentBody(): Record<string, unknown> {
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const init = fetchSpy.mock.calls[0]![1] as RequestInit;
    return JSON.parse(init.body as string) as Record<string, unknown>;
  }

  for (const t of TOOLS) {
    it(`${t.name}: the body carries the backend's provider object unchanged`, async () => {
      fetchSpy.mockResolvedValueOnce(okResponse(t.response));
      await t.call({ ...BASE, ...t.backend, provider: PROVIDER } as Backend);
      expect(sentBody().provider).toEqual(PROVIDER);
    });

    it(`${t.name}: a backend without provider sends no provider field`, async () => {
      fetchSpy.mockResolvedValueOnce(okResponse(t.response));
      await t.call({ ...BASE, ...t.backend } as Backend);
      expect("provider" in sentBody()).toBe(false);
    });
  }
});

describe("withProviderRouting", () => {
  it("returns the same body object when the backend has no provider", () => {
    const body = { model: "m" };
    expect(withProviderRouting(BASE, body)).toBe(body);
  });

  it("adds provider without mutating the caller's body", () => {
    const body = { model: "m" };
    const out = withProviderRouting({ ...BASE, provider: PROVIDER }, body) as Record<string, unknown>;
    expect(out).toEqual({ model: "m", provider: PROVIDER });
    expect("provider" in body).toBe(false);
  });

  it("a provider already in the body wins over the backend's", () => {
    const body = { model: "m", provider: { order: ["deepinfra/fp8"] } };
    const out = withProviderRouting({ ...BASE, provider: PROVIDER }, body) as Record<string, unknown>;
    expect(out.provider).toEqual({ order: ["deepinfra/fp8"] });
  });

  it("treats an empty provider object as absent", () => {
    const body = { model: "m" };
    expect(withProviderRouting({ ...BASE, provider: {} }, body)).toBe(body);
  });

  it("ignores a provider value that is not a JSON object", () => {
    const body = { model: "m" };
    for (const bad of [null, "friendli", ["friendli"], 3, true]) {
      const b = { ...BASE, id: `bad-${String(bad)}`, provider: bad } as unknown as Backend;
      expect(withProviderRouting(b, body)).toBe(body);
    }
  });
});
