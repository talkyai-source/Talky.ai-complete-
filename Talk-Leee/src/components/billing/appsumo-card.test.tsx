import { afterEach, test } from "node:test";
import assert from "node:assert/strict";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import type { QueryClient } from "@tanstack/react-query";

import { BillingOverview } from "@/components/billing/billing-overview";
import { DealBillingCard, DealLimits } from "@/components/billing/appsumo-card";
import { api as client } from "@/lib/api";
import { parseDealView, type DealAccount } from "@/lib/appsumo";
import { ApiClientError, type HttpRequestOptions } from "@/lib/http-client";
import { ensureDom } from "@/test-utils/dom";
import { renderWithQueryClient } from "@/test-utils/render";

ensureDom();

const tenant = "795f3868-bb57-4903-babe-e51bde74c385";
const scope = `${tenant}:50ca6cb6-0463-4081-b5de-d5184bd59d95`;
const terms = {
  version: "summer-1", tier: 1, partner_plan_name: "Example", minutes: 60, agents: 1,
  users: 2, campaigns: 2, concurrent_calls: 1, allow_topups: true,
};
const active: DealAccount = {
  enabled: true, tenant_id: tenant, workspace: "Meadow Studio", status: "active", owner: true,
  recent_sign_in: true, pending: null, pending_problem: null,
  current: { ...terms, bound_at: "2027-01-01T12:00:00Z" },
  window_start: "2027-01-01T12:00:00Z", renews_at: "2027-02-01T12:00:00Z",
  usage: { included_minutes_left: 42, purchased_minutes_left: 9, used_minutes: 18, remaining_minutes: 51 },
};
const ended: DealAccount = {
  ...active, status: "paused", current: null, window_start: null, renews_at: null,
  usage: { included_minutes_left: 0, purchased_minutes_left: 9, used_minutes: 0, remaining_minutes: 9 },
};
const slot = <button type="button">Purchase more minutes</button>;
const original = { request: client.request, fetch: globalThis.fetch };
let qc: QueryClient | undefined;

function show(ui: React.ReactElement) {
  const view = renderWithQueryClient(ui);
  qc = view.qc;
  return view;
}

function answer(data: DealAccount) {
  client.request = (async () => data) as typeof client.request;
}

afterEach(() => {
  cleanup();
  qc?.clear();
  qc = undefined;
  client.request = original.request;
  globalThis.fetch = original.fetch;
});

test("a license that cannot be read shows the error and Check again, never a payment form", async () => {
  let reads = 0;
  client.request = (async (req: HttpRequestOptions) => {
    reads++;
    throw new ApiClientError({ status: 503, code: "license_unavailable", message: "private",
      method: "GET", url: req.path });
  }) as typeof client.request;
  show(<DealBillingCard scope={scope} topupSlot={slot} />);
  await screen.findByText(/couldn’t load the license/);
  assert.equal(screen.queryByRole("button", { name: "Purchase more minutes" }) === null, true);
  assert.equal(document.querySelector("form") === null, true);
  fireEvent.click(screen.getByRole("button", { name: "Check again" }));
  await waitFor(() => assert.equal(reads, 2));
});

test("the billing page shows the deal card for a deal plan and no plan checkout", async () => {
  const routes: Record<string, unknown> = {
    "/billing/subscription": {
      status: "active", plan_id: "appsumo-summer-1", plan_name: "Example", current_period_start: null,
      current_period_end: null, cancel_at_period_end: false, minutes_allocated: 60, minutes_used: 18,
      minutes_remaining: 51,
    },
    "/billing/usage": {
      usage_type: "minutes", total_used: 18, allocated: 60, remaining: 51, overage: 0, unlimited: false,
      metering_period: "calendar_month",
    },
    "/billing/usage/daily": [], "/billing/invoices": [], "/billing/overage-alerts": [],
    "/billing/adjustments": [], "/billing/appsumo": active,
  };
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    const path = new URL(url).pathname.replace(/^\/api\/v1/, "").replace(/\/$/, "");
    if (!(path in routes)) throw new Error(`unrouted billing path in test: ${path}`);
    return new Response(JSON.stringify(routes[path]), { status: 200, headers: { "content-type": "application/json" } });
  }) as typeof fetch;
  show(<BillingOverview scope={scope} topupSlot={slot} />);
  await screen.findByText("Tier 1 · Example");
  assert.equal(screen.queryByRole("link", { name: /choose a plan/i }) === null, true);
  assert.equal(document.querySelector('a[href^="/billing/plans"]') === null, true);
});

test("an ended license says so and keeps the bought minutes", async () => {
  answer(ended);
  show(<DealBillingCard scope={scope} topupSlot={slot} />);
  await screen.findByText("License ended");
  assert.ok(screen.getByText("Purchased minutes left"));
  assert.ok(screen.getByText("9 min"));
  assert.equal(screen.queryByRole("button", { name: "Purchase more minutes" }) === null, true);
});

test("usage is shown against each limit, and a full limit has no note", async () => {
  answer({ ...active, counts: { users: 2, agents: 1, campaigns: 2, calls: 1 } });
  show(<DealBillingCard scope={scope} />);
  assert.equal((await screen.findAllByText("2 of 2")).length, 2);
  assert.equal((await screen.findAllByText("1 of 1")).length, 2);
  assert.equal(screen.queryByText(/New calls are paused/) === null, true);
});

test("above the tier in seats, agents or campaigns the card says new calls are paused", () => {
  for (const [key, used, shown] of [["users", 3, "3 of 2"], ["agents", 2, "2 of 1"], ["campaigns", 3, "3 of 2"]] as const) {
    show(<DealLimits plan={terms} counts={{ users: 1, agents: 0, campaigns: 1, calls: 0, [key]: used }} />);
    assert.ok(screen.getByText(shown));
    assert.ok(screen.getByText(/New calls are paused because you use more than your tier includes/));
    cleanup();
  }
});

test("open invitations are named under the seats, and nothing is said without them", () => {
  const counts = { users: 1, agents: 0, campaigns: 0, calls: 0 };
  for (const [invitations, shown] of [[1, "1 open invitation also holds a seat."], [2, "2 open invitations also hold a seat each."]] as const) {
    show(<DealLimits plan={terms} counts={{ ...counts, invitations }} />);
    assert.ok(screen.getByText(shown));
    assert.ok(screen.getByText("1 of 2"));
    assert.equal(screen.queryByText(/New calls are paused/) === null, true);
    cleanup();
  }
  for (const invitations of [0, null, undefined]) {
    show(<DealLimits plan={terms} counts={{ ...counts, invitations }} />);
    assert.equal(screen.queryByText(/open invitation/) === null, true);
    cleanup();
  }
  assert.deepEqual(parseDealView({ ...active, counts: { ...counts, invitations: null } }, tenant),
    { ...active, counts: { ...counts, invitations: null } });
});

test("more calls than the tier allows at once shows no note", () => {
  show(<DealLimits plan={terms} counts={{ users: 1, agents: 0, campaigns: 1, calls: 2 }} />);
  assert.ok(screen.getByText("2 of 1"));
  assert.equal(screen.queryByText(/New calls are paused/) === null, true);
});

test("without counts the limits look as before, and an older server's answer is still accepted", () => {
  show(<DealLimits plan={terms} />);
  assert.equal(screen.queryByText(/ of /) === null, true);
  assert.equal(screen.queryByText(/New calls are paused/) === null, true);
  assert.deepEqual(parseDealView(active, tenant), active);
  assert.deepEqual(parseDealView({ ...active, counts: null }, tenant), { ...active, counts: null });
  const counts = { users: 1, agents: 1, campaigns: 1, calls: 1 };
  assert.deepEqual(parseDealView({ ...active, counts }, tenant), { ...active, counts });
  assert.throws(() => parseDealView({ ...active, counts: { ...counts, users: -1 } }, tenant));
});

test("T7-02: the purchase offer of a license is marked Optional; a license without the offer shows no such mark", async () => {
  answer(active);
  show(<DealBillingCard scope={scope} topupSlot={slot} />);
  const offer = await screen.findByRole("button", { name: "Purchase more minutes" });
  const mark = document.querySelector("[data-topup-optional]");
  assert.equal(mark?.textContent, "Optional");
  assert.equal(mark?.parentElement?.contains(offer), true);
  cleanup();
  answer({ ...active, current: { ...active.current!, allow_topups: false } });
  show(<DealBillingCard scope={scope} topupSlot={slot} />);
  await screen.findByText("AppSumo license");
  assert.equal(document.querySelector("[data-topup-optional]") === null, true);
  assert.equal(screen.queryByRole("button", { name: "Purchase more minutes" }) === null, true);
});
