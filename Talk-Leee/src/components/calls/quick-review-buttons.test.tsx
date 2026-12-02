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
 * The thumbs beside a recording and in the Call review popup, on the app's own
 * query client (createAppQueryClient), so the toast the app raises for a failed
 * request is the real one. Requests are answered at the shared HTTP client:
 * getMyReview and submitReview run as they do in the app.
 */

const CALL_ID = "call-1";
const SENTENCE = "Your earlier review could not be loaded.";

const review = (over: Partial<ConversationReview> = {}): ConversationReview => ({
    id: "review-1", call_id: CALL_ID, campaign_id: null, user_id: "user-a", rating: 5, tags: [], comment: null,
    prompt_template: null, prompt_version: null, prompt_hash: null, awarded_points: 0,
    created_at: "2026-11-30T10:00:00.000Z", updated_at: "2026-11-30T10:00:00.000Z", ...over,
});
const failure = (status: number, code: string, message: string, method: "GET" | "PUT") =>
    new ApiClientError({ code, message, status, url: `/calls/${CALL_ID}/review`, method });

type Body = { rating: number; tags: string[]; comment: string | null };
let reads = 0;
let saves: Body[] = [];
let answerRead: () => ConversationReview | null = () => null;
let answerSave: (body: Body) => ConversationReview = (body) => review(body);
let signedOut = 0;
let qc: QueryClient;

beforeEach(() => {
    reads = 0;
    saves = [];
    signedOut = 0;
    answerRead = () => null;
    answerSave = (body) => review(body);
    window.localStorage.clear();
    notificationsStore.setIdentity(null);
    notificationsStore.setIdentity({ tenantId: "tenant-a", userId: "user-a" });
    mock.method(sharedHttpClient(), "request", async (options: HttpRequestOptions) => {
        assert.equal(options.path, `/calls/${CALL_ID}/review`);
        if (options.method === "GET") {
            reads += 1;
            return answerRead();
        }
        assert.equal(options.method, "PUT");
        const body = options.body as Body;
        saves.push(body);
        return answerSave(body);
    });
    qc = createAppQueryClient(() => { signedOut += 1; });
    // The app repeats a failed read twice (1 s, then 2 s apart). One attempt here; nothing else is changed.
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
const toasts = () => notificationsStore.getSnapshot().toasts.map((t) => `${t.title}: ${t.message}`);
const pause = (ms = 60) => new Promise((resolve) => setTimeout(resolve, ms));
const serverDown = () => { throw failure(500, "server_error", "Internal Server Error", "GET"); };

async function shownWithFailedRead() {
    answerRead = serverDown;
    show();
    await waitFor(() => assert.equal(reads, 1));
    await waitFor(() => assert.equal(screen.queryAllByText(SENTENCE).length, 1));
}

// ───────────────────────── Fix 2: the read of the earlier review fails ─────────────────────────

test("read failed: both thumbs are disabled", async () => {
    await shownWithFailedRead();
    assert.equal(thumbs().length, 2);
    assert.deepEqual(thumbs().map((button) => button.disabled), [true, true]);
});

test("read failed: the sentence and Try again show", async () => {
    await shownWithFailedRead();
    assert.equal(screen.getByRole("alert").textContent, SENTENCE);
    const again = screen.getByRole("button", { name: "Try again" }) as HTMLButtonElement;
    assert.equal(again.textContent, "Try again");
    assert.equal(again.disabled, false);
});

test("read failed: pressing a thumb sends nothing", async () => {
    await shownWithFailedRead();
    for (const button of thumbs()) fireEvent.click(button);
    await pause();
    assert.deepEqual(saves, []);
});

test("read failed: Try again reads again", async () => {
    await shownWithFailedRead();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => assert.equal(reads, 2));
    // Still failing: the sentence is back, the thumbs stay disabled and nothing was saved.
    await waitFor(() => assert.equal(screen.queryAllByText(SENTENCE).length, 1));
    assert.deepEqual(thumbs().map((button) => button.disabled), [true, true]);
    assert.deepEqual(saves, []);
});

test("read failed: after Try again succeeds, a thumb saves with the earlier tags and comment kept", async () => {
    await shownWithFailedRead();
    answerRead = () => review({ rating: 2, tags: ["wrong_info", "too_pushy"], comment: "Kept pitching after two refusals." });
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => assert.equal(reads, 2));
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));
    assert.equal(screen.queryAllByText(SENTENCE).length, 0);
    assert.equal(screen.queryAllByRole("button", { name: "Try again" }).length, 0);
    // The earlier thumbs-down shows as pressed, as today.
    assert.deepEqual(thumbs().map((button) => button.getAttribute("aria-pressed")), ["false", "true"]);

    fireEvent.click(thumbs()[0]);
    await waitFor(() => assert.equal(saves.length, 1));
    assert.deepEqual(saves[0], { rating: 5, tags: ["wrong_info", "too_pushy"], comment: "Kept pitching after two refusals." });
});

// ───────────────────────── C1: a failed review read is shown once ─────────────────────────

test("C1: read failed: the line shows and no toast is raised", async () => {
    await shownWithFailedRead();
    await pause();
    assert.equal(screen.queryAllByText(SENTENCE).length, 1);
    assert.deepEqual(toasts(), []);
    assert.equal(signedOut, 0);
});

test("C1: the fresh read before a thumb save fails: the line shows, no toast is raised and nothing is saved", async () => {
    show();
    await waitFor(() => assert.equal(reads, 1));
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));
    answerRead = serverDown;
    fireEvent.click(thumbs()[0]);
    await waitFor(() => assert.equal(reads, 2));
    await waitFor(() => assert.equal(screen.queryAllByText(SENTENCE).length, 1));
    await pause();
    assert.deepEqual(toasts(), []);
    assert.deepEqual(saves, []);
    assert.equal(screen.getAllByRole("alert").length, 1);
});

test("C1: read failed with 401: the app's session-ended handling still runs (its toast and its sign-out)", async () => {
    answerRead = () => { throw failure(401, "unauthorized", "Not authenticated", "GET"); };
    show();
    await waitFor(() => assert.equal(reads, 1));
    await waitFor(() => assert.deepEqual(toasts(), ["Session expired: Please log in again."]));
    assert.equal(signedOut, 1);
    assert.equal(screen.queryAllByText(SENTENCE).length, 1);
});

test("C1: the fresh read before a thumb save fails with 401: the session-ended handling runs once and nothing is saved", async () => {
    show();
    await waitFor(() => assert.equal(reads, 1));
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));
    answerRead = () => { throw failure(401, "unauthorized", "Not authenticated", "GET"); };
    fireEvent.click(thumbs()[0]);
    await waitFor(() => assert.equal(reads, 2));
    await waitFor(() => assert.deepEqual(toasts(), ["Session expired: Please log in again."]));
    await pause();
    assert.deepEqual(toasts(), ["Session expired: Please log in again."]);
    assert.equal(signedOut, 1);
    assert.deepEqual(saves, []);
});

// ───────────────────────── C3: Recordings keeps the thumbs on the left ─────────────────────────

test("C3: without the popup's setting the thumbs column is left-aligned; with it the column and its lines are centred", async () => {
    await shownWithFailedRead();
    const column = () => screen.getByRole("group", { name: "Rate how the agent handled this call" }).parentElement as HTMLElement;
    assert.equal(column().classList.contains("items-start"), true);
    assert.equal(column().classList.contains("items-center"), false);
    assert.equal(column().classList.contains("text-center"), false);
    cleanup();
    render(<QueryClientProvider client={qc}><QuickReviewButtons callId={CALL_ID} centered /></QueryClientProvider>);
    await waitFor(() => assert.equal(screen.queryAllByText(SENTENCE).length, 1));
    assert.equal(column().classList.contains("items-center"), true);
    assert.equal(column().classList.contains("text-center"), true);
    assert.equal(column().classList.contains("items-start"), false);
    // The line and Try again are inside that centred column.
    assert.equal(column().contains(screen.getByText(SENTENCE)), true);
    assert.equal(column().contains(screen.getByRole("button", { name: "Try again" })), true);
});

// ───────────────────────── Fix 2: a 404 is "no earlier review", as today ─────────────────────────

test("404 on the read: the thumbs are enabled, and a save sends tags [] and comment null", async () => {
    answerRead = () => { throw failure(404, "not_found", "Not Found", "GET"); };
    show();
    await waitFor(() => assert.equal(reads, 1));
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));
    assert.equal(screen.queryAllByText(SENTENCE).length, 0);
    assert.equal(screen.queryAllByRole("button", { name: "Try again" }).length, 0);
    assert.deepEqual(toasts(), []);

    fireEvent.click(thumbs()[1]);
    await waitFor(() => assert.equal(saves.length, 1));
    assert.deepEqual(saves[0], { rating: 2, tags: [], comment: null });
});

// ───────────────────────── Fix 3: a failed save is shown once ─────────────────────────

test("save failed: the line under the thumbs shows and no toast is raised", async () => {
    answerSave = () => { throw failure(500, "server_error", "The review could not be saved.", "PUT"); };
    show();
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));
    fireEvent.click(thumbs()[0]);
    await waitFor(() => assert.equal(saves.length, 1));
    await waitFor(() => assert.equal(screen.queryAllByRole("alert").length, 1));
    // The line's text is the failure's own message, as before.
    assert.equal(screen.getByRole("alert").textContent, "The review could not be saved.");
    await pause();
    assert.deepEqual(toasts(), []);
    assert.equal(signedOut, 0);
});

test("save failed with 401: the app's session-ended handling still runs (its toast and its sign-out)", async () => {
    answerSave = () => { throw failure(401, "unauthorized", "Not authenticated", "PUT"); };
    show();
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));
    fireEvent.click(thumbs()[0]);
    await waitFor(() => assert.equal(saves.length, 1));
    await waitFor(() => assert.deepEqual(toasts(), ["Session expired: Please log in again."]));
    assert.equal(signedOut, 1);
    // The line under the thumbs shows too, as it did before.
    assert.equal(screen.getByRole("alert").textContent, "Not authenticated");
});
