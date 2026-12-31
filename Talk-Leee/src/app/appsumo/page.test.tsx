import { afterEach, beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { cleanup, screen, waitFor } from "@testing-library/react";
import type { QueryClient } from "@tanstack/react-query";
import { PathnameContext } from "next/dist/shared/lib/hooks-client-context.shared-runtime";

import { api as client } from "@/lib/api";
import { AuthProvider } from "@/lib/auth-context";
import { ApiClientError, type HttpRequestOptions } from "@/lib/http-client";
import type { DealAccount } from "@/lib/appsumo";
import { renderWithQueryClient } from "@/test-utils/render";
import ActivationPage from "./page";

// AppSumo Day 2, tasks 1 and 2: the /appsumo header shows the site's headset
// logo, and the page ends with the Terms and Privacy links in every state.

const tenant = "795f3868-bb57-4903-babe-e51bde74c385";
const admin = {
  id: "50ca6cb6-0463-4081-b5de-d5184bd59d95", email: "owner@example.invalid",
  tenant_id: tenant, business_name: "Meadow Studio", role: "tenant_admin", minutes_remaining: 0, minutes_state: "known",
};
const terms = {
  version: "summer-1", tier: 1, partner_plan_name: "Example", minutes: 60, agents: 1,
  users: 3, campaigns: 4, concurrent_calls: 2, allow_topups: true,
};
const none: DealAccount = {
  enabled: true, tenant_id: tenant, workspace: admin.business_name, status: "none", current: null,
  recent_sign_in: true, owner: true, pending_problem: null, window_start: null, renews_at: null, usage: null, pending: null,
};
const pending: DealAccount = { ...none, pending: { ...terms, expires_at: "2027-01-01T12:15:00+00:00" } };
const active: DealAccount = {
  ...none, status: "active", current: { ...terms, bound_at: "2027-01-01T12:00:00Z" },
  window_start: "2027-01-01T12:00:00Z", renews_at: "2027-02-01T12:00:00Z",
  usage: { included_minutes_left: 42, purchased_minutes_left: 9, used_minutes: 18, remaining_minutes: 51 },
};
const ended: DealAccount = {
  ...none, status: "paused",
  usage: { included_minutes_left: 0, purchased_minutes_left: 9, used_minutes: 0, remaining_minutes: 9 },
};
const signedOut = new ApiClientError({ status: 401, code: "unauthorized", message: "Sign in", url: "/auth/me", method: "GET" });

const original = { me: client.getMe, request: client.request, fetch: globalThis.fetch };
let qc: QueryClient | undefined;

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  globalThis.fetch = async () => { throw new Error("Network disabled for this test."); };
});
afterEach(() => {
  cleanup();
  qc?.clear();
  qc = undefined;
  client.getMe = original.me;
  client.request = original.request;
  globalThis.fetch = original.fetch;
  client.clearToken();
});

type Visit = { result?: string; user?: typeof admin | null; account?: DealAccount; offerOpen?: boolean };

async function open({ result, user = null, account = none, offerOpen = true }: Visit) {
  client.getMe = (async () => { if (!user) throw signedOut; return user; }) as typeof client.getMe;
  client.request = (async (req: HttpRequestOptions) => {
    if (req.path === "/billing/appsumo") return account;
    if (req.path === "/auth/appsumo/offer") return { open: offerOpen, code_redemption: false, tiers: [] };
    throw new Error("unexpected request " + req.path);
  }) as typeof client.request;
  if (user) client.setToken("test-token");
  // The page is a server component: an async function that returns the page.
  const page = await ActivationPage({ searchParams: Promise.resolve(result ? { result } : {}) });
  const view = renderWithQueryClient(<PathnameContext.Provider value="/appsumo/"><AuthProvider>{page}</AuthProvider></PathnameContext.Provider>);
  qc = view.qc;
  return view;
}

function legalLinks() {
  return ["Terms of Service", "Privacy Policy"].map((name) =>
    screen.getAllByRole("link", { name }).map((link) => (link.getAttribute("href") ?? "").replace(/(.)\/$/, "$1")).join(","));
}

const source = (file: string) => readFileSync(path.join(process.cwd(), file), "utf8");
const logoPath = (text: string) => /<svg viewBox="327 327 369 369"[^>]*>\s*<path d="([^"]+)"/.exec(text)?.[1] ?? "";

test("the header shows the headset logo of the navigation bar and footer, with the same name, link and size", async () => {
  await open({});
  const home = screen.getByRole("link", { name: "Talk-Lee" });
  assert.equal(home.getAttribute("href"), "/");
  assert.equal(home.closest("header") !== null, true, "the logo link stays in the header");
  assert.equal(home.getAttribute("class"), "inline-flex items-center gap-2 text-xl font-bold tracking-tight");
  const icons = home.querySelectorAll("svg");
  assert.equal(icons.length, 1);
  const logo = icons[0]!;
  assert.equal(logo.getAttribute("viewBox"), "327 327 369 369");
  // The size the sound wave icon had.
  assert.equal(logo.getAttribute("class"), "size-6");
  assert.equal(logo.getAttribute("aria-hidden"), "true");
  assert.equal(logo.getAttribute("class")?.includes("lucide"), false, "the sound wave icon is gone");
  const drawn = logo.querySelector("path")?.getAttribute("d") ?? "";
  assert.ok(drawn.length > 1000);
  assert.equal(drawn, logoPath(source("src/components/home/navbar.tsx")), "the navigation bar's logo");
  assert.equal(drawn, logoPath(source("src/components/home/footer.tsx")), "the footer's logo");
  assert.doesNotMatch(source("src/app/appsumo/page.tsx"), /AudioLines/);
  // "Get help" keeps its place beside it.
  assert.equal(screen.getByRole("link", { name: "Get help" }).closest("header"), home.closest("header"));
});

const states: Array<[string, Visit, string | null]> = [
  ["while the account is still being checked", {}, null],
  ["signed out, activations open", {}, "Choose your Talk-Lee account"],
  ["signed out, activations paused", { offerOpen: false }, "New activations are paused"],
  ["signed out, the link result is bound", { result: "bound" }, "This license is already linked"],
  ["signed out, the link result is invalid", { result: "invalid" }, "We couldn’t verify the link"],
  ["signed in, ready to confirm", { user: admin, account: pending }, "Confirm your workspace"],
  ["signed in, license active", { user: admin, account: active }, "Your license is active"],
  ["signed in, license ended", { user: admin, account: ended }, "Resume prepaid calling"],
  ["signed in, confirmation expired", { user: admin, account: { ...none, pending_problem: "invalid_ticket" } }, "Your confirmation expired"],
  ["signed in, license linked to another workspace", { user: admin, account: { ...none, pending_problem: "already_bound" } }, "This license belongs to another workspace"],
  ["signed in, not an administrator", { user: { ...admin, role: "user" } }, "A workspace administrator is needed"],
  ["signed in, not the owner", { user: admin, account: { ...none, owner: false } }, "You need admin access"],
  ["signed in, sign-in needed again", { user: admin, account: { ...pending, recent_sign_in: false } }, "Sign in again to confirm"],
];

for (const [name, visit, heading] of states) {
  test(`the Terms and Privacy links show ${name}`, async () => {
    await open(visit);
    if (heading === null) {
      // Before any answer: the links are part of the page itself.
      assert.deepEqual(legalLinks(), ["/terms", "/privacy"]);
      return;
    }
    await waitFor(() => assert.equal(screen.queryByRole("heading", { name: heading }) !== null, true));
    assert.deepEqual(legalLinks(), ["/terms", "/privacy"]);
    // They are the last thing on the page.
    const main = screen.getByRole("main");
    const links = Array.from(main.querySelectorAll("a"));
    assert.deepEqual(links.slice(-2).map((link) => link.textContent), ["Terms of Service", "Privacy Policy"]);
  });
}

test("the link names are the ones the signup page uses", () => {
  const signup = source("src/app/auth/register/register-client.tsx");
  for (const [href, name] of [["/terms", "Terms of Service"], ["/privacy", "Privacy Policy"]]) {
    assert.match(signup, new RegExp(`<Link href="${href}"[^>]*>\\s*${name}\\s*</Link>`));
  }
});
