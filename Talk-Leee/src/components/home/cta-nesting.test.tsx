import assert from "node:assert/strict";
import test, { afterEach } from "node:test";
import React from "react";
import { act, cleanup, render } from "@testing-library/react";
import { AppRouterContext } from "next/dist/shared/lib/app-router-context.shared-runtime";
import { PathnameContext } from "next/dist/shared/lib/hooks-client-context.shared-runtime";

import { ThemeProvider } from "@/components/providers/theme-provider";
import { AuthProvider } from "@/lib/auth-context";
import { apiBaseUrl, env } from "@/lib/env";
import { CTASection } from "./cta-section";
import HealthcarePage from "@/app/industries/healthcare/page";
import PricingPage from "@/app/pricing/page";
import EducationPage from "@/app/industries/education/page";
import { PUBLIC_CATALOG_READS } from "../../../tests/support/public-pricing";

const originalApiBase = env.NEXT_PUBLIC_API_BASE_URL;
const syntheticApiBase = "https://catalog.example.invalid/api/v1";
const displayCurrencyPath = "/api/display-currency";
afterEach(() => { cleanup(); env.NEXT_PUBLIC_API_BASE_URL = originalApiBase; });

// The marketing navbar calls usePathname(), useRouter() and useAuth(); supply
// the contexts. Real components stay
// mounted; the public PAYG catalogue read has an exact synthetic fixture below.
function renderPublic(pathname: string, ui: React.ReactElement) {
    const router = {
        push: () => {},
        replace: () => {},
        refresh: () => {},
        back: () => {},
        forward: () => {},
        prefetch: async () => {},
    } as unknown as React.ContextType<typeof AppRouterContext>;
    return render(
        <AppRouterContext.Provider value={router}>
            <PathnameContext.Provider value={pathname}>
                <AuthProvider>
                    <ThemeProvider>{ui}</ThemeProvider>
                </AuthProvider>
            </PathnameContext.Provider>
        </AppRouterContext.Provider>,
    );
}

const BUTTON_BASE = ["inline-flex", "items-center", "justify-center"];

const cases: Array<[string, React.ComponentType, number]> = [
    // FX5: 9 -> 6. The three made-up plan cards (Starter / Growth or Practice / Enterprise)
    // and their three buttons were removed from each page.
    // Then Healthcare 6 -> 5 ("Discuss Your Workflow") and Education 6 -> 4 ("Get Started"
    // under "What We Do", "Book a Demo" under "How It Works") were removed.
    ["/industries/healthcare/", HealthcarePage, 5],
    ["/industries/education/", EducationPage, 4],
    ["/pricing/", PricingPage, 5],
    ["/", CTASection, 1],
];

for (const [pathname, Page, expectedCtas] of cases) {
    test(`${pathname}: no link contains a button and each CTA is one styled link`, async (context) => {
        env.NEXT_PUBLIC_API_BASE_URL = syntheticApiBase;
        assert.equal(apiBaseUrl(), syntheticApiBase);
        const catalogRequests: Array<Parameters<typeof fetch>> = [];
        // Real pricing components read the three catalogs and display currency.
        // Each allowed read has a synthetic response.
        context.mock.method(globalThis, "fetch", async (...args: Parameters<typeof fetch>) => {
            catalogRequests.push(args);
            if (args[0] === displayCurrencyPath) {
                assert.deepEqual(args, [displayCurrencyPath]);
                // "Dollars only": the page renders exactly as it does for a US visitor.
                return new Response(JSON.stringify({ currency: null }), {
                    status: 200,
                    headers: { "Content-Type": "application/json" },
                });
            }
            assert.equal(args[1]?.method ?? "GET", "GET");
            assert.equal(args[1]?.body, undefined);
            const fixture = PUBLIC_CATALOG_READS.find(row => `${syntheticApiBase}${row.path}` === String(args[0]).replace(/\/$/, ""));
            assert.ok(fixture, "Pricing reads only its public catalog endpoints");
            return Response.json(fixture.body);
        });
        let rendered!: ReturnType<typeof renderPublic>;
        await act(async () => { rendered = renderPublic(pathname, Page === PricingPage ? await PricingPage() : <Page />); });
        const { container } = rendered;
        assert.equal(container.querySelectorAll("a button").length, 0, "anchor containing a button");
        assert.equal(container.querySelectorAll("button a").length, 0, "button containing an anchor");
        // The former <Link><Button> pairs now render as one <a> carrying the
        // Button classes, so the appearance is unchanged.
        const styledLinks = [...container.querySelectorAll("a")].filter((a) =>
            BUTTON_BASE.every((c) => a.classList.contains(c)),
        );
        assert.equal(styledLinks.length, expectedCtas);
        for (const a of styledLinks) {
            assert.ok(a.getAttribute("href"), "CTA link has a destination");
            assert.ok(a.textContent?.trim(), "CTA link has an accessible name");
        }
        assert.deepEqual(
            catalogRequests.map(args => String(args[0]).replace(/\/$/, "")).sort(),
            pathname === "/pricing/" ? [displayCurrencyPath, ...PUBLIC_CATALOG_READS.map(row => `${syntheticApiBase}${row.path}`)].sort() : [],
            "Only Pricing reads its display currency, plans and two bundle audiences, once each",
        );
    });
}
