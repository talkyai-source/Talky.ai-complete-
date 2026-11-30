import { test, expect } from "@playwright/test";
import { mockApi, mockDashboardApi, mockPageApis, signInAsE2eUser } from "./support/session";

const path = "/campaigns/camp-001";

test.beforeEach(async ({ page }) => {
    await signInAsE2eUser(page);
    await mockDashboardApi(page);
    await mockPageApis(page);
});

test("a customer cannot open partner administration and can return to their dashboard", async ({ page }) => {
    await page.goto("/dashboard/");
    const dashboard = page.getByRole("heading", { level: 1, name: "Dashboard", exact: true });
    await expect(dashboard).toBeVisible();

    await page.goto("/white-label/dashboard/");
    await expect(page.getByRole("heading", { level: 1, name: "403 Unauthorized" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Partner Management" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Create Partner" })).toHaveCount(0);

    await page.getByRole("link", { name: "Go to dashboard" }).click();
    await expect(page).toHaveURL(/\/dashboard\/?$/);
    await expect(dashboard).toBeVisible();
});

test("a customer with no AI minutes cannot start; a later server refusal is shown after confirmation", async ({ page }) => {
    let remaining = 0;
    let starts = 0;
    const refusal = "You're out of AI minutes. You used 100 AI minutes in the current usage period. " +
        "Open Billing to check your balance and available purchase options. " +
        "Included AI minutes renew monthly on an active subscription.";
    await mockApi(page, [{
        path: "/campaigns/minutes/status",
        body: () => ({ allocated: 100, used_minutes: 100 - remaining, remaining_minutes: remaining, unlimited: false, exhausted: remaining === 0 }),
    }]);
    await page.route(url => url.pathname.replace(/\/+$/, "") === "/api/v1" + path + "/start", async route => {
        expect(route.request().method()).toBe("POST");
        starts++;
        await route.fulfill({
            status: 402,
            json: { detail: { error: "out_of_minutes", message: refusal, allocated: 100, used_minutes: 100, remaining_minutes: 0 } },
        });
    });

    await page.goto(path + "/");
    const start = page.getByRole("button", { name: "Start", exact: true });
    await expect(page.getByText("Out of AI minutes", { exact: true })).toBeVisible();
    await expect(start).toBeDisabled();
    expect(starts).toBe(0);

    remaining = 100;
    await page.reload();
    await expect(start).toBeEnabled();
    await start.click();
    const confirm = page.getByRole("dialog", { name: "Start campaign" }).getByRole("button", { name: "Start campaign" });
    await expect(confirm).toBeEnabled();
    await confirm.click();

    await expect(page.getByText(refusal, { exact: true })).toBeVisible();
    expect(starts).toBe(1);
    await expect(page.getByRole("button", { name: "Stop", exact: true })).toHaveCount(0);
});

test("a running campaign reports the account concurrency limit until its next status reports a free slot", async ({ page }) => {
    let atLimit = true;
    const message = "This account is already running the maximum number of simultaneous calls (1 of 1 in use). " +
        "Calls resume as slots free up — or raise 'max concurrent calls' in the calling rules.";
    const running = {
        id: "camp-001", name: "E2E Campaign", status: "running", direction: "outbound",
        system_prompt: "", voice_id: "", max_concurrent_calls: 1, total_leads: 2, calls_completed: 0,
        calls_failed: 0, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
    };
    await mockApi(page, [
        { path, body: { campaign: running } },
        { path: path + "/stats", body: () => ({
            campaign_id: running.id, campaign_status: running.status, total_leads: 2, qualified_leads: 0,
            job_status_counts: { queued: 1 }, call_outcome_counts: {}, goals_achieved: 0,
            blocking_reason: atLimit ? { code: "max_concurrent_calls", message, severity: "warning", stage: "concurrency" } : null,
            activity: null,
        }) },
    ]);

    await page.goto(path + "/");
    const notice = page.getByRole("status").filter({ hasText: message });
    await expect(notice).toContainText("Not dialing: " + message);
    await expect(page.getByRole("button", { name: "Pause", exact: true })).toBeEnabled();
    await expect(page.getByRole("button", { name: "Start", exact: true })).toHaveCount(0);

    atLimit = false;
    const nextStats = page.waitForResponse(response => new URL(response.url()).pathname.replace(/\/+$/, "") === "/api/v1" + path + "/stats");
    await nextStats;
    await expect(notice).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Pause", exact: true })).toBeEnabled();
});
