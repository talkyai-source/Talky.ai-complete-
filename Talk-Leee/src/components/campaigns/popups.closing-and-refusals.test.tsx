/**
 * What the campaign pop-ups do when they are used twice, closed while a request
 * runs, or confirmed at the wrong moment.
 */
import assert from "node:assert/strict";
import { afterEach, mock, test } from "node:test";
import React, { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { AlertTimeline } from "@/components/campaigns/alert-timeline";
import { VoiceCloneModal } from "@/components/ai-options/voice-clone-modal";
import { ApplyToCampaignsModal } from "@/components/campaigns/apply-to-campaigns-modal";
import { ContactLists } from "@/components/campaigns/contact-lists";
import { EventStream } from "@/components/campaigns/event-stream";
import { SmartCsvImport } from "@/components/campaigns/smart-csv-import";
import { alertsQueryKeys } from "@/lib/alerts-api";
import { api } from "@/lib/api";
import { backendApi } from "@/lib/backend-api";
import { dashboardApi, type Campaign, type ContactList } from "@/lib/dashboard-api";
import { eventsQueryKeys } from "@/lib/event-stream-api";
import { extendedApi } from "@/lib/extended-api";
import { notificationsStore } from "@/lib/notifications";
import { fillContactPermission } from "@/test-utils/contact-permission";

const SLOW = 15_000;
const clients: QueryClient[] = [];
const dialog = () => screen.queryByRole("dialog");
const shown = (text: string | RegExp) => screen.queryByText(text) !== null;
// A window takes over its new key handler just after the screen update that shows the new text.
const escape = async () => {
    await act(async () => {});
    fireEvent.keyDown(window, { key: "Escape" });
};

const frame = window.requestAnimationFrame;
const cancelFrame = window.cancelAnimationFrame;
afterEach(() => {
    cleanup();
    mock.restoreAll();
    window.requestAnimationFrame = frame;
    window.cancelAnimationFrame = cancelFrame;
    clients.splice(0).forEach((client) => client.clear());
    notificationsStore.setIdentity(null);
    window.localStorage.clear();
});

function mount(node: React.ReactElement, seed?: (client: QueryClient) => void) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: Infinity }, mutations: { gcTime: Infinity } } });
    clients.push(client);
    seed?.(client);
    render(<QueryClientProvider client={client}>{node}</QueryClientProvider>);
    return client;
}

// ───────── Apply this voice to campaigns? ─────────

const spring = { id: "c-1", name: "Spring push", direction: "outbound", status: "draft" } as unknown as Campaign;

function VoicePage() {
    const [open, setOpen] = useState(true);
    return (
        <>
            <button type="button" onClick={() => setOpen(true)}>Save voice</button>
            <ApplyToCampaignsModal open={open} provider="cartesia" voiceId="v-1" onClose={() => setOpen(false)} />
        </>
    );
}

async function applyToSpring() {
    fireEvent.click(await screen.findByText("Spring push", {}, { timeout: SLOW }));
    fireEvent.click(screen.getByRole("button", { name: /^Apply to 1/ }));
}

test("Apply this voice works a second time without reloading the page", async () => {
    mock.method(dashboardApi, "listCampaigns", async () => ({ campaigns: [spring] }));
    const apply = mock.method(dashboardApi, "applyTtsConfig", async () => ({ count: 1 }) as never);
    mount(<VoicePage />);
    await applyToSpring();
    await waitFor(() => assert.equal(shown("Applied to 1 campaign."), true), { timeout: SLOW });
    await waitFor(() => assert.equal(dialog() === null, true), { timeout: SLOW });

    fireEvent.click(screen.getByRole("button", { name: "Save voice" }));
    await screen.findByText("Spring push", {}, { timeout: SLOW });
    assert.equal(shown("Applying…"), false, "a new question is not already running");
    await applyToSpring();
    await waitFor(() => assert.equal(apply.mock.callCount(), 2), { timeout: SLOW });
});

test("the timer that closes a finished Apply does not close the next one", async () => {
    mock.method(dashboardApi, "listCampaigns", async () => ({ campaigns: [spring] }));
    mock.method(dashboardApi, "applyTtsConfig", async () => ({ count: 1 }) as never);
    mount(<VoicePage />);
    await applyToSpring();
    await waitFor(() => assert.equal(shown("Applied to 1 campaign."), true), { timeout: SLOW });
    await escape();
    await waitFor(() => assert.equal(dialog() === null, true));
    fireEvent.click(screen.getByRole("button", { name: "Save voice" }));
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 1400)); });
    assert.equal(dialog() !== null, true, "the second question is still open");
});

// ───────── Call this list ─────────

const list: ContactList = { id: "list-1", name: "Priority leads", source: "csv", is_active: false, contact_count: 3, created_at: "2026-09-03T00:00:00Z" };

test("Call this list says why when the calling route stopped being ready, and places no call", async () => {
    let ready = true;
    mock.method(api, "request", async () => (ready ? { ready: true } : { ready: false, reason: "Your phone line is not connected." }));
    mock.method(dashboardApi, "listContactLists", async () => [list]);
    const call = mock.method(dashboardApi, "callContactList", async () => { throw new Error("must not call"); });
    const client = mount(<ContactLists campaignId="campaign-a" />);
    const button = await screen.findByRole("button", { name: "Call this list" }, { timeout: SLOW }) as HTMLButtonElement;
    await waitFor(() => assert.equal(button.disabled, false), { timeout: SLOW });
    fireEvent.click(button);
    ready = false;
    await act(async () => { await client.refetchQueries({ queryKey: ["campaign-readiness"] }); });
    await waitFor(() => assert.equal(shown("Your phone line is not connected."), true), { timeout: SLOW });
    fireEvent.click(within(dialog()!).getByRole("button", { name: "Call this list" }));
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 50)); });
    assert.equal(dialog() !== null, true, "the question stays open");
    assert.equal(within(dialog()!).queryAllByText("Your phone line is not connected.").length, 1);
    assert.equal(call.mock.callCount(), 0);
});

test("the permission question stays open while its answer is being saved", async () => {
    const unconfirmed: ContactList = { ...list, permission: { confirmed: false, basis: null, source: null, permission_date: null, confirmed_at: null } };
    mock.method(api, "request", async () => ({ ready: true }));
    mock.method(dashboardApi, "listContactLists", async () => [unconfirmed]);
    let refuse!: (error: Error) => void;
    mock.method(dashboardApi, "recordContactListPermission", () => new Promise((_resolve, reject) => { refuse = reject; }) as never);
    mount(<ContactLists campaignId="campaign-a" />);
    fireEvent.click(await screen.findByRole("button", { name: "Confirm permission" }, { timeout: SLOW }));
    fillContactPermission();
    fireEvent.click(within(dialog()!).getByRole("button", { name: "Save confirmation" }));
    await waitFor(() => assert.equal(typeof refuse, "function"), { timeout: SLOW });
    await escape();
    assert.equal(dialog() !== null, true, "still open while saving");
    await act(async () => { refuse(new Error("Not saved. Try again.")); });
    assert.equal(within(dialog()!).queryByText("Not saved. Try again.") !== null, true);
    await escape();
    await waitFor(() => assert.equal(dialog() === null, true));
});

// ───────── Import contacts ─────────

function ImportPage() {
    const [open, setOpen] = useState(true);
    return <SmartCsvImport open={open} campaignId="campaign-a" onClose={() => setOpen(false)} />;
}

test("closing is not possible while contacts are being imported, so the result is always seen", async () => {
    let answer!: (value: unknown) => void;
    mock.method(extendedApi, "pasteContacts", () => new Promise((resolve) => { answer = resolve; }) as never);
    mount(<ImportPage />);
    fireEvent.click(screen.getByRole("button", { name: "Paste numbers" }));
    fireEvent.change(screen.getByLabelText("Paste phone numbers"), { target: { value: "+447400123456" } });
    fillContactPermission();
    fireEvent.click(screen.getByRole("button", { name: /Import 1 contact$/ }));
    await waitFor(() => assert.equal(typeof answer, "function"), { timeout: SLOW });
    await escape();
    assert.equal(dialog() !== null, true, "still open while importing");
    await act(async () => { answer({ imported: 1, total_rows: 1, duplicates_skipped: 0, failed: 0, errors: [] }); });
    assert.equal(shown(/Imported 1 of 1 contacts\./), true);
    await escape();
    await waitFor(() => assert.equal(dialog() === null, true));
});

// ───────── Alert details ─────────

const alert = {
    id: "alert-1", title: "Carrier refused calls", description: "Saved server event", severity: "Warning", type: "Campaign", status: "Active",
    acknowledged: false, createdAt: "2026-11-06T12:00:00Z", updatedAt: "2026-11-06T12:00:00Z", relatedCampaignIds: [],
};

test("an alert that leaves the filtered list while it is open keeps its text and its Close button", async () => {
    window.requestAnimationFrame = (callback) => window.setTimeout(() => callback(performance.now()), 0);
    window.cancelAnimationFrame = (id) => window.clearTimeout(id);
    notificationsStore.setIdentity({ tenantId: "synthetic-tenant", userId: "synthetic-user" });
    const actor = notificationsStore.getSnapshot();
    const key = alertsQueryKeys.list({ severity: [], type: [], status: [] }, actor.scopeKey, actor.generation);
    const client = mount(<AlertTimeline campaigns={[]} />, (c) => { c.setQueryData(key, [alert]); });
    fireEvent.click((await screen.findByText("Carrier refused calls")).closest("button")!);
    await screen.findByRole("dialog", { name: "Carrier refused calls" });
    await act(async () => { client.setQueryData(key, []); });
    await waitFor(() => assert.equal(shown("0 alerts"), true), { timeout: SLOW });
    const open = within(screen.getByRole("dialog"));
    assert.equal(open.queryByText("Carrier refused calls") !== null, true, "the alert is still described");
    fireEvent.click(open.getByRole("button", { name: "Close" }));
    await waitFor(() => assert.equal(dialog() === null, true));
});

test("an acknowledged alert says so at once, also when it leaves the filtered list", async () => {
    window.requestAnimationFrame = (callback) => window.setTimeout(() => callback(performance.now()), 0);
    window.cancelAnimationFrame = (id) => window.clearTimeout(id);
    notificationsStore.setIdentity({ tenantId: "synthetic-tenant", userId: "synthetic-user" });
    const actor = notificationsStore.getSnapshot();
    const key = alertsQueryKeys.list({ severity: [], type: [], status: [] }, actor.scopeKey, actor.generation);
    mock.method(backendApi.alerts, "ack", async () => ({
        ...alert, status: "Investigating", acknowledged: true, updatedAt: "2026-11-06T12:05:00Z", metadata: null, resolutionNotes: null }) as never);
    mock.method(backendApi.alerts, "list", () => new Promise(() => undefined) as never); // the list is read again, slowly
    const client = mount(<AlertTimeline campaigns={[]} />, (c) => { c.setQueryData(key, [alert]); });
    fireEvent.click((await screen.findByText("Carrier refused calls")).closest("button")!);
    const open = within(await screen.findByRole("dialog", { name: "Carrier refused calls" }));
    const acknowledge = () => open.getByRole("button", { name: /^Acknowledge/ }) as HTMLButtonElement;
    assert.equal(acknowledge().disabled, false);
    fireEvent.click(acknowledge());
    await waitFor(() => assert.equal(open.queryByText(/Investigating$/) !== null, true), { timeout: SLOW });
    assert.equal(acknowledge().disabled, true, "it cannot be acknowledged twice");
    await act(async () => { client.setQueryData(key, []); });
    await waitFor(() => assert.equal(shown("0 alerts"), true), { timeout: SLOW });
    assert.equal(open.queryByText(/Investigating$/) !== null, true, "the saved status stays");
    assert.equal(acknowledge().disabled, true);
});

test("resolving an alert asks for the note in the app's own dialog; Cancel sends nothing", async () => {
    window.requestAnimationFrame = (callback) => window.setTimeout(() => callback(performance.now()), 0);
    window.cancelAnimationFrame = (id) => window.clearTimeout(id);
    const browserPrompt = window.prompt;
    let browserPopups = 0;
    window.prompt = () => { browserPopups += 1; return null; };
    try {
        notificationsStore.setIdentity({ tenantId: "synthetic-tenant", userId: "synthetic-user" });
        const actor = notificationsStore.getSnapshot();
        const key = alertsQueryKeys.list({ severity: [], type: [], status: [] }, actor.scopeKey, actor.generation);
        const resolve = mock.method(backendApi.alerts, "resolve", async () => { throw new Error("The alert could not be saved."); });
        mount(<AlertTimeline campaigns={[]} />, (c) => { c.setQueryData(key, [alert]); });
        fireEvent.click((await screen.findByText("Carrier refused calls")).closest("button")!);
        const details = within(await screen.findByRole("dialog", { name: "Carrier refused calls" }));
        const ask = async () => { fireEvent.click(details.getByRole("button", { name: "Resolve" })); return within(await screen.findByRole("dialog", { name: "Resolve this alert?" })); };

        let question = await ask();
        assert.equal(browserPopups, 0, "no browser prompt()");
        assert.equal((question.getByRole("button", { name: "Resolve alert" }) as HTMLButtonElement).disabled, true, "a note is required");
        fireEvent.click(question.getByRole("button", { name: "Cancel" }));
        assert.equal(resolve.mock.callCount(), 0);

        question = await ask();
        fireEvent.change(question.getByRole("textbox"), { target: { value: " Carrier fixed it " } });
        fireEvent.click(question.getByRole("button", { name: "Resolve alert" }));
        await waitFor(() => assert.equal(question.queryByText("The alert could not be saved.") !== null, true), { timeout: SLOW });
        assert.deepEqual(resolve.mock.calls.map((call) => call.arguments.slice(0, 2)), [["alert-1", "Carrier fixed it"]]);
    } finally {
        window.prompt = browserPrompt;
    }
});

// ───────── Event details ─────────

test("an event that leaves the list while it is open keeps its text and can be closed with a visible button", async () => {
    window.requestAnimationFrame = (callback) => window.setTimeout(() => callback(performance.now()), 0);
    window.cancelAnimationFrame = (id) => window.clearTimeout(id);
    notificationsStore.setIdentity({ tenantId: "synthetic-tenant", userId: "synthetic-user" });
    const actor = notificationsStore.getSnapshot();
    const key = eventsQueryKeys.list("All", actor.scopeKey, actor.generation);
    const event = { id: "event-1", category: "System", title: "Line registered", description: "The phone line answered.", createdAt: "2026-11-06T12:00:00Z", relatedCampaignIds: [] };
    const client = mount(<EventStream campaigns={[]} />, (c) => { c.setQueryData(key, [event]); });
    fireEvent.click((await screen.findByText("Line registered")).closest("button")!);
    await screen.findByRole("dialog", { name: "Line registered" });
    const listRow = () => screen.queryAllByText("Line registered").length;
    assert.equal(listRow(), 2, "the list and the open details");
    await act(async () => { client.setQueryData(key, []); });
    await waitFor(() => assert.equal(listRow(), 1), { timeout: SLOW });
    const open = within(screen.getByRole("dialog", { name: "Line registered" }));
    assert.equal(open.queryByText("The phone line answered.") !== null, true, "the event is still described");
    fireEvent.click(open.getByRole("button", { name: "Close" }));
    await waitFor(() => assert.equal(dialog() === null, true));
});

// ───────── Clone a voice ─────────

test("closing is not possible while a voice is being created, so a second one is not made by mistake", async () => {
    let answer!: (value: { voice_id: string; name: string }) => void;
    const clone = mock.method(extendedApi, "cloneVoice", () => new Promise((resolve) => { answer = resolve as typeof answer; }));
    const objectUrl = URL.createObjectURL, revoke = URL.revokeObjectURL;
    URL.createObjectURL = () => "blob:sample";
    URL.revokeObjectURL = () => {};
    try {
        let closed = 0;
        mount(<VoiceCloneModal open onClose={() => { closed += 1; }} />);
        fireEvent.change(screen.getByPlaceholderText(/My voice/), { target: { value: "Front desk" } });
        fireEvent.click(screen.getByRole("button", { name: "Upload" }));
        fireEvent.change(document.querySelector("input[type=file]")!, { target: { files: [new File(["x"], "sample.wav", { type: "audio/wav" })] } });
        fireEvent.click(screen.getByRole("checkbox"));
        fireEvent.click(screen.getByRole("button", { name: "Create voice" }));
        await waitFor(() => assert.equal(clone.mock.callCount(), 1));
        await escape();
        assert.equal(closed, 0, "still open while the voice is being created");
        await act(async () => { answer({ voice_id: "v-9", name: "Front desk" }); });
        assert.equal(shown(/Voice cloned!/), true);
        await escape();
        assert.equal(closed, 1);
    } finally {
        URL.createObjectURL = objectUrl;
        URL.revokeObjectURL = revoke;
    }
});
