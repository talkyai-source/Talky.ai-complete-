/**
 * B-02: the Campaigns list says when a running campaign is held (a plan limit, no
 * minutes, the call limit) and gives the server's reason, as the campaign's own
 * page does.
 */
import assert from "node:assert/strict";
import { afterEach, mock, test } from "node:test";
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";

import { CampaignHoldNote } from "@/components/campaigns/campaign-hold-note";
import { dashboardApi } from "@/lib/dashboard-api";
import { ApiClientError } from "@/lib/http-client";

const clients: QueryClient[] = [];
afterEach(() => { cleanup(); mock.restoreAll(); for (const client of clients.splice(0)) client.clear(); });

const PLAN = "Calling is paused. A workspace admin can review the license and prepaid minutes in Billing.";
const stats = (blocking_reason: unknown, activity: unknown = null) => ({
    campaign_id: "camp-1", campaign_status: "running", total_leads: 10, qualified_leads: 0, job_status_counts: {}, call_outcome_counts: {}, goals_achieved: 0, blocking_reason, activity,
}) as Awaited<ReturnType<typeof dashboardApi.getCampaignStats>>;

function mount(node: React.ReactNode) {
    const client = new QueryClient({ defaultOptions: { queries: { gcTime: 0 } } });
    clients.push(client);
    render(<QueryClientProvider client={client}>{node}</QueryClientProvider>);
    return client;
}
const settled = (client: QueryClient) => waitFor(() => assert.equal(client.isFetching(), 0));

test("a running campaign held by a plan limit shows 'Not dialing' with the server's reason", async () => {
    const read = mock.method(dashboardApi, "getCampaignStats", async () => stats({ code: "plan_limit", message: PLAN, severity: "error", stage: "quota" }));
    mount(<CampaignHoldNote campaignId="camp-1" status="running" />);
    const note = await screen.findByTestId("campaign-hold-note");
    assert.equal(note.textContent, `Not dialing: ${PLAN}`);
    assert.equal(note.getAttribute("title"), `Not dialing: ${PLAN}`);
    assert.equal(read.mock.callCount(), 1);
    assert.deepEqual(read.mock.calls[0].arguments, ["camp-1"]);
});

test("the details window prints the whole sentence", async () => {
    mock.method(dashboardApi, "getCampaignStats", async () => stats({ code: "max_concurrent_calls", message: "All call slots on this tier are in use. Wait for a call to finish.", severity: "info" }));
    mount(<CampaignHoldNote campaignId="camp-1" status="running" full />);
    const reason = await screen.findByTestId("campaign-hold-reason");
    assert.equal(reason.textContent, "Not dialing: All call slots on this tier are in use. Wait for a call to finish.");
    assert.equal(reason.getAttribute("role"), "status");
});

test("a campaign that is dialing, pacing between calls, or in testing mode shows nothing", async () => {
    for (const reason of [null, { code: "call_gap", message: "Waiting between calls." }, { code: "dnc", message: "This number is on the Do-Not-Call list." }, { code: "testing_mode_schedule_bypassed", message: "The schedule is ignored while testing." }]) {
        mock.method(dashboardApi, "getCampaignStats", async () => stats(reason));
        const client = mount(<CampaignHoldNote campaignId="camp-1" status="running" />);
        await settled(client);
        assert.equal(screen.queryByTestId("campaign-hold-note"), null, JSON.stringify(reason));
        cleanup(); mock.restoreAll();
    }
});

test("a campaign that is not running is not read at all", async () => {
    const read = mock.method(dashboardApi, "getCampaignStats", async () => stats({ code: "plan_limit", message: PLAN }));
    for (const status of ["draft", "paused", "stopped", "completed"]) {
        const client = mount(<CampaignHoldNote campaignId="camp-1" status={status} />);
        await settled(client);
        cleanup();
    }
    assert.equal(read.mock.callCount(), 0);
    assert.equal(screen.queryByTestId("campaign-hold-note"), null);
});

test("a failed read shows nothing, is not repeated, and asks for no pop-up", async () => {
    const read = mock.method(dashboardApi, "getCampaignStats", async () => { throw new ApiClientError({ status: 503, code: "server_error", message: "Server error", url: "/campaigns/camp-1/stats", method: "GET" }); });
    const client = mount(<CampaignHoldNote campaignId="camp-1" status="running" />);
    await waitFor(() => assert.equal(client.getQueryCache().getAll()[0]?.state.status, "error"));
    assert.equal(screen.queryByTestId("campaign-hold-note"), null);
    assert.equal(read.mock.callCount(), 1);
    const query = client.getQueryCache().getAll()[0];
    assert.equal((query.meta?.inlineError as (error: unknown) => boolean)(query.state.error), true);
});

const OUT = { code: "out_of_minutes", message: "This account has no AI minutes left.", severity: "error" };
const minutesStatus = (exhausted: boolean) => ({ allocated: 100, used_minutes: exhausted ? 100 : 20, remaining_minutes: exhausted ? 0 : 80, unlimited: false, exhausted });

test("'out of minutes' left over from before a top-up is not shown when the minutes status says there are minutes", async () => {
    mock.method(dashboardApi, "getCampaignStats", async () => stats(OUT));
    const minutes = mock.method(dashboardApi, "getMinutesStatus", async () => minutesStatus(false));
    const client = mount(<CampaignHoldNote campaignId="camp-1" status="running" />);
    await waitFor(() => assert.equal(minutes.mock.callCount(), 1));
    await settled(client);
    assert.equal(screen.queryByTestId("campaign-hold-note"), null);
});

test("'out of minutes' is shown when the minutes status agrees, and the minutes status is read for no other reason", async () => {
    mock.method(dashboardApi, "getCampaignStats", async () => stats(OUT));
    const minutes = mock.method(dashboardApi, "getMinutesStatus", async () => minutesStatus(true));
    mount(<CampaignHoldNote campaignId="camp-1" status="running" />);
    const note = await screen.findByTestId("campaign-hold-note");
    assert.equal(note.textContent, "Not dialing: This account has no AI minutes left.");
    assert.equal(minutes.mock.callCount(), 1);
    cleanup(); mock.restoreAll();
    mock.method(dashboardApi, "getCampaignStats", async () => stats({ code: "plan_limit", message: PLAN, severity: "error" }));
    const unused = mock.method(dashboardApi, "getMinutesStatus", async () => minutesStatus(true));
    mount(<CampaignHoldNote campaignId="camp-1" status="running" />);
    await screen.findByTestId("campaign-hold-note");
    assert.equal(unused.mock.callCount(), 0);
});
