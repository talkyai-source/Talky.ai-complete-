import assert from "node:assert/strict";
import { afterEach, beforeEach, mock, test } from "node:test";
import React from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";

import { QuickReviewButtons } from "@/components/calls/quick-review-buttons";
import { sharedHttpClient } from "@/lib/api";
import { createAppQueryClient } from "@/lib/app-query-client";
import type { ConversationReview } from "@/lib/extended-api";
import { ApiClientError, type HttpRequestOptions } from "@/lib/http-client";
import { notificationsStore } from "@/lib/notifications";

/*
 * A tab that loaded "no review yet" must not erase tags and a comment the same
 * user wrote elsewhere since. The thumb updates only the rating.
 */

const CALL_ID = "call-1";
const SENTENCE = "Your earlier review could not be loaded.";

const review = (over: Partial<ConversationReview> = {}): ConversationReview => ({
    id: "review-1", call_id: CALL_ID, campaign_id: null, user_id: "user-a", rating: 5, tags: [], comment: null,
    prompt_template: null, prompt_version: null, prompt_hash: null, awarded_points: 0,
    created_at: "2026-11-30T10:00:00.000Z", updated_at: "2026-11-30T10:00:00.000Z", ...over,
});
const failure = (status: number, code: string, message: string) =>
    new ApiClientError({ code, message, status, url: `/calls/${CALL_ID}/review`, method: "GET" });
const notFound = () => failure(404, "not_found", "Not Found");

type Body = { rating: number };
let reads = 0;
let saves: Body[] = [];
let storedReview: ConversationReview | null;
let answerRead: () => ConversationReview | null = () => null;
let qc: QueryClient;

beforeEach(() => {
    reads = 0;
    saves = [];
    storedReview = null;
    answerRead = () => {
        if (!storedReview) throw notFound();
        return storedReview;
    };
    window.localStorage.clear();
    notificationsStore.setIdentity(null);
    notificationsStore.setIdentity({ tenantId: "tenant-a", userId: "user-a" });
    mock.method(sharedHttpClient(), "request", async (options: HttpRequestOptions) => {
        assert.equal(options.path, `/calls/${CALL_ID}/review`);
        if (options.method === "GET") {
            reads += 1;
            return answerRead();
        }
        assert.equal(options.method, "PATCH");
        const body = options.body as Body;
        saves.push(body);
        storedReview = { ...(storedReview ?? review()), ...body };
        return storedReview;
    });
    qc = createAppQueryClient(() => undefined);
    qc.setDefaultOptions({
        queries: { ...qc.getDefaultOptions().queries, retry: false, gcTime: 0 },
        mutations: { ...qc.getDefaultOptions().mutations, gcTime: 0 },
    });
});

afterEach(() => {
    cleanup();
    qc.clear();
    mock.restoreAll();
    notificationsStore.clearAll();
    notificationsStore.setIdentity(null);
    window.localStorage.clear();
});

const show = () => render(<QueryClientProvider client={qc}><QuickReviewButtons callId={CALL_ID} /></QueryClientProvider>);
const thumbs = () => screen.getAllByRole("button", { name: /conversation (good|poor)|^Rated (good|poor)/ }) as HTMLButtonElement[];

test("stale tab: the first read said no review, the server now holds tags and a comment: the thumb keeps them", async () => {
    show();
    await waitFor(() => assert.equal(reads, 1));
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));

    // Another tab wrote tags and a comment meanwhile.
    storedReview = review({ rating: 3, tags: ["wrong_info", "too_pushy"], comment: "Kept pitching after two refusals." });
    fireEvent.click(thumbs()[0]);
    await waitFor(() => assert.equal(saves.length, 1));
    assert.deepEqual(saves, [{ rating: 5 }]);
    assert.deepEqual(storedReview?.tags, ["wrong_info", "too_pushy"]);
    assert.equal(storedReview?.comment, "Kept pitching after two refusals.");
});

test("fresh read fails on click: nothing is saved, the could-not-be-loaded state and Try again show", async () => {
    show();
    await waitFor(() => assert.equal(reads, 1));
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));

    answerRead = () => { throw failure(500, "server_error", "Internal Server Error"); };
    fireEvent.click(thumbs()[1]);
    await waitFor(() => assert.equal(screen.queryAllByText(SENTENCE).length, 1));
    assert.deepEqual(saves, []);
    assert.equal(screen.queryAllByRole("button", { name: "Try again" }).length, 1);
    // The sentence is the only alert: the failed read is not reported a second time.
    assert.equal(screen.getAllByRole("alert").length, 1);
});

test("one click on a call with no previous review sends only the rating once", async () => {
    show();
    await waitFor(() => assert.equal(reads, 1));
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));

    fireEvent.click(thumbs()[1]);
    await waitFor(() => assert.equal(saves.length, 1));
    assert.deepEqual(saves[0], { rating: 2 });
    await new Promise((resolve) => setTimeout(resolve, 60));
    assert.equal(saves.length, 1);
});
