import assert from "node:assert/strict";
import Module from "node:module";
import { afterEach, mock, test } from "node:test";
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { api } from "@/lib/api";
import { ApiClientError } from "@/lib/http-client";
import { campaignsInFlight, endCampaignAction } from "@/lib/campaign-control";
import { dashboardApi, type MinutesStatus } from "@/lib/dashboard-api";

// Two things on the campaign page (same harness as page.start.test.tsx and
// page.permissions.test.tsx):
// 1. A start refused because the AppSumo license ended (403, details.reason
//    "license_revoked") or because the tier is over its agent limit (same 403,
//    reason "deal_agents") shows the license sentence and a "View billing"
//    link. A normal suspended account keeps its present message.
// 2. "Test agent" is hidden when the known permissions lack campaigns:update.
const loader = Module as unknown as { _load: (id: string, ...args: unknown[]) => unknown };
const originalLoad = loader._load;
const nothing = () => null;
const CAMPAIGN_ID = "11111111-2222-3333-4444-555555555555";
const router = { push() {}, replace() {} };
let permissionsQuery: { isSuccess: boolean; data?: { permissions: string[]; role?: string } } = { isSuccess: false };
loader._load = function (id, ...args) {
    if (id === "next/navigation") return { useParams: () => ({ id: CAMPAIGN_ID }), useRouter: () => router, useSearchParams: () => new URLSearchParams() };
    if (id.includes("components/layout/dashboard-layout")) return { DashboardLayout: ({ children }: { children: React.ReactNode }) => <>{children}</> };
    if (id.includes("components/campaigns/smart-csv-import")) return { SmartCsvImport: nothing };
    if (id.includes("components/campaigns/contact-lists")) return { ContactLists: nothing, ActiveContactsSummary: nothing };
    if (id.includes("components/campaigns/script-card")) return { ScriptCard: nothing };
    if (id.includes("components/campaigns/live-calls-panel")) return { LiveCallsPanel: nothing };
    if (id.includes("components/campaigns/call-issues-panel")) return { CallIssuesPanel: nothing };
    if (id.includes("components/campaigns/knowledge-panel")) return { KnowledgePanel: nothing };
    // The real button opens a browser call; here only whether the page offers it matters.
    if (id.includes("components/campaigns/test-agent-button")) return { TestAgentButton: () => <button type="button">Test agent</button> };
    if (id.includes("components/calls/lead-details-panel")) return { ContactCapturedDetails: nothing };
    if (id.includes("lib/queries/inbound-queries")) return { useEffectivePermissions: () => permissionsQuery };
    return originalLoad.call(this, id, ...args);
};
let Page: React.ComponentType;
try {
    // eslint-disable-next-line @typescript-eslint/no-require-imports -- synchronous scoped boundary stubs above
    Page = require("./page").default;
} finally {
    loader._load = originalLoad;
}

const SLOW = 15_000;
const clients: QueryClient[] = [];
afterEach(() => {
    cleanup();
    mock.restoreAll();
    permissionsQuery = { isSuccess: false };
    clients.splice(0).forEach((client) => client.clear());
    for (const kind of ["starting", "stopping", "pausing"] as const) {
        for (const id of Array.from(campaignsInFlight()[kind])) endCampaignAction(kind, id);
    }
});

const HOLD = "This account is on hold, so campaigns cannot start. Contact support.";
const REVOKED = "Calling is paused. A workspace admin can review the license and prepaid minutes in Billing.";
const NO_AGENT_SLOTS = "This tier has no free agent slots. Pause a running or scheduled campaign first.";
const plenty: MinutesStatus = { allocated: 100, used_minutes: 10, remaining_minutes: 90, unlimited: false, exhausted: false };
const base = {
    id: CAMPAIGN_ID, name: "Spring push", direction: "outbound" as const, system_prompt: "", voice_id: "v",
    max_concurrent_calls: 1, total_leads: 0, calls_completed: 0, calls_failed: 0, created_at: "2026-01-01T00:00:00Z",
};

function wire(status: string, start?: () => Promise<{ message: string; jobs_enqueued: number }>) {
    const state = { starts: 0 };
    mock.method(api, "request", async () => ({ ready: true }));
    mock.method(api, "getCampaignKnowledge", async (id: string) => ({ campaign_id: id, knowledge_mode: "none", sources: [], tree: [] }));
    mock.method(dashboardApi, "getCampaign", async () => ({ campaign: { ...base, status } }));
    mock.method(dashboardApi, "getCampaignStats", async () => ({ total_leads: 7, goals_achieved: 0, job_status_counts: {}, call_outcome_counts: {} }));
    mock.method(dashboardApi, "getMinutesStatus", async () => plenty);
    mock.method(dashboardApi, "listContacts", async () => ({ items: [], total: 0 }));
    mock.method(dashboardApi, "startCampaign", async () => { state.starts++; return start ? start() : { message: "ok", jobs_enqueued: 0 }; });
    return state;
}

async function mount() {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    clients.push(client);
    render(<QueryClientProvider client={client}><Page /></QueryClientProvider>);
    await waitFor(() => assert.equal(screen.queryByTestId("campaign-status") !== null, true), { timeout: SLOW });
}

async function pressStartAndConfirm() {
    await waitFor(() => assert.equal((screen.queryByRole("button", { name: "Start" }) as HTMLButtonElement | null)?.disabled, false), { timeout: SLOW });
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    const dialog = within(await screen.findByRole("dialog", { name: "Start campaign" }, { timeout: SLOW }));
    await waitFor(() => assert.equal((dialog.getByRole("button", { name: "Start campaign" }) as HTMLButtonElement).disabled, false), { timeout: SLOW });
    fireEvent.click(dialog.getByRole("button", { name: "Start campaign" }));
}

function refused(status: number, code: string, message: string, details?: unknown) {
    return new ApiClientError({ status, code, message, details, url: `/campaigns/${CAMPAIGN_ID}/start`, method: "POST" });
}

/** The refusal box of the page: its sentences and its links. */
async function refusalBox(text: string) {
    await waitFor(() => assert.equal(screen.queryByText(text) !== null, true), { timeout: SLOW });
    const box = screen.getByText(text).closest('[role="alert"]') as HTMLElement;
    return {
        paragraphs: Array.from(box.querySelectorAll("p")).map((p) => p.textContent),
        // The page address is /billing/; the test DOM has no trailing-slash setting, so the slash is dropped here.
        links: Array.from(box.querySelectorAll("a")).map((a) => `${a.textContent} -> ${a.getAttribute("href")?.replace(/\/$/, "")}`),
    };
}

for (const [reason, sentence] of [["license_revoked", REVOKED], ["deal_agents", NO_AGENT_SLOTS]] as const) {
    test(`a start refused with 403 and reason ${reason}: the license sentence with a View billing link under it`, async () => {
        const state = wire("draft", async () => { throw refused(403, "tenant_suspended", HOLD, { reason }); });
        await mount();
        await pressStartAndConfirm();
        const box = await refusalBox(sentence);
        assert.deepEqual(box.paragraphs, [sentence, "View billing"]);
        assert.deepEqual(box.links, ["View billing -> /billing"]);
        assert.equal(screen.queryByText(HOLD) === null, true, "the general on-hold sentence is not shown for this reason");
        assert.equal(state.starts, 1);
        assert.equal(screen.getByTestId("campaign-status").textContent, "Draft");
    });
}

for (const [name, error, shown] of [
    ["a normal suspended account (403, no reason)", () => refused(403, "tenant_suspended", HOLD), HOLD],
    ["403 with another reason", () => refused(403, "tenant_suspended", HOLD, { reason: "metering_unavailable" }), HOLD],
    ["409 deal_agents at the limit", () => refused(409, "deal_agents", NO_AGENT_SLOTS), NO_AGENT_SLOTS],
    ["402 out of minutes", () => refused(402, "out_of_minutes", "Payment Required", { message: "You have used all 100 AI minutes." }), "You have used all 100 AI minutes."],
] as Array<[string, () => Error, string]>) {
    test(`unchanged: ${name} shows its present message and no link`, async () => {
        wire("draft", async () => { throw error(); });
        await mount();
        await pressStartAndConfirm();
        const box = await refusalBox(shown);
        assert.deepEqual(box.paragraphs, [shown]);
        assert.deepEqual(box.links, []);
    });
}

test("after a license refusal, the out-of-minutes message of a later press carries no link", async () => {
    let refuse = true;
    wire("draft", async () => { if (refuse) throw refused(403, "tenant_suspended", HOLD, { reason: "license_revoked" }); throw refused(402, "out_of_minutes", "Payment Required", { message: "You have used all 100 AI minutes." }); });
    await mount();
    await pressStartAndConfirm();
    await refusalBox(REVOKED);
    refuse = false;
    await pressStartAndConfirm();
    const box = await refusalBox("You have used all 100 AI minutes.");
    assert.deepEqual(box.links, []);
});

const testAgent = () => screen.queryByRole("button", { name: "Test agent" });

for (const [role, permissions] of [
    ["read-only", ["campaigns:read", "inbound:read", "calls:read", "recordings:read", "analytics:read", "analytics:export", "tenants:read", "connectors:read"]],
    ["agent", ["campaigns:read", "inbound:read", "calls:create", "calls:read", "recordings:read", "analytics:read", "tenants:read"]],
    ["billing user", ["billing:read", "billing:update", "analytics:read", "analytics:export", "tenants:read"]],
] as Array<[string, string[]]>) {
    test(`Test agent is not offered to the ${role} role (no campaigns:update)`, async () => {
        permissionsQuery = { isSuccess: true, data: { permissions } };
        wire("paused");
        await mount();
        // Compared as true/false: a failed comparison of a page element with null prints the whole element.
        assert.equal(testAgent() === null, true, "Test agent is offered");
        assert.equal(screen.queryByRole("button", { name: /Add contact/ }) === null, true, "Add contact is offered");
    });
}

for (const [role, permissions] of [
    ["user", ["campaigns:create", "campaigns:read", "campaigns:update", "campaigns:delete"]],
    ["campaign manager", ["campaigns:create", "campaigns:read", "campaigns:update", "campaigns:delete", "campaigns:admin"]],
] as Array<[string, string[]]>) {
    test(`Test agent and Add contact are offered to the ${role} role (campaigns:update)`, async () => {
        permissionsQuery = { isSuccess: true, data: { permissions } };
        wire("paused");
        await mount();
        assert.equal(testAgent() !== null, true, "Test agent is missing");
        assert.equal(screen.queryByRole("button", { name: /Add contact/ }) !== null, true, "Add contact is missing");
    });
}

test("while the permissions are unknown, Test agent stays, like the page's other actions", async () => {
    permissionsQuery = { isSuccess: false };
    wire("paused");
    await mount();
    assert.equal(testAgent() !== null, true, "Test agent is missing");
    assert.equal(screen.queryByRole("button", { name: "Resume" }) !== null, true, "Resume is missing");
});
