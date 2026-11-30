import { test, afterEach, mock } from "node:test";
import assert from "node:assert/strict";
import { cleanup, render, screen } from "@testing-library/react";
import { PayAsYouGoCard } from "./pay-as-you-go";
import { readPublicPricing, type PaygBundle } from "./public-pricing-data";

afterEach(() => { cleanup(); mock.restoreAll(); });

const bundle: PaygBundle = { code: "payg_125", minutes: 125, price_cents: 5000, currency: "usd", currency_exponent: 2 };

function respond(status: number, body: unknown): typeof fetch {
  return (async () => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } })) as typeof fetch;
}

test("the page shows the live pay-as-you-go bundles and their prices", () => {
  render(<PayAsYouGoCard bundles={[bundle, { ...bundle, code: "payg_250", minutes: 250, price_cents: 10000 }]} />);
  assert.ok(screen.getByText("Pay as you go"));
  assert.ok(screen.getByText("No monthly fee"));
  assert.ok(screen.getByText(/125 AI minutes: \$50\.00/));
  assert.ok(screen.getByText(/250 AI minutes: \$100\.00/));
});

test("without live prices the page sends people to Billing instead of inventing a price", () => {
  render(<PayAsYouGoCard bundles={[]} action={<a href="/billing/">Buy minutes</a>} />);
  assert.ok(screen.getByText(/Check Billing for current pay-as-you-go availability/));
  assert.equal(screen.queryByRole("link", { name: "Buy minutes" }), null);
  assert.equal(screen.queryByText(/\$/), null);
});

test("prices are read from the backend and a failed or malformed answer yields none", async () => {
  const read = async (reply: typeof fetch) => {
    const fetchMock = mock.method(globalThis, "fetch", reply);
    try {
      const result = await readPublicPricing("https://catalog.example.invalid/api/v1", { plans: [], subscriber: [], payg: null });
      assert.equal(fetchMock.mock.callCount(), 1);
      return result.payg;
    } finally { fetchMock.mock.restore(); }
  };
  assert.deepEqual(await read(respond(200, { checkout_available: true, packages: [bundle] })), [bundle]);
  assert.deepEqual(await read(respond(200, { checkout_available: false, packages: [bundle] })), []);
  assert.equal(await read(respond(200, { packages: [bundle] })), null);
  assert.deepEqual(await read(respond(404, { detail: "Pay as you go is not offered." })), []);
  assert.equal(await read(respond(404, { detail: "Not Found" })), null);
  assert.equal(await read(respond(503, { detail: "Pricing is temporarily unavailable." })), null);
  assert.equal(await read(respond(200, { checkout_available: true, packages: [{ code: "x", minutes: -1 }] })), null);
  assert.equal(await read(async () => { throw new Error("offline"); }), null);
});

test("both bundle lists keep verified prices when a sibling entry is malformed", async () => {
  const packages = [{ ...bundle, code: "missing-exponent", currency_exponent: null }, bundle];
  mock.method(globalThis, "fetch", async (input: string) => Response.json(
    input.endsWith("/payg") ? { checkout_available: true, packages } : packages,
  ));
  const prices = await readPublicPricing("https://catalog.example.invalid/api/v1", { plans: [], subscriber: null, payg: null });
  assert.deepEqual(prices.subscriber, [bundle]);
  assert.deepEqual(prices.payg, [bundle]);
});

test("an unreadable catalog explains the outage without waiting for JavaScript", () => {
  render(<PayAsYouGoCard bundles={null} />);
  assert.ok(screen.getByText(/Pay-as-you-go prices are unavailable/));
  assert.equal(screen.queryByText(/\$/), null);
});
