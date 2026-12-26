import { afterEach, test } from "node:test";
import assert from "node:assert/strict";

import { readOffer } from "@/lib/appsumo";
import { api } from "@/lib/api";
import { setTokenProvider } from "@/lib/http-client";

const original = globalThis.fetch;
const answer = { open: true, code_redemption: false, tiers: [] };
let sent: string[] = [];

afterEach(() => {
  globalThis.fetch = original;
  setTokenProvider(null);
});

// The app registers its token provider before anybody signs in. Until then no identity exists.
test("a visitor without a session gets the offer, while account reads stay refused", async () => {
  sent = [];
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    sent.push(new URL(String(input instanceof Request ? input.url : input), "https://example.invalid").pathname.replace(/\/$/, ""));
    return new Response(JSON.stringify(answer), { status: 200, headers: { "content-type": "application/json" } });
  }) as typeof fetch;
  setTokenProvider(() => null);
  assert.deepEqual(await readOffer(), answer);
  assert.equal(sent.length, 1);
  assert.ok(sent[0]?.endsWith("/auth/appsumo/offer"));
  const controller = new AbortController();
  const account = api.request({ path: "/billing/appsumo", signal: controller.signal });
  controller.abort();
  await assert.rejects(account);
  assert.equal(sent.length, 1);
});
