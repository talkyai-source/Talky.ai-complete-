import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import test, { afterEach, mock } from "node:test";
import { fileURLToPath } from "node:url";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { AppRouterContext } from "next/dist/shared/lib/app-router-context.shared-runtime";
import { PathnameContext } from "next/dist/shared/lib/hooks-client-context.shared-runtime";
import { ThemeProvider } from "@/components/providers/theme-provider";
import { AuthProvider } from "@/lib/auth-context";
import { api, type MeResponse } from "@/lib/api";
import { ApiClientError } from "@/lib/http-client";
import { apiBaseUrl, env } from "@/lib/env";
import PricingPage from "./page";
import { signUpFor } from "./plan-cta";

// W2-T2 to T10: what the rendered pricing page says and where its buttons go.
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
const publicPlans = [
    { id: "basic", name: "Basic", minutes: 320, concurrent_calls: 3, billing_mode: "live",
        price_options: [offer("month", 10900), offer("year", 108500)] },
    { id: "business", name: "Business", minutes: 1100, concurrent_calls: 12, billing_mode: "live",
        price_options: [offer("month", 33900), offer("year", 360000)] },
];
const subscriberPackages = [{ code: "current_subscriber", price_cents: 8400, minutes: 200, currency: "usd", currency_exponent: 2 }];

async function renderPricing(signedIn: boolean, catalog: unknown = publicPlans, subscriber: unknown = subscriberPackages) {
    env.NEXT_PUBLIC_API_BASE_URL = apiBase;
    assert.equal(apiBaseUrl(), apiBase);
    mock.method(globalThis, "fetch", async (input: unknown) => {
        if (input === "/api/display-currency") return new Response(JSON.stringify({ currency: null }), { status: 200, headers: { "Content-Type": "application/json" } });
        if (input === `${apiBase}/plans/`) return Response.json(catalog);
        if (input === `${apiBase}/plans/subscriber-bundles`) return Response.json(subscriber);
        if (input === `${apiBase}/plans/payg`) return Response.json({ checkout_available: true, packages: subscriberPackages });
        throw new Error("Unexpected request");
    });
    // A signed-in browser holds the stored session token (auth-token.ts); on a public page the account
    // is only read when one is there (auth-context.tsx:368-370).
    if (signedIn) localStorage.setItem("talklee.auth.token", "dummy");
    mock.method(api, "getMe", async () => {
        if (!signedIn) throw new ApiClientError({ status: 401, code: "unauthorized", message: "Sign in", url: "/auth/me", method: "GET" });
        return { id: "user-1", email: "owner@example.test", role: "tenant_admin", tenant_id: "tenant-1", minutes_remaining: 0 } as MeResponse;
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

const here = path.dirname(fileURLToPath(import.meta.url));
const pageSource = readFileSync(path.join(here, "page.tsx"), "utf8");
const payAsYouGoSource = readFileSync(path.join(here, "pay-as-you-go.tsx"), "utf8");

function sectionText(container: HTMLElement, label: string): string {
    const section = container.querySelector(`section[aria-label="${label}"]`);
    assert.ok(section, `the page has the section ${label}`);
    return section.textContent ?? "";
}
function headingSection(container: HTMLElement, heading: string): HTMLElement {
    const h2 = [...container.querySelectorAll("h2")].find((node) => node.textContent === heading);
    assert.ok(h2, `the page has the heading ${heading}`);
    return h2.closest("section") as HTMLElement;
}

test("request-time HTML uses the default API origin to show prices and purchase links without browser effects", async () => {
    env.NEXT_PUBLIC_API_BASE_URL = undefined;
    const defaultApi = apiBaseUrl();
    const fetched: string[] = [];
    mock.method(globalThis, "fetch", async (url: string, init: RequestInit) => {
        fetched.push(url);
        assert.equal(init.method, "GET");
        assert.equal(init.credentials, "omit");
        assert.equal(init.cache, "no-store");
        assert.equal(init.redirect, "error");
        assert.ok(init.signal);
        if (url.endsWith("/plans/")) return Response.json(publicPlans);
        if (url.endsWith("/subscriber-bundles")) return Response.json(subscriberPackages);
        if (url.endsWith("/payg")) return Response.json({ checkout_available: true, packages: subscriberPackages });
        throw new Error("Unexpected request");
    });
    const route = await PricingPage();
    const html = renderToStaticMarkup(<AppRouterContext.Provider value={router}><PathnameContext.Provider value="/pricing/">
        <AuthProvider><ThemeProvider>{route}</ThemeProvider></AuthProvider>
    </PathnameContext.Provider></AppRouterContext.Provider>);
    assert.deepEqual(fetched.sort(), [`${defaultApi}/plans/`, `${defaultApi}/plans/payg`, `${defaultApi}/plans/subscriber-bundles`]);
    assert.match(html, /\$1,085\.00/);
    assert.match(html, /\$84\.00/);
    assert.match(html, /Select Basic/);
    assert.match(html, /interval%3Dyear%26plan%3Dbasic/);
    assert.match(html, /Buy minutes/);
    assert.doesNotMatch(html, /Loading (?:current |bundle )?prices?/i);
});

test("request-time failure offers contact, browser recovery retries only missing reads and history restore refreshes all", async () => {
    env.NEXT_PUBLIC_API_BASE_URL = apiBase;
    const reads: string[] = [];
    let reachable = false;
    mock.method(globalThis, "fetch", async (url: string) => {
        if (url === "/api/display-currency") return Response.json({ currency: null });
        reads.push(url);
        if (url.endsWith("/subscriber-bundles")) return Response.json(subscriberPackages);
        if (!reachable) return new Response(null, { status: 503 });
        if (url.endsWith("/plans/")) return Response.json(publicPlans);
        if (url.endsWith("/payg")) return Response.json({ checkout_available: true, packages: subscriberPackages });
        throw new Error("Unexpected request");
    });
    const route = await PricingPage();
    const tree = <AppRouterContext.Provider value={router}><PathnameContext.Provider value="/pricing/">
        <AuthProvider><ThemeProvider>{route}</ThemeProvider></AuthProvider>
    </PathnameContext.Provider></AppRouterContext.Provider>;
    const html = renderToStaticMarkup(tree);
    assert.match(html, /Contact us about pricing/);
    assert.match(html, /\$84\.00/);
    assert.doesNotMatch(html, /Select Basic|Buy minutes|Loading (?:current |bundle )?prices?/i);
    reachable = true;
    await act(async () => { render(tree); });
    assert.ok(screen.getByRole("link", { name: "Select Basic" }));
    assert.equal(reads.length, 5, "only two unverified sources retried on mount");
    reachable = false;
    await act(async () => {
        const restore = new window.Event("pageshow");
        Object.defineProperty(restore, "persisted", { value: true });
        window.dispatchEvent(restore);
    });
    assert.equal(reads.length, 8, "all three sources rechecked on browser history restore");
    assert.equal(screen.queryByRole("link", { name: "Select Basic" }), null);
    assert.equal(screen.queryByRole("link", { name: "Buy minutes" }), null);
    assert.ok(screen.getByRole("link", { name: "Contact us about pricing." }));
});

test("annual totals, monthly equivalents and plan-specific savings use verified current offers", async () => {
    const { container } = await renderPricing(false);
    const text = container.textContent ?? "";
    assert.match(text, /\$1,085\.00 \/ year/);
    assert.match(text, /\$90\.42 \/ month/);
    assert.match(text, /\$3,600\.00 \/ year/);
    assert.match(text, /save 17% vs monthly/);
    assert.match(text, /save 12% vs monthly/);
});

test("W2-T1 the page shows the catalogue's plan figures and bundles", async () => {
    const { container } = await renderPricing(false);
    const text = container.textContent ?? "";
    for (const figure of ["$109.00 / month", "$339.00 / month", "320/month", "1,100/month", "$84.00", "200 AI minutes", "$0.42 per AI minute"]) {
        assert.ok(text.includes(figure), `the page shows ${figure}`);
    }
    for (const highlight of ["Concurrent calls: 3", "Concurrent calls: 12"]) {
        assert.ok(text.includes(highlight), highlight);
    }
});

test("the released unlimited allowance sentinel agrees with Billing", async () => {
    const { container } = await renderPricing(false, [{ ...publicPlans[0], minutes: 0 }]);
    assert.match(planCard(container, "Basic").textContent ?? "", /Unlimited/);
    assert.doesNotMatch(container.textContent ?? "", /\b0\/month/);
});

test("unavailable and test-mode offers do not show a charge or a discount", async () => {
    const basic = { ...publicPlans[0], price_options: [offer("month", 10900), { ...offer("year", 108500), checkout_available: false }] };
    const { container } = await renderPricing(false, [basic, { ...publicPlans[1], billing_mode: "test" }], []);
    assert.match(container.textContent ?? "", /See Billing for current availability/);
    assert.equal(screen.queryByRole("link", { name: "Select Basic" }), null);
    assert.equal(screen.queryByRole("link", { name: "Select Business" }), null);
    fireEvent.click(screen.getByRole("switch", { name: "Annual" }));
    assert.ok(screen.getByRole("link", { name: "Select Basic" }));
    assert.doesNotMatch(container.textContent ?? "", /1,085|3,600|save \d+%|\$0\.40/);
    const section = headingSection(container, "AI minute top-up bundles");
    assert.match(section.textContent ?? "", /Check Billing/);
    assert.doesNotMatch(section.textContent ?? "", /\$/);
});

test("foreign-currency offers preserve the provider's minor units and cannot claim cross-currency savings", async () => {
    const basic = { ...publicPlans[0], price_options: [offer("month", 10900), {
        ...offer("year", 272750), currency: "kwd", currency_exponent: 3,
    }] };
    const { container } = await renderPricing(false, [basic], [{ ...subscriberPackages[0], currency: "jpy", currency_exponent: 0 }]);
    const card = planCard(container, "Basic");
    assert.match(card.textContent ?? "", /KWD\s*272\.750 \/ year/);
    assert.doesNotMatch(card.textContent ?? "", /save|vs monthly/i);
    assert.match(headingSection(container, "AI minute top-up bundles").textContent ?? "", /¥8,400/);
});

test("W2-T3 minutes wording: only 'AI minutes' and 'Telephone (PSTN / SIP) usage'", async () => {
    const { container } = await renderPricing(false);
    const text = container.textContent ?? "";
    for (const variant of [new RegExp("Talk" + "lee", "i"), /AI-minute/i, /AI platform minutes/i, /platform minutes/i, /Telephone\/PSTN\/SIP/i, /PSTN\/SIP/i, /telephone minutes/i, /carrier (usage|charges|minutes)/i, /telephony/i, /billed separately/i]) {
        assert.doesNotMatch(text, variant, `the page must not say ${variant}`);
    }
    assert.doesNotMatch(text, /(?<!Telephone \()PSTN|PSTN(?! \/ SIP\) usage)/, "every PSTN is inside the one term");
    assert.ok(text.includes("Telephone (PSTN / SIP) usage is not included in AI minutes."));
    assert.ok(headingSection(container, "Telephone usage").textContent!.includes("Its cost depends on the phone line you connect."));
});

test("W2-T4 no unfinished, temporary or quoted wording on the page or in its sources", async () => {
    const { container } = await renderPricing(false);
    const forbidden = [/indicative/i, /client agreement/i, /coming soon/i, /temporar/i, /for now/i, /\bTBD\b/, /can be quoted/i, /quote/i, /custom pricing/i, /custom minute bundles/i, /custom carrier rates/i, /should be confirmed/i];
    for (const source of [container.textContent ?? "", pageSource, payAsYouGoSource]) {
        for (const pattern of forbidden) assert.doesNotMatch(source, pattern, `forbidden: ${pattern}`);
    }
});

test("W2-T5 ElevenLabs is one line: a separate premium add-on with its figure and no button", async () => {
    const { container } = await renderPricing(false);
    const list = headingSection(container, "Voice providers");
    const lines = [...list.querySelectorAll("li")].filter((li) => /ElevenLabs/.test(li.textContent ?? ""));
    assert.equal(lines.length, 1);
    assert.match(lines[0].textContent ?? "", /^• ElevenLabs voices are a separate premium add-on: \$50\/month\. Contact us about availability and billing\.$/);
    assert.equal(within(lines[0]).getByRole("link").getAttribute("href")?.replace(/\/$/, ""), "/contact");
    assert.equal(list.querySelectorAll("button").length, 0);
    const mentions = [...container.querySelectorAll("li")].filter((li) => /ElevenLabs/.test(li.textContent ?? ""));
    assert.equal(mentions.length, 1, "no second ElevenLabs sentence anywhere on the page");
});

test("W2-T6 the top-up sentences say a top-up can be bought at any time", async () => {
    const { container } = await renderPricing(false);
    const topups = headingSection(container, "AI minute top-up bundles").textContent!;
    assert.match(topups, /With an active paid plan you can buy extra AI minutes at any time\./);
    assert.match(topups, /\$84\.00/);
    const notes = headingSection(container, "Billing notes").textContent!;
    assert.match(notes, /you can buy a top-up at any time, not only when the included AI minutes have run out\./);
    assert.doesNotMatch(container.textContent!, /exhausted|before the next monthly renewal/i);
    assert.ok(!/larger custom|quoted/i.test(container.textContent!));
});

test("W2-T7 each plan states what the code does with recordings: a 90-day default setting, no automatic deletion", async () => {
    const { container } = await renderPricing(false);
    const sentence = "Recording retention setting: 90 days by default; recordings are not deleted automatically";
    const plans = sectionText(container, "Plans");
    assert.equal(plans.split(sentence).length - 1, 2, "both plan cards carry it");
    const rows = [...container.querySelectorAll("tr")].find((row) => row.querySelector("th")?.textContent === "Recording retention");
    assert.ok(rows);
    assert.equal(rows.textContent!.split(sentence).length - 1, 2, "both table cells carry it");
    assert.doesNotMatch(container.textContent!, /unless you change it|30 days|deleted after|deleted automatically after/i);
});

function planCard(container: HTMLElement, name: string): HTMLElement {
    const heading = [...container.querySelectorAll("section[aria-label=Plans] h2")].find((node) => node.textContent === name);
    assert.ok(heading, `card ${name}`);
    return heading.parentElement as HTMLElement;
}
// In this test environment next/link prints a path without its trailing slash. Next does not add it here
// (skipTrailingSlashRedirect is on): the proxy redirects a slash-less page address. The links are written with the slash
// (signUpFor, planPageFor) so the visitor is not redirected once more; those exact strings are asserted below.
const bare = (href: string | null) => (href ?? "").replace(/\/(\?|$)/, "$1");
const registerFor = (next: string) => bare(`/auth/register/?next=${encodeURIComponent(next)}`);

test("W2-T8 signed out, each plan button names its plan and goes to sign-up carrying the plan page with the chosen period", async () => {
    const { container } = await renderPricing(false);
    for (const name of ["Basic", "Business"]) {
        const link = within(planCard(container, name)).getByRole("link", { name: `Select ${name}` });
        assert.equal(link.getAttribute("href"), registerFor(`/billing/plans/?interval=year&plan=${name.toLowerCase()}`), `${name}: annual is on first paint`);
    }
    fireEvent.click(screen.getByRole("switch", { name: "Annual" }));
    for (const name of ["Basic", "Business"]) {
        const link = within(planCard(container, name)).getByRole("link", { name: `Select ${name}` });
        assert.equal(link.getAttribute("href"), registerFor(`/billing/plans/?interval=month&plan=${name.toLowerCase()}`), `${name}: monthly after the switch`);
    }
    fireEvent.click(screen.getByRole("switch", { name: "Annual" }));
    assert.equal(within(planCard(container, "Basic")).getByRole("link", { name: "Select Basic" }).getAttribute("href"), registerFor("/billing/plans/?interval=year&plan=basic"));
});

test("W2-T9 signed in, the same buttons go straight to the plan page", async () => {
    const { container } = await renderPricing(true);
    for (const name of ["Basic", "Business"]) {
        const link = within(planCard(container, name)).getByRole("link", { name: `Select ${name}` });
        await waitFor(() => assert.equal(bare(link.getAttribute("href")), `/billing/plans?interval=year&plan=${name.toLowerCase()}`));
    }
    fireEvent.click(screen.getByRole("switch", { name: "Annual" }));
    assert.equal(bare(within(planCard(container, "Business")).getByRole("link", { name: "Select Business" }).getAttribute("href")), "/billing/plans?interval=month&plan=business");
});

test("W2-T10 the Pay as you go card has a button: signed out to sign-up carrying the Billing page, signed in to Billing", async () => {
    const out = await renderPricing(false);
    const card = out.container.querySelector('section[aria-label="Pay as you go"]') as HTMLElement;
    assert.equal(within(card).getByRole("link", { name: "Buy minutes" }).getAttribute("href"), registerFor("/billing/"));
    cleanup();
    const signedIn = await renderPricing(true);
    const card2 = signedIn.container.querySelector('section[aria-label="Pay as you go"]') as HTMLElement;
    await waitFor(() => assert.equal(bare(within(card2).getByRole("link", { name: "Buy minutes" }).getAttribute("href")), "/billing"));
});

test("W2 the page starts no checkout of its own: its buttons are plain links to the dashboard's pages", async () => {
    const { container } = await renderPricing(false);
    assert.equal(container.querySelectorAll('section[aria-label="Plans"] button, section[aria-label="Pay as you go"] button').length, 0);
    assert.doesNotMatch(pageSource + readFileSync(path.join(here, "plan-cta.tsx"), "utf8"), /fetch\(|api\.|createCheckout|stripe|paypal/i);
});

test("L5 the signed-out links are written with the trailing slash, so the proxy does not redirect them again", () => {
    assert.equal(signUpFor("/billing/plans/?interval=year"), `/auth/register/?next=${encodeURIComponent("/billing/plans/?interval=year")}`);
    assert.equal(signUpFor("/billing/"), `/auth/register/?next=${encodeURIComponent("/billing/")}`);
});
