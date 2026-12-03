import { test, afterEach } from "node:test";
import assert from "node:assert/strict";
import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import type { QueryClient } from "@tanstack/react-query";
import { SearchParamsContext } from "next/dist/shared/lib/hooks-client-context.shared-runtime";
import { TopupCard } from "@/components/billing/topup-card";
import { topupKeys, type TopupOrder } from "@/lib/topup-api";
import { billingKeys } from "@/lib/billing-api";
import { queryKeys } from "@/lib/api-hooks";
import { AuthProvider } from "@/lib/auth-context";
import { resetBillingRefusal } from "@/lib/billing-refusal";
import { clearFreshLoginGrace, invalidateRequestIdentity } from "@/lib/http-client";
import { renderWithQueryClient } from "@/test-utils/render";
import { QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { createAppQueryClient } from "@/lib/app-query-client";
import { notificationsStore } from "@/lib/notifications";

const originalFetch = globalThis.fetch;
const clients: QueryClient[] = [];
// topup_minutes_left: the schema defaults it, but setQueryData bypasses the schema.
const balance = { allocated: 1000, used_minutes: 20, remaining_minutes: 980, unlimited: false, exhausted: false, purchased_minutes: 250, topup_minutes_left: 0 };
const order: TopupOrder = { id: "00000000-0000-4000-8000-000000000404", package_code: "synthetic", minutes: 250, price_cents: 2500, currency: "gbp", currency_exponent: 2,
  status: "paid", created_at: "2026-10-01T00:00:00Z", paid_at: "2026-10-01T00:00:01Z", provider_payment_id: "pi_synthetic",
  refund_details: { detail_status: "unavailable", captured_at: null, source_event_id: null, refunds: null } };
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
// Reads per path, and the orders the next read returns (a polling test moves
// the newest order on between reads); the checkout write answers from `checkout`.
let reads: Record<string, number> = {};
let ordersNow: () => unknown[] = () => [];
let returnedDetail: (() => Response) | undefined;
let checkout: () => Response = () => json({ detail: "unexpected checkout write in this test" }, 500);
// The real provider: its bootstrap reads /auth/me once (the signed-in owner), and
// a later /auth/me read is the card's own refreshUser({ silent: true }).
const ME = { id: "user-a", email: "owner@example.test", role: "owner", tenant_id: "tenant-a", minutes_remaining: 20, minutes_state: "known" };
// Fast polling with a deadline far beyond the test; DEADLINE is the one case that must expire.
const SETTLE = { settlePollMs: 20, settleTimeoutMs: 5000 };
const DEADLINE = { settlePollMs: 20, settleTimeoutMs: 100 };
function setup(query: string, orders: unknown[] = [], failure?: string, packages: unknown[] = [], settle?: typeof SETTLE) {
  reads = {}; ordersNow = () => orders; returnedDetail = undefined;
  globalThis.fetch = async (input) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const path = new URL(url).pathname;
    reads[path] = (reads[path] ?? 0) + 1;
    if (path.endsWith("/auth/me")) return json(ME);
    if (path.includes("/auth/")) return json({ detail: "Not authenticated" }, 401);
    if (path.endsWith("/topups/checkout")) return checkout();
    const bad = failure && path.endsWith(failure);
    const detailId = path.match(/\/topups\/([0-9a-f-]{36})$/i)?.[1];
    if (detailId && !bad) {
      if (returnedDetail) return returnedDetail();
      const detail = ordersNow().find((item) => (item as TopupOrder)?.id === detailId) as TopupOrder | undefined;
      return detail ? json(detail)
        : json({ detail: "Order not found" }, 404);
    }
    const data = bad ? { detail: "Synthetic unavailable" } : path.endsWith("/balance") ? balance : path.endsWith("/packages") ? packages : { orders: ordersNow() };
    return json(data, bad ? 503 : 200);
  };
  const result = renderWithQueryClient(<AuthProvider><SearchParamsContext.Provider value={new URLSearchParams(query)}><TopupCard {...settle} /></SearchParamsContext.Provider></AuthProvider>);
  clients.push(result.qc); return result;
}
const count = (suffix: string) => Object.entries(reads).filter(([path]) => path.endsWith(suffix)).reduce((n, [, c]) => n + c, 0);
const sleep = (ms: number) => act(() => new Promise<void>((resolve) => setTimeout(resolve, ms)));
afterEach(() => { cleanup(); globalThis.fetch = originalFetch; clients.splice(0).forEach((client) => client.clear()); resetBillingRefusal(); window.sessionStorage.clear(); window.localStorage.clear(); invalidateRequestIdentity(); clearFreshLoginGrace(); });

for (const query of ["topup=success", "topup=cancelled", "topup=success&mock=true"])
  test(`${query} never establishes payment or nonpayment from a browser return`, async () => {
    setup(query); await screen.findByText("No saved top-up orders recorded.");
    assert.ok(screen.getByText(/This browser return does not confirm a payment/));
    assert.equal(screen.queryByText(/Payment received|payment went through|not been charged|Nothing has been charged/i), null);
  });

test("an unrelated aggregate increase cannot confirm this returned purchase; previously saved order is visible", async () => {
  const result = setup(`topup=success&order_id=${order.id}`, [order]);
  await screen.findByText("Paid order");
  await act(async () => { result.qc.setQueryData(topupKeys.balance(), { ...balance, purchased_minutes: 999 }); });
  assert.equal(screen.queryByText(/Your AI minutes have been added/), null);
  assert.ok(await screen.findByText(`Order reference: ${order.id}`));
  assert.ok(screen.getByText(/Payment: pi_synthetic/));
});

test("an unknown order reference from the URL is not presented as a saved order", async () => {
  setup("topup=success&order_id=forged", [order]); await screen.findByText("Paid order");
  assert.equal(screen.queryByText("Order reference: forged"), null);
});

test("recorded refund accounting and captured provider pending state do not promise bank settlement", async () => {
  setup("", [{ ...order, status: "refunded", refund_details: { detail_status: "complete", captured_at: "2026-10-01T00:05:00Z", source_event_id: "evt_refund", refunds: [{ id: "re_synthetic", status: "pending", amount: 1000, currency: "gbp", currency_exponent: 2, created_at: "2026-10-01T00:04:00Z" }] } }]);
  await screen.findByText("Refund accounting recorded");
  assert.ok(screen.getByText(/Provider status: pending/));
  assert.ok(screen.getByText(/Provider status does not confirm when funds reach a bank/));
  assert.match(screen.getByRole("link", { name: /contact billing@/ }).getAttribute("href")!, /^mailto:/);
});

test("a partial empty refund capture remains visible on a paid order", async () => {
  setup("", [{ ...order, refund_details: { detail_status: "partial", captured_at: "2026-10-01T00:05:00Z", source_event_id: "evt_partial", refunds: [] } }]);
  await screen.findByText("Refund entries unavailable or incomplete.");
  assert.equal(screen.queryByText("No refund entries in the captured records."), null);
});

test("failed balance loading does not claim nothing was charged", async () => {
  setup("", [], "/balance"); await screen.findByText("Your AI minute balance did not load.");
  assert.equal(screen.queryByText(/Nothing has been charged/i), null);
});

test("malformed successful history is an error instead of no purchases", async () => {
  setup("", [{ id: "broken" }]); await screen.findByText(/Your recent top-ups did not load/);
  assert.equal(screen.queryByText("No saved top-up orders recorded."), null);
});

const paygPackage = { code: "payg_125", name: "125 minutes", minutes: 125, price_cents: 5000, currency: "usd", currency_exponent: 2,
  expires_days: null, price_per_minute_cents: 40, audience: "payg" };
test("an account without a plan is offered pay as you go, not a top-up to a paid plan", async () => {
  setup("", [], undefined, [paygPackage]);
  assert.ok(await screen.findByText("Pay as you go"));
  assert.ok(screen.getByText(/No monthly fee/));
  assert.equal(screen.queryByText(/Add AI minutes to your paid plan/), null);
  assert.ok(screen.getByText("125"));
  assert.ok(screen.getByText("$50.00"));
});

// ── Task 9: minutes after a top-up (?topup=success settles by polling) ──
const pendingOrder: TopupOrder = { ...order, status: "pending", paid_at: null };
const CAUTIOUS = /This browser return does not confirm a payment/;
const CANCELLED = "Checkout was cancelled. No payment was taken for this attempt.";
const PAID = "Paid order: 250 AI minutes. The saved order confirms this payment.";
const FAILED = "Payment failed: the saved order shows that this payment failed.";

test("topup=success polls orders and balance until the returned order is paid, then refreshes every minute figure once", async () => {
  const view = setup(`topup=success&order_id=${order.id}`, [pendingOrder], undefined, [], SETTLE);
  view.qc.setQueryData(billingKeys.plan(), { seeded: true }); view.qc.setQueryData(billingKeys.usage(), { seeded: true });
  view.qc.setQueryData(billingKeys.dailyUsage(), []); view.qc.setQueryData(queryKeys.dashboardSummary(), { seeded: true });
  await screen.findByText("Payment unconfirmed"); assert.ok(screen.getByText(CAUTIOUS));
  await sleep(70);
  assert.ok(count(order.id) >= 2 && count("/balance") >= 2, `polled orders=${count(order.id)} balance=${count("/balance")}`);
  assert.equal(count("/auth/me"), 1, "no minute refresh before the payment is confirmed");
  ordersNow = () => [order];
  await screen.findByText(PAID, undefined, { timeout: 2000 });
  assert.equal(screen.queryByText(CAUTIOUS) === null, true);
  for (const key of [billingKeys.plan(), billingKeys.usage(), billingKeys.dailyUsage(), queryKeys.dashboardSummary()]) {
    assert.equal(view.qc.getQueryState(key)?.isInvalidated, true, JSON.stringify(key));
  }
  await sleep(30); assert.equal(count("/auth/me"), 2, "settings minutes are refreshed through /auth/me exactly once");
  const settled = count(order.id) + count("/balance");
  await sleep(80); assert.equal(count(order.id) + count("/balance"), settled, "polling stops on the final state");
  assert.ok(screen.getByRole("button", { name: "Refresh saved status" }));
});

test("topup=success with the returned order failed shows Payment failed inside the notice, stops polling and refreshes nothing", async () => {
  setup(`topup=success&order_id=${order.id}`, [{ ...pendingOrder, status: "failed" }], undefined, [], SETTLE);
  await screen.findByText(FAILED);
  assert.equal(screen.queryByText(CAUTIOUS) === null, true);
  const settled = count(order.id) + count("/balance");
  await sleep(80); assert.equal(count(order.id) + count("/balance"), settled);
  assert.equal(count("/auth/me"), 1);
  assert.ok(screen.getByRole("button", { name: "Refresh saved status" }));
});

test("topup=success polling stops at the deadline while still unconfirmed and keeps the cautious text and manual refresh", async () => {
  setup(`topup=success&order_id=${order.id}`, [pendingOrder], undefined, [], DEADLINE);
  await screen.findByText("Payment unconfirmed");
  await sleep(160);
  const atDeadline = count(order.id) + count("/balance");
  assert.ok(atDeadline >= 4, `polled ${atDeadline} reads before the deadline`);
  await sleep(100); assert.equal(count(order.id) + count("/balance"), atDeadline, "no reads after the deadline");
  assert.ok(screen.getByText(CAUTIOUS)); assert.ok(screen.getByRole("button", { name: "Refresh saved status" }));
});

test("topup=success polling stops on unmount", async () => {
  const view = setup(`topup=success&order_id=${order.id}`, [pendingOrder], undefined, [], SETTLE);
  await screen.findByText("Payment unconfirmed"); await sleep(50);
  view.unmount();
  const atUnmount = count(order.id) + count("/balance");
  await sleep(100); assert.equal(count(order.id) + count("/balance"), atUnmount, "no reads after unmount");
});

// ── Task 11: return texts the saved orders can back ──
test("topup=cancelled uses the saved cancellation on the returned order", async () => {
  setup(`topup=cancelled&order_id=${order.id}`, [{ ...pendingOrder, status: "cancelled" }]);
  await screen.findByText(CANCELLED);
  assert.equal(screen.queryByText(CAUTIOUS) === null, true);
});

test("topup=cancelled keeps the cautious text when the returned order read fails", async () => {
  setup(`topup=cancelled&order_id=${order.id}`, [pendingOrder], order.id);
  await screen.findByText("Payment unconfirmed");
  assert.ok(screen.getByText(CAUTIOUS)); assert.equal(screen.queryByText(CANCELLED) === null, true);
});

test("topup=cancelled with the returned order paid never claims no payment was taken", async () => {
  setup(`topup=cancelled&order_id=${order.id}`, [order]);
  await screen.findByText(PAID);
  assert.equal(screen.queryByText(CANCELLED), null);
});

// ── Task 10: a refusal the backend can only make after the click ──
const secondPackage = { ...paygPackage, code: "payg_250", name: "250 minutes", minutes: 250, price_cents: 9000, price_per_minute_cents: 36 };
const TOPUPS_OFF = "Minute top-ups are not available yet";
for (const [label, response] of [
  ["503 top-ups unavailable", () => json({ detail: TOPUPS_OFF }, 503)],
  ["403 test_billing_team_only", () => json({ detail: { code: "test_billing_team_only", message: TOPUPS_OFF } }, 403)],
] as const) {
  test(`${label} on Buy disables every Buy button and shows the backend's message once`, async () => {
    checkout = response;
    setup("", [], undefined, [paygPackage, secondPackage]);
    fireEvent.click(await screen.findByRole("button", { name: /^Buy 125 AI minutes/ }));
    await screen.findByText(TOPUPS_OFF);
    assert.equal(screen.getAllByText(TOPUPS_OFF).length, 1);
    for (const button of screen.getAllByRole("button", { name: /^Buy \d+ AI minutes/ })) assert.equal((button as HTMLButtonElement).disabled, true, button.getAttribute("aria-label")!);
    assert.equal(count("/topups/checkout"), 1);
  });
}

// The app's own query client raises the error toasts; the test client above does not.
function setupWithToasts(packages: unknown[]) {
  reads = {}; ordersNow = () => [];
  globalThis.fetch = async (input) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const path = new URL(url).pathname;
    if (path.endsWith("/auth/me")) return json(ME);
    if (path.includes("/auth/")) return json({ detail: "Not authenticated" }, 401);
    if (path.endsWith("/topups/checkout")) return checkout();
    return json(path.endsWith("/balance") ? balance : path.endsWith("/packages") ? packages : { orders: [] });
  };
  notificationsStore.setIdentity({ tenantId: "tenant-a", userId: "user-a" });
  const qc = createAppQueryClient(() => {});
  // Only the cache lifetime is changed: a finite gcTime keeps node --test alive after the tests.
  qc.setDefaultOptions({ ...qc.getDefaultOptions(), queries: { ...qc.getDefaultOptions().queries, gcTime: Infinity }, mutations: { ...qc.getDefaultOptions().mutations, gcTime: Infinity } });
  clients.push(qc);
  return render(<QueryClientProvider client={qc}><AuthProvider><SearchParamsContext.Provider value={new URLSearchParams("")}><TopupCard /></SearchParamsContext.Provider></AuthProvider></QueryClientProvider>);
}
const toasts = () => notificationsStore.getSnapshot().toasts;

test("a refused Buy shows the backend's message once, inline, with no toast", async () => {
  checkout = () => json({ detail: TOPUPS_OFF }, 503);
  setupWithToasts([paygPackage]);
  fireEvent.click(await screen.findByRole("button", { name: /^Buy 125 AI minutes/ }));
  await screen.findByText(TOPUPS_OFF);
  await act(async () => {});
  assert.equal(screen.getAllByText(TOPUPS_OFF).length, 1);
  assert.deepEqual(toasts().map((t) => `${t.title}: ${t.message}`), [], "no toast for the four recorded refusals");
  notificationsStore.setIdentity(null);
});

test("an unrelated Buy error still raises its toast", async () => {
  checkout = () => json({ detail: "Package not found" }, 400);
  setupWithToasts([paygPackage]);
  fireEvent.click(await screen.findByRole("button", { name: /^Buy 125 AI minutes/ }));
  await screen.findByText("Package not found");
  await act(async () => {});
  assert.deepEqual(toasts().map((t) => `${t.title}: ${t.message}`), ["Request failed: Package not found"]);
  notificationsStore.setIdentity(null);
});

test("a 400 on Buy keeps today's behaviour: the message shows and the Buy buttons stay enabled", async () => {
  checkout = () => json({ detail: "Package not found" }, 400);
  setup("", [], undefined, [paygPackage, secondPackage]);
  fireEvent.click(await screen.findByRole("button", { name: /^Buy 125 AI minutes/ }));
  await screen.findByText("Package not found");
  for (const button of screen.getAllByRole("button", { name: /^Buy \d+ AI minutes/ })) assert.equal((button as HTMLButtonElement).disabled, false);
});

test("a payment address that is not Stripe's shows a notice and re-enables Buy (forms audit B-F10)", async () => {
  checkout = () => json({ checkout_url: "https://evil.example/pay", order_id: "o1", mock_mode: false });
  setup("", [], undefined, [paygPackage, secondPackage]);
  fireEvent.click(await screen.findByRole("button", { name: /^Buy 125 AI minutes/ }));
  await screen.findByText(/The payment destination could not be verified/);
  assert.match(screen.getByRole("alert", { name: "" }).textContent ?? "", /Check your saved orders/);
  for (const button of screen.getAllByRole("button", { name: /^Buy \d+ AI minutes/ })) assert.equal((button as HTMLButtonElement).disabled, false);
});

test("an answer with no payment address shows a notice (forms audit B-F10)", async () => {
  checkout = () => json({ order_id: "o1", mock_mode: false });
  setup("", [], undefined, [paygPackage, secondPackage]);
  fireEvent.click(await screen.findByRole("button", { name: /^Buy 125 AI minutes/ }));
  await screen.findByText(/no payment address came back/);
});

test("an older paid return is confirmed even when it is absent from recent history", async () => {
  const other = { ...order, id: "00000000-0000-4000-8000-000000000505", status: "failed" };
  setup(`topup=success&order_id=${order.id}`, [other]);
  returnedDetail = () => json(order);
  await screen.findByText(PAID);
  assert.ok(await screen.findByText(`Order reference: ${order.id}`));
});

for (const [name, detail] of [
  ["missing", () => json({}, 404)],
  ["malformed", () => json({ id: order.id, minutes: 250, status: "paid" })],
  ["mismatched", () => json({ ...order, id: "00000000-0000-4000-8000-000000000505" })],
  ["pending", () => json({ ...order, status: "pending" })],
] as const) {
  test(`a ${name} returned order cannot be confirmed by another paid order`, async () => {
    const other = { ...order, id: "00000000-0000-4000-8000-000000000505" };
    setup(`topup=success&order_id=${order.id}`, [other]);
    returnedDetail = detail;
    await screen.findByText("Paid order");
    await sleep(40);
    assert.ok(count(order.id) >= 1);
    assert.ok(screen.getByText(CAUTIOUS));
    assert.equal(screen.queryByText(PAID), null);
  });
}

test("a cancelled return for a pending order cannot confirm nonpayment", async () => {
  setup(`topup=cancelled&order_id=${order.id}`, [pendingOrder]);
  await screen.findByText(`Order reference: ${order.id}`);
  assert.ok(screen.getByText(CAUTIOUS));
  assert.equal(screen.queryByText(CANCELLED), null);
});
