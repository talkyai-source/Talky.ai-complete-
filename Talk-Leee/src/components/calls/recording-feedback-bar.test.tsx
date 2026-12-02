import assert from "node:assert/strict";
import { afterEach, beforeEach, mock, test } from "node:test";
import React from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";

import { RecordingFeedbackBar } from "@/components/calls/recording-feedback-bar";
import { sharedHttpClient } from "@/lib/api";
import { createAppQueryClient } from "@/lib/app-query-client";
import type { ConversationReview } from "@/lib/extended-api";
import { ApiClientError, type HttpRequestOptions } from "@/lib/http-client";
import { notificationsStore } from "@/lib/notifications";

/*
 * Every save from the feedback bar (thumb or comment) replaces the whole review on the
 * server, so it must read the review fresh first and send the fields it does not edit
 * from that read; if the read fails nothing is saved.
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
const serverError = () => failure(500, "server_error", "Internal Server Error");

type Body = { rating: number; tags: string[]; comment: string | null };
let reads = 0;
let saves: Body[] = [];
let answerRead: () => ConversationReview | null = () => null;
let holdPut: Promise<void> | null = null;
let putFails = false;
let qc: QueryClient;

beforeEach(() => {
    reads = 0;
    saves = [];
    answerRead = () => { throw notFound(); };
    holdPut = null;
    putFails = false;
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
        if (holdPut) await holdPut;
        if (putFails) throw failure(500, "server_error", "Internal Server Error");
        return review(body);
    });
    qc = createAppQueryClient(() => undefined);
    qc.setDefaultOptions({
        queries: { ...qc.getDefaultOptions().queries, retry: false, gcTime: 0 },
        mutations: { ...qc.getDefaultOptions().mutations, gcTime: 0 },
    });
});

afterEach(() => {
    releaseHeld();
    cleanup();
    qc.clear();
    mock.restoreAll();
    notificationsStore.clearAll();
    notificationsStore.setIdentity(null);
    window.localStorage.clear();
});

const show = () => render(<QueryClientProvider client={qc}><RecordingFeedbackBar callId={CALL_ID} /></QueryClientProvider>);
const thumbs = () => screen.getAllByRole("button", { name: /conversation (good|poor)|^Rated (good|poor)/ }) as HTMLButtonElement[];
const writeButton = () => screen.getByRole("button", { name: /written feedback|Write feedback/ }) as HTMLButtonElement;
const saveButton = () => screen.getByRole("button", { name: "Save" }) as HTMLButtonElement;
const openText = (value: string) => {
    fireEvent.click(writeButton());
    fireEvent.change(screen.getByRole("textbox"), { target: { value } });
};
let releaseHeld: () => void = () => {};
const hold = () => {
    holdPut = new Promise<void>((resolve) => { releaseHeld = resolve; });
    return () => { holdPut = null; releaseHeld(); };
};
const settle = () => new Promise((resolve) => setTimeout(resolve, 60));

test("stale tab, text Save: the first read said no review, the server now holds a rating and tags: Save keeps them", async () => {
    show();
    await waitFor(() => assert.equal(reads, 1));
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));
    openText("Needs a better opener.");

    answerRead = () => review({ rating: 5, tags: ["wrong_info", "too_pushy"], comment: "old" });
    fireEvent.click(saveButton());
    await waitFor(() => assert.equal(saves.length, 1));
    assert.deepEqual(saves[0], { rating: 5, tags: ["wrong_info", "too_pushy"], comment: "Needs a better opener." });
});

test("stale tab, thumb: the first read said no review, the server now holds tags and a comment: the thumb keeps them", async () => {
    show();
    await waitFor(() => assert.equal(reads, 1));
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));

    answerRead = () => review({ rating: 3, tags: ["too_pushy"], comment: "Kept pitching." });
    fireEvent.click(thumbs()[0]);
    await waitFor(() => assert.equal(saves.length, 1));
    assert.deepEqual(saves[0], { rating: 5, tags: ["too_pushy"], comment: "Kept pitching." });
});

test("first load failed (500): the thumbs and Save are disabled and nothing can be sent", async () => {
    answerRead = () => { throw serverError(); };
    show();
    await waitFor(() => assert.equal(screen.queryAllByText(SENTENCE).length, 1));
    assert.deepEqual(thumbs().map((button) => button.disabled), [true, true]);
    openText("A comment");
    assert.equal(saveButton().disabled, true);
    fireEvent.click(saveButton());
    fireEvent.click(thumbs()[0]);
    await settle();
    assert.deepEqual(saves, []);
});

test("fresh read fails at Save: no PUT is sent and one error is shown", async () => {
    show();
    await waitFor(() => assert.equal(reads, 1));
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));
    openText("A comment");

    answerRead = () => { throw serverError(); };
    fireEvent.click(saveButton());
    await waitFor(() => assert.equal(screen.queryAllByText(SENTENCE).length, 1));
    await settle();
    assert.deepEqual(saves, []);
    assert.equal(screen.getAllByRole("alert").length, 1);
    assert.equal(screen.queryAllByRole("button", { name: "Try again" }).length, 1);
});

test("plain first review: one thumb sends one PUT, one comment sends one PUT, with today's fields", async () => {
    show();
    await waitFor(() => assert.equal(reads, 1));
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));
    fireEvent.click(thumbs()[1]);
    await waitFor(() => assert.equal(saves.length, 1));
    assert.deepEqual(saves[0], { rating: 2, tags: [], comment: null });
    await settle();
    assert.equal(saves.length, 1);
    cleanup();
    qc.clear();

    saves = [];
    answerRead = () => { throw notFound(); };
    show();
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));
    openText("Only a comment");
    fireEvent.click(saveButton());
    await waitFor(() => assert.equal(saves.length, 1));
    assert.deepEqual(saves[0], { rating: 3, tags: [], comment: "Only a comment" });
    await settle();
    assert.equal(saves.length, 1);
});

test("a note save in flight disables the thumbs, and they are enabled again after", async () => {
    show();
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));
    openText("A comment");
    const release = hold();
    fireEvent.click(saveButton());
    await waitFor(() => assert.equal(saves.length, 1));
    assert.deepEqual(thumbs().map((button) => button.matches(":disabled")), [true, true]);
    release();
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.matches(":disabled")), [false, false]));
});

test("a thumb save in flight disables the text Save, and it is enabled again after", async () => {
    show();
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));
    openText("A comment");
    const release = hold();
    fireEvent.click(thumbs()[0]);
    await waitFor(() => assert.equal(saves.length, 1));
    assert.equal(saveButton().disabled, true);
    release();
    await waitFor(() => assert.equal(saveButton().disabled, false));
});

test("two bars for the same call: while bar A saves a note, bar B's thumbs are disabled", async () => {
    render(
        <QueryClientProvider client={qc}>
            <div data-testid="a"><RecordingFeedbackBar callId={CALL_ID} /></div>
            <div data-testid="b"><RecordingFeedbackBar callId={CALL_ID} /></div>
        </QueryClientProvider>,
    );
    const bars = screen.getAllByTestId(/^[ab]$/);
    const within = (index: number, role: "button", name: RegExp | string) =>
        Array.from(bars[index].querySelectorAll("button")).filter((button) =>
            typeof name === "string" ? button.textContent?.trim() === name : name.test(button.getAttribute("aria-label") ?? ""));
    await waitFor(() => assert.deepEqual(within(1, "button", /conversation (good|poor)/).map((button) => button.disabled), [false, false]));
    fireEvent.click(within(0, "button", /Write feedback/)[0]);
    fireEvent.change(bars[0].querySelector("textarea") as HTMLTextAreaElement, { target: { value: "A comment" } });
    const release = hold();
    fireEvent.click(within(0, "button", "Save")[0]);
    await waitFor(() => assert.equal(saves.length, 1));
    assert.deepEqual(within(1, "button", /conversation (good|poor)/).map((button) => button.matches(":disabled")), [true, true]);
    release();
    await waitFor(() => assert.deepEqual(within(1, "button", /conversation (good|poor)/).map((button) => button.matches(":disabled")), [false, false]));
});

test("a failed PUT shows its error; a retry whose fresh read fails leaves exactly one error visible", async () => {
    show();
    await waitFor(() => assert.deepEqual(thumbs().map((button) => button.disabled), [false, false]));
    openText("A comment");
    putFails = true;
    fireEvent.click(saveButton());
    await waitFor(() => assert.equal(screen.queryAllByText("Internal Server Error").length, 1));

    answerRead = () => { throw serverError(); };
    fireEvent.click(saveButton());
    await waitFor(() => assert.equal(screen.queryAllByText(SENTENCE).length, 1));
    await settle();
    assert.equal(screen.queryAllByText("Internal Server Error").length, 0);
    assert.equal(screen.getAllByRole("alert").length, 1);
});
