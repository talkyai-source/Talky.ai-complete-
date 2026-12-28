import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import React, { useState } from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import {
    CallHistoryFormButton,
    CallReviewModal,
    LeadTypeSelect,
} from "@/components/calls/call-history-workflow-controls";
import type { CallHistoryFormData, CallHistoryLeadType } from "@/lib/call-history-workflow";
import { EMPTY_CALL_HISTORY_FORM } from "@/lib/call-history-workflow";
import type { Call } from "@/lib/dashboard-api";
import { createAppQueryClient } from "@/lib/app-query-client";
import { extendedApi } from "@/lib/extended-api";
import { ApiClientError } from "@/lib/http-client";
import { notificationsStore } from "@/lib/notifications";
import { ensureDom } from "@/test-utils/dom";

ensureDom();

// jsdom has no layout engine; the shared Select scrolls its active option into view.
if (!Element.prototype.scrollIntoView) Element.prototype.scrollIntoView = () => {};

const originalGetMyReview = extendedApi.getMyReview;
const originalRateReview = extendedApi.rateReview;

afterEach(() => {
    cleanup();
    extendedApi.getMyReview = originalGetMyReview;
    extendedApi.rateReview = originalRateReview;
});

test("lead dropdown exposes cold, warm, hot, and follow-up color states", async () => {
    function Harness() {
        const [value, setValue] = useState<CallHistoryLeadType>("warm");
        return <LeadTypeSelect value={value} onChange={setValue} callLabel="+15550001111" />;
    }

    render(<Harness />);
    const user = userEvent.setup({ document });
    const trigger = screen.getByRole("combobox", { name: /lead type for/i });

    await user.click(trigger);
    assert.deepEqual(
        screen.getAllByRole("option").map((option) => option.textContent),
        ["Cold", "Warm", "Hot", "Follow-up"],
    );
    await user.click(screen.getByRole("option", { name: "Hot" }));
    await waitFor(() => assert.match(trigger.textContent ?? "", /Hot/));
    assert.match(trigger.className, /emerald/);
});

test("completing the post-call form persists its values and turns its trigger green", async () => {
    function Harness() {
        const [value, setValue] = useState<CallHistoryFormData>({ ...EMPTY_CALL_HISTORY_FORM });
        return <CallHistoryFormButton value={value} onChange={setValue} callLabel="+15550001111" showLabel />;
    }

    render(<Harness />);
    const user = userEvent.setup({ document });

    await user.click(screen.getByRole("button", { name: /open form for/i }));
    await user.type(screen.getByLabelText(/contact or decision maker/i), "Ava");
    await user.type(screen.getByLabelText(/key need or interest/i), "Annual plan pricing");
    await user.type(screen.getByLabelText(/next step/i), "Send a proposal Friday");
    await user.click(screen.getByRole("button", { name: /^complete form$/i }));

    assert.ok(await screen.findByText("Form completed"));
    const completedTrigger = screen.getByRole("button", { name: /completed form for/i });
    assert.match(completedTrigger.className, /emerald/);
});

const POPUP_CALL: Call = {
    id: "call-1", campaign_id: "campaign-1", lead_id: "lead-1", phone_number: "+15550001111", status: "completed", created_at: "2026-09-03T10:00:00.000Z",
};
const READ_FAILED = "Your earlier review could not be loaded.";

test("C1 + C3: in the popup a failed review read shows its line once, with no toast, and the thumbs and their lines are centred", async () => {
    // The app's own query client, so the toast the app would raise is the real one.
    window.localStorage.clear();
    notificationsStore.setIdentity(null);
    notificationsStore.setIdentity({ tenantId: "tenant-a", userId: "user-a" });
    let reads = 0;
    extendedApi.getMyReview = async () => {
        reads += 1;
        throw new ApiClientError({ code: "server_error", message: "Internal Server Error", status: 500, url: "/calls/call-1/review", method: "GET" });
    };
    const qc = createAppQueryClient(() => undefined);
    qc.setDefaultOptions({ queries: { ...qc.getDefaultOptions().queries, retry: false, gcTime: 0 }, mutations: { ...qc.getDefaultOptions().mutations, gcTime: 0 } });
    try {
        render(
            <QueryClientProvider client={qc}>
                <CallReviewModal call={POPUP_CALL} onClose={() => undefined} />
            </QueryClientProvider>,
        );
        await waitFor(() => assert.equal(screen.queryAllByText(READ_FAILED).length, 1));
        await new Promise((resolve) => setTimeout(resolve, 60));
        assert.equal(reads, 1);
        assert.equal(screen.queryAllByText(READ_FAILED).length, 1);
        assert.deepEqual(notificationsStore.getSnapshot().toasts.map((t) => t.title), []);

        const column = screen.getByRole("group", { name: "Rate how the agent handled this call" }).parentElement as HTMLElement;
        assert.equal(column.classList.contains("items-center"), true);
        assert.equal(column.classList.contains("text-center"), true);
        assert.equal(column.classList.contains("items-start"), false);
        assert.equal(column.contains(screen.getByText(READ_FAILED)), true);
        assert.equal(column.contains(screen.getByRole("button", { name: "Try again" })), true);
        assert.equal((column.parentElement as HTMLElement).classList.contains("justify-center"), true);
    } finally {
        cleanup();
        qc.clear();
        notificationsStore.clearAll();
        notificationsStore.setIdentity(null);
        window.localStorage.clear();
    }
});

test("call review opens as a pop-up and saves a thumbs-up through the review API", async () => {
    extendedApi.getMyReview = async () => null;
    let submittedRating = 0;
    extendedApi.rateReview = async (callId, rating) => {
        submittedRating = rating;
        return {
            id: "review-1",
            call_id: callId,
            campaign_id: null,
            user_id: "user-1",
            rating,
            tags: [],
            comment: null,
            prompt_template: null,
            prompt_version: null,
            prompt_hash: null,
            awarded_points: 0,
            created_at: "2026-09-03T10:00:00.000Z",
            updated_at: "2026-09-03T10:00:00.000Z",
        };
    };
    const call: Call = {
        id: "call-1",
        campaign_id: "campaign-1",
        lead_id: "lead-1",
        phone_number: "+15550001111",
        status: "completed",
        created_at: "2026-09-03T10:00:00.000Z",
    };

    const qc = new QueryClient({
        defaultOptions: {
            queries: { retry: false, gcTime: 0 },
            mutations: { retry: false, gcTime: 0 },
        },
    });
    render(
        <QueryClientProvider client={qc}>
            <CallReviewModal call={call} onClose={() => undefined} />
        </QueryClientProvider>,
    );
    const user = userEvent.setup({ document });
    const up = await screen.findByRole("button", { name: /rate this conversation good/i });
    await user.click(up);

    await waitFor(() => assert.equal(submittedRating, 5));
    assert.ok(await screen.findByText("Review saved"));
    cleanup();
    qc.clear();
});

test("closing the post-call form keeps what was typed", async () => {
    const saved: CallHistoryFormData[] = [];
    function Harness({ start }: { start: CallHistoryFormData }) {
        const [value, setValue] = useState<CallHistoryFormData>(start);
        return <CallHistoryFormButton value={value} onChange={(next) => { saved.push(next); setValue(next); }} callLabel="+15550001111" showLabel />;
    }
    const user = userEvent.setup({ document });
    const contact = () => screen.getByLabelText(/contact or decision maker/i) as HTMLInputElement;

    const first = render(<Harness start={{ ...EMPTY_CALL_HISTORY_FORM }} />);
    await user.click(screen.getByRole("button", { name: /open form for/i }));
    await user.type(contact(), "Ava");
    await user.click(screen.getByRole("button", { name: "Close" }));
    assert.deepEqual(saved, [{ ...EMPTY_CALL_HISTORY_FORM, contact: "Ava" }], "an unfinished form is saved as unfinished");
    await user.click(screen.getByRole("button", { name: /open form for/i }));
    assert.equal(contact().value, "Ava");
    first.unmount();

    // A completed form stays complete; the unfinished edit is still there on reopening.
    saved.length = 0;
    render(<Harness start={{ contact: "Ava", interest: "Pricing", nextStep: "Call back", completed: true }} />);
    await user.click(screen.getByRole("button", { name: /completed form for/i }));
    await user.type(contact(), " Reed");
    await user.click(screen.getByRole("button", { name: "Close" }));
    assert.deepEqual(saved, []);
    await user.click(screen.getByRole("button", { name: /completed form for/i }));
    assert.equal(contact().value, "Ava Reed");
});
