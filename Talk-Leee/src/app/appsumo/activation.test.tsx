import { afterEach, beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { QueryClient } from "@tanstack/react-query";
import { PathnameContext } from "next/dist/shared/lib/hooks-client-context.shared-runtime";

import { api as client } from "@/lib/api";
import { AuthProvider } from "@/lib/auth-context";
import { ApiClientError, type HttpRequestOptions } from "@/lib/http-client";
import { parseDealView, dealError, dealRefused, isDealPlan, type DealAccount, type DealOffer } from "@/lib/appsumo";
import { renderWithQueryClient } from "@/test-utils/render";
import { DealBillingPanel } from "@/components/billing/appsumo-card";
import { Activation, Review } from "./activation";
import { Landing } from "./landing";

const tenant = "795f3868-bb57-4903-babe-e51bde74c385";
const profile = {
  id: "50ca6cb6-0463-4081-b5de-d5184bd59d95", email: "owner@example.invalid",
  tenant_id: tenant, business_name: "Meadow Studio", role: "tenant_admin", minutes_remaining: 0, minutes_state: "known",
};
const terms = {
  version: "summer-1", tier: 1, partner_plan_name: "Example", minutes: 60, agents: 1,
  users: 3, campaigns: 4, concurrent_calls: 2, allow_topups: true,
};
const pending: DealAccount = {
  enabled: true, tenant_id: tenant, workspace: profile.business_name, status: "none", current: null,
  recent_sign_in: true, owner: true, pending_problem: null, window_start: null, renews_at: null, usage: null,
  pending: { ...terms, expires_at: "2027-01-01T12:15:00+00:00" },
};
const active: DealAccount = {
  ...pending, status: "active", pending: null, current: { ...terms, bound_at: "2027-01-01T12:00:00Z" },
  window_start: "2027-01-01T12:00:00Z", renews_at: "2027-02-01T12:00:00Z",
  usage: { included_minutes_left: 42, purchased_minutes_left: 9, used_minutes: 18, remaining_minutes: 51 },
};
const paused: DealAccount = {
  ...pending, pending: null, status: "paused",
  usage: { included_minutes_left: 0, purchased_minutes_left: 9, used_minutes: 0, remaining_minutes: 9 },
};
const original = { me: client.getMe, request: client.request, fetch: globalThis.fetch };
let qc: QueryClient | undefined;
let data = pending;
let writes: HttpRequestOptions[];
let fail: Error | undefined;
let offer: DealOffer | Error;

function mount(result = "confirm") {
  const view = renderWithQueryClient(
    <PathnameContext.Provider value="/appsumo/"><AuthProvider><Activation result={result} /><Landing result={result} /></AuthProvider></PathnameContext.Provider>,
  );
  qc = view.qc;
  return view;
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  data = pending;
  writes = [];
  fail = undefined;
  offer = { open: true, code_redemption: false, tiers: [] };
  globalThis.fetch = async () => { throw new Error("Network disabled for this test."); };
  client.getMe = (async () => profile) as typeof client.getMe;
  client.request = (async (req: HttpRequestOptions) => {
    if (req.path === "/billing/appsumo") return data;
    if (req.path === "/auth/appsumo/offer") {
      if (offer instanceof Error) throw offer;
      return offer;
    }
    writes.push(req);
    if (fail) throw fail;
    if (req.path === "/billing/appsumo/code") {
      data = { ...pending, code_redemption: true };
      return { result: "review" };
    }
    if (req.path === "/billing/appsumo/claim") {
      data = active;
      return { result: "bound" };
    }
    if (req.path === "/billing/appsumo/resume") {
      data = { ...pending, pending: null };
      return { result: "resumed" };
    }
    throw new Error("Unexpected purchase request");
  }) as typeof client.request;
});
afterEach(() => {
  cleanup();
  qc?.clear();
  qc = undefined;
  client.getMe = original.me;
  client.request = original.request;
  globalThis.fetch = original.fetch;
  localStorage.clear();
  sessionStorage.clear();
});

test("license reads reject the wrong tenant, mismatched balances and incomplete terms", () => {
  assert.deepEqual(parseDealView(active, tenant), active);
  assert.deepEqual(parseDealView({ enabled: false, leaked: "private" }, tenant), { enabled: false });
  for (const invalid of [
    { ...active, tenant_id: profile.id }, { ...active, current: null }, { ...active, renews_at: null },
    { ...active, renews_at: active.window_start }, { ...active, usage: { ...active.usage, remaining_minutes: 0 } },
    { ...pending, pending: { ...pending.pending, minutes: -1 } }, { ...pending, owner: false },
    { ...paused, usage: active.usage }, { ...active, current: { ...active.current, allow_topups: "false" } },
  ]) assert.throws(() => parseDealView(invalid, tenant));
  assert.ok(isDealPlan("appsumo-example") && isDealPlan("appsumo:paused"));
  for (const id of ["basic", "payg", null, undefined]) assert.equal(isDealPlan(id), false);
});

test("signed-out buyers get both safe return paths even after a normal unauthorized profile read", async () => {
  client.getMe = async () => { throw new ApiClientError({ status: 401, code: "unauthorized",
    message: "sign in", method: "GET", url: "/auth/me" }); };
  mount();
  const login = await screen.findByRole("link", { name: "Sign in" });
  for (const [link, path] of [[login, "/auth/login"], [screen.getByRole("link", { name: "Create an account" }), "/auth/register"]] as const) {
    const target = new URL(link.getAttribute("href")!, "https://example.invalid");
    assert.equal(target.origin, "https://example.invalid");
    assert.equal(target.pathname.replace(/\/$/, ""), path);
    assert.equal(target.search, "?next=%2Fappsumo%2F");
  }
  assert.equal(writes.length, 0);
});

test("a query string cannot supply a grant or manufacture a success state", async () => {
  data = { ...pending, pending: null };
  mount("success");
  await screen.findByText("Start from your AppSumo purchase");
  assert.equal(screen.queryByText("Your license is active"), null);
  assert.equal(writes.length, 0);
});

test("a code is submitted once in a protected body and the tier still needs confirmation", async () => {
  data = { ...pending, code_redemption: true, pending: null };
  mount("");
  const input = (await screen.findByLabelText("Redemption code")) as HTMLInputElement;
  assert.equal(input.type, "password");
  assert.equal(input.name, "");
  const synthetic = "TL" + "A".repeat(32);
  fireEvent.change(input, { target: { value: " " + synthetic + " " } });
  const review = screen.getByRole("button", { name: "Review license" });
  fireEvent.click(review);
  fireEvent.click(review);
  const grant = (await screen.findByRole("button", { name: "Activate license" })) as HTMLButtonElement;
  assert.ok(grant.disabled);
  assert.equal(writes.length, 1);
  assert.equal(writes[0]?.method, "POST");
  assert.equal(writes[0]?.path, "/billing/appsumo/code");
  assert.deepEqual(writes[0]?.body, { tenant_id: tenant, redemption_code: synthetic });
  assert.ok(!document.body.innerHTML.includes(synthetic));
  assert.ok(!JSON.stringify([localStorage, sessionStorage, qc?.getQueryCache().getAll().map(q => q.state.data)]).includes(synthetic));
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(grant);
  await screen.findByText("Your license is active");
  assert.equal(writes.length, 2);
  assert.deepEqual(writes[1]?.body, { tenant_id: tenant, version: terms.version });
});

test("expired and invalid codes allow a retry without echoing the submitted value", async () => {
  data = { ...pending, code_redemption: true, pending: null, pending_problem: "invalid_ticket" };
  mount("");
  const input = (await screen.findByLabelText("Redemption code")) as HTMLInputElement;
  const button = screen.getByRole("button", { name: "Review license" });
  fireEvent.change(input, { target: { value: "expired" } });
  fireEvent.click(button);
  await screen.findByRole("alert");
  assert.equal(writes.length, 0);
  const sensitive = "TL" + "B".repeat(32);
  fail = new ApiClientError({ status: 409, code: "invalid_code", message: sensitive, method: "POST", url: "/billing/appsumo/code" });
  fireEvent.change(input, { target: { value: sensitive } });
  fireEvent.click(button);
  await screen.findByText(/already been used/i);
  assert.equal(input.value, "");
  assert.ok(!document.body.innerHTML.includes(sensitive));
  assert.equal(writes.length, 1);
});

test("an older session cannot send a private code", async () => {
  data = { ...pending, recent_sign_in: false, code_redemption: true, pending: null };
  mount("");
  await screen.findByText("Sign in again to confirm");
  assert.equal(screen.queryByLabelText("Redemption code"), null);
  assert.equal(writes.length, 0);
});

test("a buyer confirms only the displayed version and tenant before any grant", async () => {
  mount();
  const action = await screen.findByRole("button", { name: "Activate license" });
  assert.ok(screen.getByText(profile.business_name));
  assert.ok(screen.getByText(profile.email));
  assert.ok(screen.getByText(/60 included AI minutes/));
  assert.ok((action as HTMLButtonElement).disabled);
  assert.equal(writes.length, 0);
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(action);
  await screen.findByText("Your license is active");
  assert.equal(writes.length, 1);
  assert.equal(writes[0]?.path, "/billing/appsumo/claim");
  assert.deepEqual(writes[0]?.body, { tenant_id: tenant, version: terms.version });
  assert.equal(writes[0]?.method, "POST");
  assert.ok(screen.getByText("51 min"));
  assert.equal(screen.queryByRole("checkbox"), null);
});

test("a stale session must sign in again", async () => {
  data = { ...pending, recent_sign_in: false };
  mount();
  await screen.findByText("Sign in again to confirm");
  assert.equal(screen.queryByRole("checkbox"), null);
  assert.equal(writes.length, 0);
});

test("a member does not see the license or confirmation control", async () => {
  client.getMe = (async () => ({ ...profile, role: "user" })) as typeof client.getMe;
  mount();
  await screen.findByText("A workspace administrator is needed");
  assert.equal(screen.queryByRole("checkbox"), null);
  assert.equal(screen.queryByText(/included AI minutes/), null);
  assert.equal(writes.length, 0);
});

test("a failed confirmation requires a manual refresh and never echoes a server failure", async () => {
  fail = new Error("sensitive-synthetic");
  mount();
  fireEvent.click(await screen.findByRole("checkbox"));
  fireEvent.click(screen.getByRole("button", { name: "Activate license" }));
  await screen.findByRole("alert");
  assert.equal(screen.queryByText(/sensitive-synthetic/), null);
  assert.equal(writes.length, 1);
  data = active;
  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  await screen.findByText("Your license is active");
  assert.equal(writes.length, 1);
});

test("an active workspace has a direct setup path and a support fallback without making a call", async () => {
  data = active;
  mount();
  await screen.findByText("Your license is active");
  for (const [name, path] of [
    ["Create a campaign", "/campaigns/new"], ["Settings", "/settings"],
    ["Read the campaign guide", "/docs/outbound-campaigns"], ["Phone setup guide", "/docs/settings-and-security"],
    ["Contact support", "/contact"],
  ]) {
    const link = screen.getByRole("link", { name });
    assert.equal(link.getAttribute("href")?.replace(/\/$/, ""), path);
  }
  assert.ok(screen.getByText(/separate carrier charges/));
  assert.ok(screen.getByText(/permission and calling hours/));
  assert.equal(writes.length, 0);
});

test("a refund keeps paid minutes separate and requires deliberate opt-in", async () => {
  data = paused;
  mount("");
  const button = await screen.findByRole("button", { name: "Enable prepaid calling" });
  assert.ok((button as HTMLButtonElement).disabled);
  assert.ok(screen.getByText("9 min"));
  assert.equal(writes.length, 0);
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(button);
  await screen.findByText("Prepaid calling is enabled");
  assert.deepEqual(writes.map(({ path, body }) => ({ path, body })), [
    { path: "/billing/appsumo/resume", body: { tenant_id: tenant } },
  ]);
});

test("billing shows actual reset and paid balance and gates top-ups on tier approval", () => {
  const slot = <button>Purchase more minutes</button>;
  const { rerender } = render(<DealBillingPanel account={active} topupSlot={slot} />);
  assert.ok(screen.getByText(/Feb 1, 2027/));
  assert.equal(screen.getByRole("progressbar").getAttribute("value"), "42");
  assert.ok(screen.getByText("9 min"));
  assert.ok(screen.getByRole("button", { name: "Purchase more minutes" }));
  rerender(<DealBillingPanel account={{ ...active, current: { ...active.current!, allow_topups: false } }} topupSlot={slot} />);
  assert.equal(screen.queryByRole("button", { name: "Purchase more minutes" }), null);
  rerender(<DealBillingPanel account={paused} topupSlot={slot} />);
  assert.equal(screen.queryByRole("progressbar"), null);
  assert.ok(screen.getByRole("link", { name: "Review prepaid calling" }));
});

test("disabled controls do not send a request and unsafe error codes stay private", async () => {
  let count = 0;
  render(<Review account={pending} email={profile.email} disabled onConfirm={() => { count++; }} />);
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(screen.getByRole("button", { name: "Activate license" }));
  await waitFor(() => assert.equal(count, 0));
  const err = new ApiClientError({ status: 409, code: "constructor", message: "private", url: "/", method: "POST" });
  assert.ok(!dealError(err, true).includes("private"));
});

async function interruptResume(useCodes: boolean) {
  data = { ...paused, code_redemption: useCodes };
  fail = new ApiClientError({ status: 503, code: "license_unavailable", message: "private-synthetic", url: "/", method: "POST" });
  const { qc: cache } = mount("");
  const consent = await screen.findByRole("checkbox");
  const key = ["billing", "usage", tenant];
  cache.setQueryData(key, { minutes: 0 });
  fireEvent.click(consent);
  fireEvent.click(screen.getByRole("button", { name: "Enable prepaid calling" }));
  await screen.findByRole("alert");
  assert.equal(screen.queryByText(/private-synthetic/), null);
  assert.equal(cache.getQueryState(key)?.isInvalidated, true);
  assert.deepEqual(writes.map(w => w.path), ["/billing/appsumo/resume"]);
}

for (const useCodes of [true, false]) {
  test(`refresh after an uncertain prepaid result keeps the buyer out of redemption (codes ${useCodes})`, async () => {
    await interruptResume(useCodes);
    data = { ...pending, pending: null, code_redemption: useCodes };
    fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
    await screen.findByText("Check your prepaid balance");
    assert.equal(screen.getByRole("link", { name: "View billing" }).getAttribute("href")?.replace(/\/$/, ""), "/billing");
    assert.equal(screen.getByRole("link", { name: "Contact support" }).getAttribute("href")?.replace(/\/$/, ""), "/contact");
    assert.equal(screen.queryByText("Enter your AppSumo code"), null);
    assert.equal(screen.queryByText("Start from your AppSumo purchase"), null);
    assert.equal(screen.queryByText("Prepaid calling is enabled"), null);
    assert.equal(screen.queryByRole("checkbox"), null);
    assert.equal(writes.length, 1);
  });
}

test("a still-paused account requires fresh consent after an uncertain result", async () => {
  await interruptResume(true);
  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  const consent = await screen.findByRole("checkbox");
  const action = screen.getByRole("button", { name: "Enable prepaid calling" }) as HTMLButtonElement;
  assert.equal((consent as HTMLInputElement).checked, false);
  assert.equal(action.disabled, true);
  fireEvent.click(action);
  assert.equal(writes.length, 1);
  fail = undefined;
  fireEvent.click(consent);
  fireEvent.click(action);
  await screen.findByText("Prepaid calling is enabled");
  assert.equal(writes.length, 2);
});

test("a confirmed active license takes precedence over a previous prepaid error", async () => {
  await interruptResume(true);
  data = { ...active, code_redemption: true };
  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  await screen.findByText("Your license is active");
  assert.equal(screen.queryByText("Check your prepaid balance"), null);
  assert.equal(writes.length, 1);
});

test("a new license offer still requires review after a prepaid error", async () => {
  await interruptResume(false);
  data = pending;
  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  await screen.findByText("Confirm your workspace");
  assert.equal((screen.getByRole("button", { name: "Activate license" }) as HTMLButtonElement).disabled, true);
  assert.equal(writes.length, 1);
});

test("an expired session cannot use the prepaid result to skip recent sign-in", async () => {
  await interruptResume(true);
  data = { ...pending, pending: null, code_redemption: true, recent_sign_in: false };
  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  await screen.findByText("Sign in again to confirm");
  assert.equal(screen.queryByText("Check your prepaid balance"), null);
  assert.equal(writes.length, 1);
});

test("a failed reread cannot show prepaid success or repeat the write", async () => {
  await interruptResume(true);
  const normal = client.request;
  let reads = 0;
  client.request = (async (request: HttpRequestOptions) => {
    if (request.path === "/billing/appsumo") {
      reads++;
      throw new Error("private-read-failure");
    }
    return normal.call(client, request);
  }) as typeof client.request;
  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  await screen.findByText(/couldn’t load the license/i);
  assert.equal(reads, 1);
  assert.equal(writes.length, 1);
  assert.equal(screen.queryByText("Prepaid calling is enabled"), null);
  assert.equal(screen.queryByText("Check your prepaid balance"), null);
  assert.equal(screen.queryByText(/private-read-failure/), null);
  client.request = normal;
  data = { ...pending, pending: null, code_redemption: true };
  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  await screen.findByText("Check your prepaid balance");
  assert.equal(writes.length, 1);
});

test("lost administrator access still blocks the prepaid recovery screen", async () => {
  await interruptResume(false);
  data = { ...pending, owner: false, pending: null, code_redemption: false };
  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  await screen.findByText("You need admin access");
  assert.equal(screen.queryByText("Check your prepaid balance"), null);
  assert.equal(writes.length, 1);
});

function signedOut() {
  client.getMe = async () => { throw new ApiClientError({ status: 401, code: "unauthorized",
    message: "sign in", method: "GET", url: "/auth/me" }); };
}

const resumed: DealAccount = { ...pending, pending: null, intake_open: true, prepaid_resumed: true };

for (const useCodes of [true, false]) {
  test(`a reload still shows the saved prepaid choice (codes ${useCodes})`, async () => {
    data = { ...resumed, code_redemption: useCodes, recent_sign_in: false };
    mount("");
    await screen.findByText("Prepaid calling is enabled");
    assert.equal(screen.queryByText("Sign in again to confirm"), null);
    assert.equal(screen.queryByText("Start from your AppSumo purchase"), null);
    assert.equal(screen.queryByText("Enter your AppSumo code"), null);
    assert.equal(writes.length, 0);
  });

  test(`the saved choice settles an uncertain result (codes ${useCodes})`, async () => {
    await interruptResume(useCodes);
    data = { ...resumed, code_redemption: useCodes };
    fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
    await screen.findByText("Prepaid calling is enabled");
    assert.equal(screen.queryByText("Check your prepaid balance"), null);
    assert.equal(writes.length, 1);
  });
}

test("a buyer with prepaid calling can still enter a new code after a fresh sign-in", async () => {
  data = { ...resumed, code_redemption: true };
  mount("");
  await screen.findByLabelText("Redemption code");
  assert.ok(screen.getByText(/Prepaid calling is enabled for this workspace/));
  assert.equal(screen.getByRole("link", { name: "View billing" }).getAttribute("href")?.replace(/\/$/, ""), "/billing");
});

test("a definite refusal is never shown as an uncertain result", async () => {
  data = paused;
  fail = new ApiClientError({ status: 409, code: "plan_conflict", message: "x", url: "/", method: "POST" });
  mount("");
  fireEvent.click(await screen.findByRole("checkbox"));
  fireEvent.click(screen.getByRole("button", { name: "Enable prepaid calling" }));
  await screen.findByText(/already has a plan or a purchase in progress/);
  data = { ...pending, pending: null };
  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  await screen.findByText("Start from your AppSumo purchase");
  assert.equal(screen.queryByText("Check your prepaid balance"), null);
});

test("only an answered refusal counts as definite", () => {
  const error = (status?: number) => new ApiClientError({ status, code: "x", message: "x", url: "/", method: "POST" });
  for (const status of [400, 401, 403, 404, 409, 422, 429]) assert.equal(dealRefused(error(status)), true, String(status));
  for (const status of [undefined, 408, 500, 502, 503]) assert.equal(dealRefused(error(status)), false, String(status));
  assert.equal(dealRefused(new Error("network")), false);
});

test("a refusal without a known reason says that nothing changed", () => {
  const error = (status?: number, code = "x") => new ApiClientError({ status, code, message: "private", url: "/", method: "POST" });
  for (const status of [400, 404, 409, 422]) assert.match(dealError(error(status), true), /^Nothing was changed\./, String(status));
  for (const status of [undefined, 408, 500, 503]) assert.match(dealError(error(status), true), /couldn’t confirm the result/, String(status));
  assert.match(dealError(error(409, "deal_unavailable"), true), /could not be matched/);
  assert.match(dealError(error(404)), /couldn’t load the license/);
});

test("the prepaid message never promises a balance the page has not read", async () => {
  data = { ...resumed, usage: null };
  mount("");
  await screen.findByText("Prepaid calling is enabled");
  assert.equal(screen.queryByText(/balance is available/), null);
  assert.ok(screen.getByText(/See how many are left in Billing/));
});

test("leaving before the answer still marks Billing for a new read", async () => {
  for (const outcome of ["saved", "lost"]) {
    data = paused;
    writes = [];
    const { qc: cache, unmount } = mount("");
    const key = ["billing", "usage", tenant];
    cache.setQueryData(key, { minutes: 0 });
    const normal = client.request;
    let answer!: () => void;
    client.request = (async (req: HttpRequestOptions) => {
      if (req.path !== "/billing/appsumo/resume") return normal.call(client, req);
      await new Promise<void>((resolve) => { answer = resolve; });
      if (outcome === "lost") throw new Error("connection lost");
      return { result: "resumed" };
    }) as typeof client.request;
    fireEvent.click(await screen.findByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Enable prepaid calling" }));
    await waitFor(() => assert.equal(typeof answer, "function"));
    unmount();
    assert.equal(cache.getQueryState(key)?.isInvalidated, false);
    answer();
    await waitFor(() => assert.equal(cache.getQueryState(key)?.isInvalidated, true, outcome));
    client.request = normal;
    cleanup();
  }
});

test("a paused buyer with an expired purchase link can still use paid minutes", async () => {
  data = { ...paused, pending_problem: "invalid_ticket" };
  mount("");
  await screen.findByRole("button", { name: "Enable prepaid calling" });
  assert.ok(screen.getByText(/Your confirmation expired/));
  assert.equal(writes.length, 0);
});

test("closed activations hide every way in but keep the purchase message", async () => {
  offer = { open: false, code_redemption: false, tiers: [] };
  signedOut();
  mount("");
  await screen.findByText("New activations are paused");
  assert.ok(screen.getByText(/purchase stays valid/));
  assert.equal(screen.queryByRole("link", { name: "Create an account" }), null);
  assert.equal(screen.queryByText("How to activate"), null);
  const target = new URL(screen.getByRole("link", { name: "Sign in to Billing" }).getAttribute("href")!, "https://example.invalid");
  assert.equal(target.pathname.replace(/\/$/, "") + target.search, "/auth/login?next=%2Fbilling%2F");
});

for (const useCodes of [true, false]) {
  test(`a signed-in buyer cannot start or confirm while activations are closed (codes ${useCodes})`, async () => {
    for (const view of [pending, { ...pending, pending: null }]) {
      data = { ...view, code_redemption: useCodes, intake_open: false };
      const { unmount } = mount("");
      await screen.findByText("New activations are paused");
      assert.equal(screen.queryByRole("button", { name: "Activate license" }), null);
      assert.equal(screen.queryByLabelText("Redemption code"), null);
      unmount();
    }
    assert.equal(writes.length, 0);
  });
}

test("closed activations leave an active license and paid minutes in reach", async () => {
  data = { ...active, intake_open: false };
  const first = mount("");
  await screen.findByText("Your license is active");
  first.unmount();
  data = { ...paused, intake_open: false };
  const second = mount("");
  await screen.findByRole("button", { name: "Enable prepaid calling" });
  second.unmount();
  data = { ...resumed, intake_open: false };
  mount("");
  await screen.findByText("Prepaid calling is enabled");
  assert.equal(screen.queryByText(/Bought a new deal/), null);
});

test("a visitor sees the steps, the approved tiers and where to get help", async () => {
  offer = { open: true, code_redemption: false, tiers: [
    { ...terms, partner_plan_name: "Starter" }, { ...terms, tier: 2, partner_plan_name: "Growth", minutes: 1200, allow_topups: false },
  ] };
  signedOut();
  mount("");
  await screen.findByRole("heading", { name: "How to activate" });
  assert.ok(screen.getByText(/Select Redeem next to Talk-Lee/));
  assert.ok(screen.getByRole("heading", { name: "Tier 1 · Starter" }));
  assert.ok(screen.getByRole("heading", { name: "Tier 2 · Growth" }));
  assert.ok(screen.getByText("1,200 AI minutes each month"));
  assert.ok(screen.getByText("Extra minutes are not available on this tier."));
  assert.ok(screen.getByRole("link", { name: "Create an account" }));
  assert.ok(screen.getByRole("link", { name: "Contact support" }));
});

test("code buyers are told to copy a code and no terms are invented without approved tiers", async () => {
  offer = { open: true, code_redemption: true, tiers: [] };
  signedOut();
  mount("");
  await screen.findByText("Copy your code");
  assert.equal(screen.queryByText("What each tier includes"), null);
});

test("a server without this feature shows the closed page, not a way in", async () => {
  offer = new ApiClientError({ status: 404, code: "not_found", message: "x", url: "/auth/appsumo/offer", method: "GET" });
  signedOut();
  mount("");
  await screen.findByText("New activations are paused");
  assert.equal(screen.queryByRole("link", { name: "Create an account" }), null);
  assert.equal(screen.queryByText("How to activate"), null);
});

test("two plans may share a tier number", async () => {
  offer = { open: true, code_redemption: false, tiers: [
    { ...terms, partner_plan_name: "Starter" }, { ...terms, partner_plan_name: "Growth" },
  ] };
  const problems: unknown[][] = [];
  const normal = console.error;
  console.error = (...args: unknown[]) => { problems.push(args); };
  try {
    signedOut();
    mount("");
    await screen.findByRole("heading", { name: "Tier 1 · Starter" });
    assert.ok(screen.getByRole("heading", { name: "Tier 1 · Growth" }));
  } finally { console.error = normal; }
  assert.equal(problems.filter((args) => String(args[0]).includes("same key")).length, 0);
});

test("an unreadable offer keeps sign-in available and shows no terms", async () => {
  offer = new Error("private-offer-failure");
  signedOut();
  mount("");
  await screen.findByRole("link", { name: "Create an account" });
  await screen.findByRole("heading", { name: "How to activate" });
  assert.equal(screen.queryByText(/private-offer-failure/), null);
  assert.equal(screen.queryByText("What each tier includes"), null);
});

test("a signed-in buyer and a returned result do not get the visitor sections", async () => {
  data = pending;
  const { unmount } = mount("");
  await screen.findByText("Confirm your workspace");
  assert.equal(screen.queryByText("How to activate"), null);
  unmount();
  signedOut();
  mount("closed");
  await screen.findByText("New activations are paused");
  assert.equal(screen.queryByText("How to activate"), null);
});

const refused = () => { throw new ApiClientError({ status: 401, code: "unauthorized", message: "sign in", method: "GET", url: "/auth/me" }); };
const ENDED_LINE = "Your sign-in has ended. Please sign in again to continue.";

test("B-12: a buyer whose sign-in ended is told so above the sign-in choice", async () => {
  sessionStorage.setItem("talky.signin.tab", "signed-in");
  client.getMe = (async () => refused()) as typeof client.getMe;
  mount("");
  await screen.findByRole("link", { name: "Sign in" });
  await waitFor(() => assert.ok(screen.getByText(ENDED_LINE)));
  assert.ok(screen.getByRole("link", { name: "Create an account" }));
  assert.equal(writes.length, 0);
});

test("B-12: a first-time visitor, who never signed in on this tab, is not told a sign-in ended", async () => {
  client.getMe = (async () => refused()) as typeof client.getMe;
  mount("");
  await screen.findByRole("link", { name: "Sign in" });
  await new Promise((resolve) => setTimeout(resolve, 50));
  assert.equal(screen.queryByText(ENDED_LINE), null);
});
