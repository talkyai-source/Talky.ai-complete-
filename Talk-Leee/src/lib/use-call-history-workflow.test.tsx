import assert from "node:assert/strict";
import { afterEach, beforeEach, mock, test } from "node:test";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { sharedHttpClient } from "@/lib/api";
import { ApiClientError, type HttpRequestOptions } from "@/lib/http-client";
import type { Call } from "@/lib/dashboard-api";
import type { CallHistoryWorkflowEntry } from "@/lib/call-history-workflow";
import { useCallHistoryWorkflow } from "@/lib/use-call-history-workflow";

// The page tests exercise one row with the real controls
// (src/app/calls/workflow-persistence.test.tsx). These cases drive the same
// real hook with whole pages of calls: how many reads a page costs, and what
// happens to the rows that share one read.
const tenantA = "11111111-1111-4111-8111-111111111111";
const tenantB = "22222222-2222-4222-8222-222222222222";
const actorA = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const actorB = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const BATCH = "/calls/workflow/batch";
const legacyKey = `talklee.call-history.workflow.v1:${encodeURIComponent(tenantA)}`;

const calls: Call[] = Array.from({ length: 120 }, (_, index) => ({
    id: `cccccccc-0000-4000-8000-${String(index).padStart(12, "0")}`,
    campaign_id: "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
    lead_id: "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
    phone_number: "+15550001111",
    status: "completed",
    created_at: "2026-11-06T10:00:00.000Z",
}));
const pages = [calls.slice(0, 50), calls.slice(50, 100), calls.slice(100)];
const ids = (rows: Call[]) => rows.map((row) => row.id);

type Values = Omit<CallHistoryWorkflowEntry, "updatedAt">;
type Sent = HttpRequestOptions & { method: string };
type Props = { rows: Call[]; tenant: string; actor: string };

let sent: Sent[] = [];
const batches = () => sent.filter((request) => request.path === BATCH);
const singles = () => sent.filter((request) => request.method === "GET");
const writes = () => sent.filter((request) => request.method === "PUT");
const asked = (request: Sent) => (request.body as { call_ids: string[] }).call_ids;

function saved(id: string): CallHistoryWorkflowEntry {
    return {
        leadType: "hot",
        notes: `Notes of ${id}`,
        form: { contact: `Contact of ${id}`, interest: "Annual plan", nextStep: "Call Friday", completed: true },
        updatedAt: "2026-11-06T09:00:00.000Z",
    };
}

function body(entry: CallHistoryWorkflowEntry): Values {
    return { leadType: entry.leadType, notes: entry.notes, form: entry.form };
}

// Every fifth call has nothing saved, so the server leaves it out.
const hasSaved = (id: string) => Number(id.slice(-12)) % 5 !== 0;

function found(request: Sent) {
    // Reversed on purpose: rows must be matched by id, never by position.
    return { items: Object.fromEntries(asked(request).filter(hasSaved).reverse().map((id) => [id.toLowerCase(), saved(id)])) };
}

function accept(request: Sent) {
    const { leadType, notes, form } = request.body as Values;
    return { workflow: { leadType, notes, form, updatedAt: "2026-11-06T11:00:00.000Z" }, created: false };
}

function single(request: Sent) {
    const id = decodeURIComponent(request.path.split("/")[2]);
    return { workflow: hasSaved(id) ? saved(id) : null };
}

function answer(request: Sent): unknown {
    if (request.path === BATCH) return found(request);
    return request.method === "PUT" ? accept(request) : single(request);
}

function serve(handler: (request: Sent) => unknown) {
    mock.method(sharedHttpClient(), "request", async (options: HttpRequestOptions) => {
        const request: Sent = { ...options, method: options.method ?? "GET", body: options.body === undefined ? undefined : structuredClone(options.body) };
        sent.push(request);
        return handler(request);
    });
}

function refuse(status?: number) {
    return new ApiClientError({ status, code: status ? "http_error" : "network_error", message: "Synthetic failure", url: BATCH, method: "POST" });
}

function open(rows: Call[]) {
    return renderHook((props: Props) => useCallHistoryWorkflow(props.rows, props.tenant, props.actor), {
        initialProps: { rows, tenant: tenantA, actor: actorA },
    });
}
type Opened = ReturnType<typeof open>;
const show = (view: Opened, props: Partial<Props>) => view.rerender({ rows: pages[0], tenant: tenantA, actor: actorA, ...props });
const notesOf = (view: Opened, call: Call) => view.result.current.workflow[call.id]?.notes;
const settled = (view: Opened) => waitFor(() => assert.equal(view.result.current.busy, false));

// Long enough for the 250 ms save delay to pass, so "nothing was written" means it.
const saveDelay = () => act(async () => { await new Promise((resolve) => setTimeout(resolve, 320)); });

function deferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (reason: unknown) => void;
    const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
    return { promise, resolve, reject };
}

beforeEach(() => {
    sent = [];
    localStorage.clear();
    mock.method(globalThis, "fetch", async () => { throw new Error("Unexpected external request in workflow batch test"); });
});

afterEach(() => {
    cleanup();
    mock.restoreAll();
    localStorage.clear();
});

test("pages of 50, 50 and 20 calls cost one read each, and going back costs none", async () => {
    serve(answer);
    const view = open(pages[0]);
    await settled(view);
    for (const rows of [pages[1], pages[2], pages[1], pages[0]]) {
        show(view, { rows });
        await settled(view);
    }
    show(view, { rows: [...pages[0]] }); // a refreshed list with the same calls
    await settled(view);

    assert.deepEqual(batches().map(asked), pages.map(ids));
    assert.equal(sent.length, 3, "Nothing else is requested, and opening a page never writes");
    for (const call of calls) {
        const entry = view.result.current.workflow[call.id];
        if (hasSaved(call.id)) assert.deepEqual(entry, saved(call.id));
        else assert.deepEqual([entry.notes, entry.form.contact, entry.form.completed], ["", "", false]);
    }
    assert.equal(view.result.current.failed, false);
});

test("an empty page asks for nothing, and one new call among known ones is the only one read", async () => {
    serve(answer);
    const view = open([]);
    await saveDelay();
    assert.equal(sent.length, 0);

    show(view, { rows: pages[0].slice(0, 49) });
    await settled(view);
    show(view, { rows: pages[0] });
    await settled(view);
    assert.deepEqual(batches().map((request) => asked(request).length), [49]);
    assert.deepEqual(singles().map((request) => request.path), [`/calls/${pages[0][49].id}/workflow`]);
});

test("edits made before a delayed read arrives wait for it and keep the untouched server fields", async () => {
    const held = deferred<unknown>();
    serve((request) => request.path === BATCH ? held.promise : answer(request));
    const view = open(pages[0]);
    await waitFor(() => assert.equal(batches().length, 1));
    const [blank, known, untouched] = pages[0];
    act(() => {
        view.result.current.update(known, { notes: "Typed early" });
        view.result.current.update(blank, { leadType: "cold" });
    });
    await saveDelay();
    assert.equal(writes().length, 0, "Nothing may be saved before the server's fields are known");
    assert.equal(notesOf(view, known), "Typed early");

    await act(async () => { held.resolve(found(batches()[0])); });
    await waitFor(() => assert.equal(writes().length, 2));
    await settled(view);
    const written = Object.fromEntries(writes().map((request) => [request.path, request.body]));
    assert.deepEqual(written[`/calls/${known.id}/workflow`], { ...body(saved(known.id)), notes: "Typed early" });
    assert.deepEqual(written[`/calls/${blank.id}/workflow`], {
        leadType: "cold", notes: "", form: { contact: "", interest: "", nextStep: "", completed: false },
    });
    assert.equal(notesOf(view, untouched), saved(untouched.id).notes);
    assert.equal(sent.length, 3);
});

test("saves for one call stay in order after a shared read", async () => {
    const held = deferred<unknown>();
    serve((request) => writes().length === 1 && request.method === "PUT" ? held.promise : answer(request));
    const view = open(pages[0]);
    await settled(view);
    const call = pages[0][1];
    act(() => view.result.current.update(call, { notes: "First" }));
    await waitFor(() => assert.equal(writes().length, 1));
    act(() => view.result.current.update(call, { notes: "Second" }));
    await saveDelay();
    assert.equal(writes().length, 1, "The second save must wait for the first");
    await act(async () => { held.resolve(accept(writes()[0])); });
    await waitFor(() => assert.equal(writes().length, 2));
    await settled(view);
    assert.deepEqual(writes()[1].body, { ...body(saved(call.id)), notes: "Second" });
    assert.equal(notesOf(view, call), "Second");
});

const unusable: Array<[string, (request: Sent) => unknown]> = [
    ["a server error", () => { throw refuse(500); }],
    ["a refused permission", () => { throw refuse(403); }],
    ["a rejected request", () => { throw refuse(422); }],
    ["a lost connection", () => { throw refuse(); }],
    ["a reply without items", () => ({ workflow: null })],
    ["a reply that is a list", () => ({ items: [] })],
    ["a call nobody asked for", (request) => ({ items: { ...found(request).items, [calls[119].id]: saved(calls[119].id) } })],
];
for (const [name, failure] of unusable) {
    test(`${name} stays visible, writes nothing, and one retry reads the page once`, async () => {
        let broken = true;
        serve((request) => request.path === BATCH && broken ? failure(request) : answer(request));
        const view = open(pages[0]);
        await waitFor(() => assert.equal(view.result.current.failed, true));
        const call = pages[0][1];
        act(() => view.result.current.update(call, { notes: "Typed while it was down" }));
        await saveDelay();
        assert.equal(sent.length, 1, "No guessed values, no hidden second attempt, no read per row");
        assert.equal(notesOf(view, call), "Typed while it was down");

        broken = false;
        act(() => view.result.current.retry());
        await waitFor(() => assert.equal(writes().length, 1));
        await settled(view);
        assert.deepEqual(batches().map(asked), [ids(pages[0]), ids(pages[0])]);
        assert.equal(singles().length, 0);
        assert.deepEqual(writes()[0].body, { ...body(saved(call.id)), notes: "Typed while it was down" });
        assert.equal(view.result.current.failed, false);
    });
}

const malformed: Array<[string, unknown]> = [
    ["an unknown lead type", { ...saved(calls[1].id), leadType: "boiling" }],
    ["a missing form field", { ...saved(calls[1].id), form: { contact: "", interest: "", nextStep: "" } }],
    ["an empty value", null],
];
for (const [name, value] of malformed) {
    test(`a saved entry with ${name} fails only its own row`, async () => {
        const call = calls[1];
        serve((request) => request.path === BATCH ? { items: { ...found(request).items, [call.id]: value } } : answer(request));
        const view = open(pages[0]);
        await waitFor(() => assert.equal(view.result.current.failed, true));
        assert.equal(notesOf(view, calls[2]), saved(calls[2].id).notes);
        act(() => view.result.current.update(call, { notes: "Do not overwrite the server" }));
        await saveDelay();
        assert.equal(writes().length, 0);

        act(() => view.result.current.retry());
        await waitFor(() => assert.equal(writes().length, 1));
        await settled(view);
        assert.equal(batches().length, 1, "Rows that loaded are not read again");
        assert.deepEqual(singles().map((request) => request.path), [`/calls/${call.id}/workflow`]);
        assert.deepEqual(writes()[0].body, { ...body(saved(call.id)), notes: "Do not overwrite the server" });
    });
}

for (const status of [404, 405]) {
    test(`a server without the shared read (${status}) is asked once, then row by row, four at a time`, async () => {
        let open4 = 0;
        let most = 0;
        serve(async (request) => {
            if (request.path === BATCH) throw refuse(status);
            open4 += 1;
            most = Math.max(most, open4);
            await new Promise((resolve) => setTimeout(resolve, 1));
            open4 -= 1;
            return answer(request);
        });
        const view = open(pages[0]);
        act(() => view.result.current.update(pages[0][1], { notes: "Typed early" }));
        await settled(view);
        show(view, { rows: pages[2] });
        await settled(view);
        assert.equal(batches().length, 1);
        assert.deepEqual(singles().map((request) => request.path), [...pages[0], ...pages[2]].map((call) => `/calls/${call.id}/workflow`));
        assert.equal(most, 4);
        assert.equal(view.result.current.failed, false);
        assert.equal(notesOf(view, calls[2]), saved(calls[2].id).notes);
        assert.deepEqual(writes().map((request) => request.body), [{ ...body(saved(calls[1].id)), notes: "Typed early" }]);
    });
}

test("a row that fails after the row-by-row switch is still visible", async () => {
    serve((request) => {
        if (request.path === BATCH) throw refuse(404);
        if (request.path.includes(calls[3].id)) throw refuse(404);
        return answer(request);
    });
    const view = open(pages[0]);
    await settled(view);
    assert.equal(view.result.current.failed, true);
    assert.equal(writes().length, 0);
});

for (const [name, next] of [["workspace", { tenant: tenantB, actor: actorB }], ["account", { actor: actorB }]] as const) {
    for (const outcome of ["answer", "missing route", "error"] as const) {
        test(`a late ${outcome} for the previous ${name} changes nothing in the new one`, async () => {
            const held = deferred<unknown>();
            serve((request) => batches().length === 1 && request.path === BATCH ? held.promise : answer(request));
            const view = open(pages[0]);
            await waitFor(() => assert.equal(batches().length, 1));
            act(() => view.result.current.update(calls[1], { notes: "Previous user's private draft" }));
            show(view, next);
            await waitFor(() => assert.equal(batches().length, 2));
            await settled(view);
            assert.equal(batches()[0].signal?.aborted, true);
            assert.equal(batches()[0].ownsOperation?.(), false);

            await act(async () => {
                if (outcome === "answer") held.resolve({ items: { [calls[1].id]: { ...saved(calls[1].id), notes: "Previous workspace" } } });
                else held.reject(refuse(outcome === "error" ? 500 : 404));
            });
            await saveDelay();
            assert.equal(notesOf(view, calls[1]), saved(calls[1].id).notes);
            assert.equal(view.result.current.failed, false);
            assert.equal(sent.length, 2, "The old session must not read or write again");
        });
    }
}

test("browser backups in a page are imported once each, after the shared read, and stay untouched", async () => {
    const backup = (id: string) => ({ ...saved(id), notes: `Backup of ${id}` });
    const [missing, , existing] = pages[0]; // nothing on the server, and a colleague's row on the server
    const original = JSON.stringify({ [missing.id]: backup(missing.id), [existing.id]: backup(existing.id) });
    localStorage.setItem(legacyKey, original);
    serve((request) => {
        if (request.method !== "PUT") return answer(request);
        return request.path.includes(existing.id) ? { workflow: saved(existing.id), created: false } : accept(request);
    });
    const first = open(pages[0]);
    await settled(first);
    assert.equal(sent[0].path, BATCH);
    assert.deepEqual(writes().map((request) => [request.path, request.body]), [missing, existing].map((call) => [
        `/calls/${call.id}/workflow`, { ...body(backup(call.id)), create_only: true },
    ]));
    assert.equal(notesOf(first, missing), `Backup of ${missing.id}`);
    assert.equal(notesOf(first, existing), saved(existing.id).notes, "The server's row wins over the browser backup");
    assert.equal(localStorage.getItem(legacyKey), original);

    first.unmount();
    const again = open(pages[0]);
    await settled(again);
    assert.equal(writes().length, 2);
    assert.equal(batches().length, 2);
});

test("an unsaved draft survives reopening, waits for an explicit retry and keeps newer server fields", async () => {
    let failSave = true;
    let contact = "Contact at first";
    const call = calls[1];
    const current = () => ({ ...saved(call.id), form: { ...saved(call.id).form, contact } });
    serve((request) => {
        if (request.path === BATCH) return { items: { ...found(request).items, [call.id]: current() } };
        if (request.method === "PUT") return failSave ? Promise.reject(refuse(503)) : accept(request);
        return { workflow: current() };
    });
    const first = open(pages[0]);
    await settled(first);
    act(() => first.result.current.update(call, { notes: "Keep my draft" }));
    await waitFor(() => assert.equal(first.result.current.failed, true));
    first.unmount();

    contact = "A colleague's newer contact";
    failSave = false;
    const again = open(pages[0]);
    await settled(again);
    await saveDelay();
    assert.equal(notesOf(again, call), "Keep my draft");
    assert.equal(again.result.current.failed, true);
    assert.equal(writes().length, 1, "Opening the page must not send an old draft");
    act(() => again.result.current.retry());
    await waitFor(() => assert.equal(writes().length, 2));
    await settled(again);
    assert.deepEqual(writes()[1].body, { ...body(current()), notes: "Keep my draft" });
    assert.equal(again.result.current.failed, false);
});

test("an id the shared read would refuse is read alone, and capital letters still match the server's reply", async () => {
    const odd = { ...calls[1], id: "call-ending" };
    const capital = { ...calls[2], id: calls[2].id.toUpperCase() };
    serve((request) => request.path.includes(odd.id) ? { workflow: { ...saved(odd.id), notes: "Read alone" } } : answer(request));
    const view = open([odd, capital, calls[3], calls[4]]);
    await settled(view);
    assert.deepEqual(batches().map(asked), [[capital.id, calls[3].id, calls[4].id]]);
    assert.deepEqual(singles().map((request) => request.path), ["/calls/call-ending/workflow"]);
    assert.equal(notesOf(view, odd), "Read alone");
    assert.equal(notesOf(view, capital), saved(capital.id).notes);
    assert.equal(view.result.current.failed, false);
});
