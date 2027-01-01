/**
 * T2-11: a running campaign is read again every 7 seconds. When that read
 * fails, the last figures stay on screen, so the page says so with its own
 * sentence ("Could not refresh this campaign: …") and Retry. Before, the old
 * figures stayed with nothing said. The next good read takes the notice away.
 * Same boundary stubs as page.states.test.tsx.
 */
import assert from "node:assert/strict";
import Module from "node:module";
import { afterEach, mock, test } from "node:test";
import React from "react";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";

import { dashboardApi } from "@/lib/dashboard-api";

const loader = Module as unknown as { _load: (id: string, ...args: unknown[]) => unknown };
const originalLoad = loader._load;
const nothing = () => null;
const router = { push() {}, replace() {} };
loader._load = function (id, ...args) {
    if (id === "next/navigation") return { useParams: () => ({ id: "camp-1" }), useRouter: () => router, useSearchParams: () => new URLSearchParams() };
    if (id.includes("components/layout/dashboard-layout")) return { DashboardLayout: ({ children }: { children: React.ReactNode }) => <>{children}</> };
    if (id.includes("components/campaigns/smart-csv-import")) return { SmartCsvImport: nothing };
    if (id.includes("components/campaigns/contact-lists")) return { ContactLists: nothing, ActiveContactsSummary: nothing };
    if (id.includes("components/campaigns/script-card")) return { ScriptCard: nothing };
    if (id.includes("components/campaigns/live-calls-panel")) return { LiveCallsPanel: nothing };
    if (id.includes("components/campaigns/call-issues-panel")) return { CallIssuesPanel: nothing };
    if (id.includes("components/campaigns/knowledge-panel")) return { KnowledgePanel: nothing };
    if (id.includes("components/campaigns/test-agent-button")) return { TestAgentButton: nothing };
    if (id.includes("components/campaigns/campaign-readiness")) return {
        CampaignReadinessNotice: nothing,
        useCampaignReadiness: () => ({ ready: true, checking: false, reason: "", error: false, retry: async () => [] }),
    };
    if (id.includes("components/calls/lead-details-panel")) return { ContactCapturedDetails: nothing };
    if (id.includes("lib/queries/inbound-queries")) return { useEffectivePermissions: () => ({ isSuccess: false, data: undefined }) };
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
afterEach(() => { cleanup(); mock.restoreAll(); });

const campaign = {
    id: "camp-1", name: "Spring push", status: "running", direction: "outbound" as const,
    system_prompt: "", voice_id: "v", max_concurrent_calls: 1, total_leads: 1,
    calls_completed: 0, calls_failed: 0, created_at: "2026-01-01T00:00:00Z",
};
const stats = { total_leads: 1, goals_achieved: 0, job_status_counts: {}, call_outcome_counts: {} };

/** The page's 7-second timer, run by hand. */
function captureRereads() {
    const live = new Map<number, () => void | Promise<void>>();
    let next = 9000;
    const realSet = window.setInterval.bind(window);
    const realClear = window.clearInterval.bind(window);
    mock.method(window, "setInterval", ((handler: () => void, delay?: number, ...rest: unknown[]) => {
        if (delay !== 7000) return realSet(handler, delay, ...rest);
        live.set(++next, handler);
        return next;
    }) as typeof window.setInterval);
    mock.method(window, "clearInterval", ((id?: number) => {
        if (id !== undefined && live.has(id)) { live.delete(id); return; }
        realClear(id);
    }) as typeof window.clearInterval);
    return {
        running: () => live.size,
        tick: async () => { await act(async () => { for (const handler of Array.from(live.values())) await handler(); }); },
    };
}

const notice = () => screen.queryByText(/^Could not refresh this campaign:/);

async function mount(fail: { stats: boolean; campaign: boolean }) {
    const rereads = captureRereads();
    mock.method(dashboardApi, "getMinutesStatus", async () => { throw new Error("quota"); });
    mock.method(dashboardApi, "listContacts", async () => ({ items: [], total: 0 }));
    mock.method(dashboardApi, "getCampaignStats", async () => { if (fail.stats) throw new Error("Statistics are unavailable"); return stats; });
    mock.method(dashboardApi, "getCampaign", async () => { if (fail.campaign) throw new Error("Campaign service is unavailable"); return { campaign }; });
    render(<Page />);
    await screen.findByRole("heading", { name: "Spring push" }, { timeout: SLOW });
    await waitFor(() => assert.equal(rereads.running(), 1), { timeout: SLOW });
    return rereads;
}

test("a refresh whose statistics read fails says the campaign could not be refreshed, and the next good refresh clears it", async () => {
    const fail = { stats: false, campaign: false };
    const rereads = await mount(fail);
    assert.equal(notice(), null);
    fail.stats = true;
    await rereads.tick();
    await waitFor(() => assert.equal(notice() !== null, true), { timeout: SLOW });
    assert.equal(notice()!.closest('[role="alert"]') !== null, true);
    assert.equal(screen.queryByRole("button", { name: "Retry" }) !== null, true);
    // The campaign itself stays on screen.
    assert.equal(screen.queryByRole("heading", { name: "Spring push" }) !== null, true);
    fail.stats = false;
    await rereads.tick();
    await waitFor(() => assert.equal(notice(), null), { timeout: SLOW });
});

test("a refresh whose campaign read fails says the same", async () => {
    const fail = { stats: false, campaign: false };
    const rereads = await mount(fail);
    fail.campaign = true;
    await rereads.tick();
    await waitFor(() => assert.equal(notice() !== null, true), { timeout: SLOW });
    assert.equal(screen.queryByRole("heading", { name: "Spring push" }) !== null, true);
    fail.campaign = false;
    await rereads.tick();
    await waitFor(() => assert.equal(notice(), null), { timeout: SLOW });
});
