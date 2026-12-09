import assert from "node:assert/strict";
import test, { afterEach, mock } from "node:test";
import React from "react";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { AppRouterContext } from "next/dist/shared/lib/app-router-context.shared-runtime";
import { PathnameContext } from "next/dist/shared/lib/hooks-client-context.shared-runtime";
import { ThemeProvider } from "@/components/providers/theme-provider";
import { AuthProvider } from "@/lib/auth-context";
import { api } from "@/lib/api";
import { ApiClientError } from "@/lib/http-client";
import { env } from "@/lib/env";
import PricingPage from "./page";

// The billing switch on the whole pricing page: what the plan cards show and where the
// plan buttons go in each of its two states. The page is rendered as in ./pricing-page.test.tsx.
const originalApiBase = env.NEXT_PUBLIC_API_BASE_URL;
const apiBase = "https://catalog.example.invalid/api/v1";
afterEach(() => { cleanup(); mock.restoreAll(); env.NEXT_PUBLIC_API_BASE_URL = originalApiBase; localStorage.clear(); });

const router = { push() {}, replace() {}, refresh() {}, back() {}, forward() {}, async prefetch() {} } as unknown as React.ContextType<typeof AppRouterContext>;

function offer(interval: "month" | "year", amount_minor: number) {
    return {
        id: "b2046e3c-3a3a-46c4-89b7-eb746580f763", kind: "stripe", interval, interval_count: 1,
        amount_minor, currency: "usd", currency_exponent: 2, active: true, checkout_available: true,
    };
}
const plans = [
    { id: "basic", name: "Basic", minutes: 320, concurrent_calls: 3, billing_mode: "live",
        price_options: [offer("month", 10900), offer("year", 108500)] },
    { id: "business", name: "Business", minutes: 1100, concurrent_calls: 12, billing_mode: "live",
        price_options: [offer("month", 33900), offer("year", 360000)] },
];
const bundles = [{ code: "current_subscriber", price_cents: 8400, minutes: 200, currency: "usd", currency_exponent: 2 }];

async function renderPricing() {
    env.NEXT_PUBLIC_API_BASE_URL = apiBase;
    mock.method(globalThis, "fetch", async (input: unknown) => {
        if (input === "/api/display-currency") return Response.json({ currency: null });
        if (input === `${apiBase}/plans/`) return Response.json(plans);
        if (input === `${apiBase}/plans/subscriber-bundles`) return Response.json(bundles);
        if (input === `${apiBase}/plans/payg`) return Response.json({ checkout_available: true, packages: bundles });
        throw new Error("Unexpected request");
    });
    mock.method(api, "getMe", async () => {
        throw new ApiClientError({ status: 401, code: "unauthorized", message: "Sign in", url: "/auth/me", method: "GET" });
    });
    const page = await PricingPage();
    let view!: ReturnType<typeof render>;
    await act(async () => {
        view = render(
            <AppRouterContext.Provider value={router}>
                <PathnameContext.Provider value="/pricing/">
                    <AuthProvider><ThemeProvider>{page}</ThemeProvider></AuthProvider>
                </PathnameContext.Provider>
            </AppRouterContext.Provider>,
        );
    });
    return view;
}

function plansText(container: HTMLElement): string {
    const section = container.querySelector('section[aria-label="Plans"]');
    assert.ok(section, "the page has the plan cards");
    return section.textContent ?? "";
}
function planLinkInterval(container: HTMLElement, name: "Basic" | "Business"): string | null {
    const section = container.querySelector('section[aria-label="Plans"]') as HTMLElement;
    const href = within(section).getByRole("link", { name: `Select ${name}` }).getAttribute("href") ?? "";
    // Signed out, the plan page is carried inside the sign-up link's `next` value.
    const next = new URL(href, "http://localhost").searchParams.get("next") ?? "";
    assert.equal(new URL(next, "http://localhost").searchParams.get("plan"), name.toLowerCase(), `${name}: the link names its plan`);
    return new URL(next, "http://localhost").searchParams.get("interval");
}

function expectAnnual(container: HTMLElement, when: string) {
    assert.equal(screen.getByRole("switch", { name: "Annual" }).getAttribute("aria-checked"), "true", when);
    const text = plansText(container);
    assert.match(text, /\$1,085\.00 \/ year/, `${when}: Basic yearly price`);
    assert.match(text, /\$3,600\.00 \/ year/, `${when}: Business yearly price`);
    assert.match(text, /vs monthly/, `${when}: the yearly saving line`);
    assert.doesNotMatch(text, /\$109\.00 \/ month|\$339\.00 \/ month/, `${when}: no monthly price in the cards`);
    assert.equal(planLinkInterval(container, "Basic"), "year", when);
    assert.equal(planLinkInterval(container, "Business"), "year", when);
}
function expectMonthly(container: HTMLElement, when: string) {
    assert.equal(screen.getByRole("switch", { name: "Annual" }).getAttribute("aria-checked"), "false", when);
    const text = plansText(container);
    assert.match(text, /\$109\.00 \/ month/, `${when}: Basic monthly price`);
    assert.match(text, /\$339\.00 \/ month/, `${when}: Business monthly price`);
    assert.doesNotMatch(text, /\/ year|vs monthly/, `${when}: no yearly price or saving line in the cards`);
    assert.equal(planLinkInterval(container, "Basic"), "month", when);
    assert.equal(planLinkInterval(container, "Business"), "month", when);
}

test("Annual is chosen at first: annual prices and plan links with interval=year", async () => {
    const { container } = await renderPricing();
    expectAnnual(container, "first paint");
});

test("flipping to Monthly shows monthly prices and links with interval=month; flipping back restores Annual", async () => {
    const { container } = await renderPricing();
    fireEvent.click(screen.getByRole("switch", { name: "Annual" }));
    expectMonthly(container, "after one flip");
    fireEvent.click(screen.getByRole("switch", { name: "Annual" }));
    expectAnnual(container, "after flipping back");
});
