import assert from "node:assert/strict";
import { afterEach, mock, test } from "node:test";
import { ApiClientError } from "@/lib/http-client";
import { campaignStartErrorMessage, campaignStartRefusal, dashboardApi } from "@/lib/dashboard-api";
import { campaignsInFlight, endCampaignAction, runCampaignStarts, startOutcomeNotice } from "@/lib/campaign-control";

// A start refused because the AppSumo license ended answers 403 with
// details.reason "license_revoked" and a general "account on hold" sentence
// (backend/app/api/v1/endpoints/campaigns.py, admission.py). For that reason,
// and for "deal_agents" on the same 403, the pages show the license sentence of
// backend/app/domain/services/appsumo/messages.py and a link to Billing.
// Every other refusal keeps the message it had.
const HOLD = "This account is on hold, so campaigns cannot start. Contact support.";
const REVOKED = "Calling is paused. A workspace admin can review the license and prepaid minutes in Billing.";
const NO_AGENT_SLOTS = "This tier has no free agent slots. Pause a running or scheduled campaign first.";

function refused(status: number, code: string, message: string, details?: unknown) {
    return new ApiClientError({ status, code, message, details, url: "/campaigns/camp-1/start", method: "POST" });
}

afterEach(() => {
    mock.restoreAll();
    for (const id of Array.from(campaignsInFlight().starting)) endCampaignAction("starting", id);
});

test("403 with reason license_revoked: the license sentence and a Billing link", () => {
    assert.deepEqual(campaignStartRefusal(refused(403, "tenant_suspended", HOLD, { reason: "license_revoked" })), { message: REVOKED, billingLink: true });
});

test("403 with reason deal_agents: the agent-slot sentence and a Billing link", () => {
    assert.deepEqual(campaignStartRefusal(refused(403, "tenant_suspended", HOLD, { reason: "deal_agents" })), { message: NO_AGENT_SLOTS, billingLink: true });
});

for (const [name, error, message] of [
    ["a normal suspended account (403, no reason)", refused(403, "tenant_suspended", HOLD), HOLD],
    ["a normal suspended account (403, empty details)", refused(403, "tenant_suspended", HOLD, {}), HOLD],
    ["403 with another reason (metering_unavailable)", refused(403, "tenant_suspended", HOLD, { reason: "metering_unavailable" }), HOLD],
    ["403 with an inherited property name as reason", refused(403, "tenant_suspended", HOLD, { reason: "toString" }), HOLD],
    ["409 deal_agents at the limit", refused(409, "deal_agents", NO_AGENT_SLOTS), NO_AGENT_SLOTS],
    ["409 with reason license_revoked (not the 403)", refused(409, "conflict", "Conflict text", { reason: "license_revoked" }), "Conflict text"],
    ["402 out of minutes with its own sentence", refused(402, "out_of_minutes", "Payment Required", { message: "You have used all 100 AI minutes." }), "You have used all 100 AI minutes."],
    ["403 permission refusal", refused(403, "forbidden", "You do not have permission to do this."), "You do not have permission to do this."],
    ["503", refused(503, "service_unavailable", "Service temporarily unavailable."), "Service temporarily unavailable."],
    ["a plain error with a reason on it", Object.assign(new Error("Network down"), { details: { reason: "license_revoked" } }), "Network down"],
    ["nothing usable", null, "Failed to start campaign"],
] as Array<[string, unknown, string]>) {
    test(`unchanged: ${name}`, () => {
        assert.deepEqual(campaignStartRefusal(error), { message, billingLink: false });
        assert.equal(campaignStartErrorMessage(error), message);
    });
}

test("the Campaigns list notice: the license sentence in the campaign's line, and the Billing link flag", async () => {
    mock.method(dashboardApi, "startCampaign", async () => { throw refused(403, "tenant_suspended", HOLD, { reason: "license_revoked" }); });
    const outcome = await runCampaignStarts([{ id: "camp-1", name: "Spring push" }], {} as never);
    assert.deepEqual(outcome.notStarted, [{ id: "camp-1", name: "Spring push", reason: REVOKED, billingLink: true }]);
    assert.deepEqual(startOutcomeNotice(outcome), { kind: "error", lines: [`Spring push: not started — ${REVOKED}`], billingLink: true });
});

test("the Campaigns list notice for a normal suspended account is what it was: no link flag", async () => {
    mock.method(dashboardApi, "startCampaign", async () => { throw refused(403, "tenant_suspended", HOLD); });
    const outcome = await runCampaignStarts([{ id: "camp-1", name: "Spring push" }], {} as never);
    assert.deepEqual(outcome.notStarted, [{ id: "camp-1", name: "Spring push", reason: HOLD }]);
    assert.deepEqual(startOutcomeNotice(outcome), { kind: "error", lines: [`Spring push: not started — ${HOLD}`] });
});

test("several campaigns: one license refusal among other results still carries the link", async () => {
    mock.method(dashboardApi, "startCampaign", async (id: string) => {
        if (id === "camp-2") throw refused(403, "tenant_suspended", HOLD, { reason: "deal_agents" });
        return { message: "ok", jobs_enqueued: 3 };
    });
    const outcome = await runCampaignStarts([{ id: "camp-1", name: "Alpha" }, { id: "camp-2", name: "Bravo" }], {} as never);
    const notice = startOutcomeNotice(outcome);
    assert.equal(notice?.kind, "warning");
    assert.equal(notice?.billingLink, true);
    assert.deepEqual(notice?.lines, ["3 contacts queued for calling.", `Bravo: not started — ${NO_AGENT_SLOTS}`]);
});
