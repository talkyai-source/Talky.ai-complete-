import { expect, test, type Page, type Route } from "@playwright/test";
import { E2E_USER, mockApi, mockDashboardApi, signInAsE2eUser } from "./support/session";

/*
 * The AppSumo page on a phone and on a desktop: a visitor, a paused offer, a
 * slow and a failed offer, and a buyer who links a purchase. Every request is
 * answered here. AppSumo and the backend are never contacted.
 */

test.setTimeout(120_000);

const TERMS = {
    partner_plan_name: "Example deal", tier: 1, minutes: 300, agents: 2, users: 3, campaigns: 4,
    concurrent_calls: 2, allow_topups: true,
};
const OFFER = { open: true, code_redemption: false, tiers: [TERMS, { ...TERMS, tier: 2, partner_plan_name: "Example deal plus", minutes: 1200 }] };
const PENDING = {
    enabled: true, intake_open: true, prepaid_resumed: false, code_redemption: false, tenant_id: E2E_USER.tenant_id,
    workspace: E2E_USER.business_name, status: "none", current: null, recent_sign_in: true, owner: true,
    pending_problem: null, window_start: null, renews_at: null, usage: null,
    pending: { ...TERMS, version: "example-1", expires_at: "2027-01-01T12:15:00Z" },
};
const ACTIVE = {
    ...PENDING, status: "active", pending: null,
    current: { ...TERMS, version: "example-1", bound_at: "2027-01-01T12:00:00Z" },
    window_start: "2027-01-01T12:00:00Z", renews_at: "2027-02-01T12:00:00Z",
    usage: { used_minutes: 0, included_minutes_left: 300, purchased_minutes_left: 0, remaining_minutes: 300 },
};

const sizes = [["phone", 390, 844], ["desktop", 1366, 900]] as const;

function answer(route: Route, status: number, body: unknown) {
    return route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
}

async function visitor(page: Page, offer: (route: Route) => Promise<void>) {
    await page.route(/\/api\/v1\/auth\/(me|refresh)\/?(\?|$)/, (route) =>
        answer(route, 401, { error: { code: "unauthorized", message: "Sign in" } }));
    await page.route(/\/api\/v1\/auth\/appsumo\/offer/, offer);
}

async function fits(page: Page) {
    const spill = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(spill, "the page must not scroll sideways").toBeLessThanOrEqual(0);
}

for (const [name, width, height] of sizes) {
    test.describe(name, () => {
        test.use({ viewport: { width, height } });

        test("a visitor sees the steps, the tiers and both ways to sign in", async ({ page }) => {
            await visitor(page, (route) => answer(route, 200, OFFER));
            await page.goto("/appsumo/");
            await expect(page.getByRole("heading", { level: 1, name: "Activate your Talk-Lee deal" })).toBeVisible();
            await expect(page.getByRole("heading", { name: "Tier 2 · Example deal plus" })).toBeVisible();
            await expect(page.getByText("1,200 AI minutes each month")).toBeVisible();
            await expect(page.getByRole("link", { name: "Create an account" })).toHaveAttribute("href", /\/auth\/register\/?\?next=%2Fappsumo%2F$/);
            await fits(page);
            await page.screenshot({ path: test.info().outputPath("visitor.png"), fullPage: true });
            await page.getByRole("link", { name: "Sign in", exact: true }).click();
            await expect(page).toHaveURL(/\/auth\/login\/?\?next=/);
        });

        test("a paused offer hides the way in", async ({ page }) => {
            await visitor(page, (route) => answer(route, 200, { open: false, code_redemption: false, tiers: [] }));
            await page.goto("/appsumo/");
            await expect(page.getByRole("heading", { name: "New activations are paused" })).toBeVisible();
            await expect(page.getByRole("link", { name: "Create an account" })).toHaveCount(0);
            await expect(page.getByRole("heading", { name: "How to activate" })).toHaveCount(0);
            await fits(page);
            await page.screenshot({ path: test.info().outputPath("paused.png"), fullPage: true });
        });

        test("a slow and then failed offer never blocks sign-in", async ({ page }) => {
            let release!: () => void;
            const held = new Promise<void>((resolve) => { release = resolve; });
            await visitor(page, async (route) => { await held; await answer(route, 503, { error: { code: "x", message: "private-detail" } }); });
            await page.goto("/appsumo/");
            await expect(page.getByRole("link", { name: "Create an account" })).toHaveCount(0);
            release();
            await expect(page.getByRole("link", { name: "Create an account" })).toBeVisible();
            await expect(page.getByRole("heading", { name: "How to activate" })).toBeVisible();
            await expect(page.getByText("private-detail")).toHaveCount(0);
            await fits(page);
        });

        test("a buyer links the purchase without a payment and reaches the campaign page", async ({ page }) => {
            let account: unknown = PENDING;
            const claims: unknown[] = [];
            await signInAsE2eUser(page);
            await mockDashboardApi(page);
            await mockApi(page, [
                { path: "/auth/me", body: { ...E2E_USER, role: "tenant_admin" } },
                { path: "/billing/appsumo", body: () => account },
            ]);
            await page.route(/\/api\/v1\/billing\/appsumo\/claim/, async (route) => {
                claims.push(route.request().postDataJSON());
                account = ACTIVE;
                await answer(route, 200, { result: "bound" });
            });
            await page.goto("/appsumo/?result=confirm");
            const activate = page.getByRole("button", { name: "Activate license" });
            await expect(activate).toBeDisabled();
            await fits(page);
            await page.screenshot({ path: test.info().outputPath("confirm.png"), fullPage: true });
            await page.getByRole("checkbox").check();
            await activate.click();
            await expect(page.getByRole("heading", { name: "Your license is active" })).toBeVisible();
            expect(claims).toHaveLength(1);
            await expect(page.getByRole("link", { name: "Create a campaign" })).toHaveAttribute("href", /\/campaigns\/new\/?$/);
            await fits(page);
            await page.screenshot({ path: test.info().outputPath("active.png"), fullPage: true });
        });
    });
}
