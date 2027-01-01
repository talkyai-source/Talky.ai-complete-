import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { api } from "@/lib/api";
import { ApiClientError } from "@/lib/http-client";
import { useBillingPlan } from "@/lib/billing-api";
import { FirstCallSetup } from "@/components/dashboard/first-call-setup";

// AppSumo Day 2, task 4: a workspace with an active AppSumo license does not
// see "Choose your plan", and the remaining steps are numbered 1 to 5. Normal
// customers, an ended license and an unreadable plan keep the six steps.

const original = { request: api.request };
const clients: QueryClient[] = [];
afterEach(() => { cleanup(); api.request = original.request; clients.splice(0).forEach((client) => client.clear()); });

const ALL = ["Choose your plan", "Connect your calling route", "Save your agent settings", "Create a campaign draft", "Add permitted contacts", "Review before starting"];
const subscription = (planId: string | null) => ({
    status: "active", plan_id: planId, plan_name: "Example", cancel_at_period_end: false,
    minutes_state: "known", minutes_allocated: 300, minutes_used: 0, minutes_remaining: 300,
});

/** Every step title that was ever in the document, from the first render on. */
function mount(plan: () => Promise<unknown>, client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })) {
    const reads: string[] = [];
    const everShown = new Set<string>();
    api.request = (async (options: { path: string }) => {
        reads.push(options.path);
        if (options.path === "/billing/subscription") return plan();
        return { ready: true, reason_code: "own_trunk" };
    }) as typeof api.request;
    clients.push(client);
    const look = () => { for (const title of ALL) if ((document.body.textContent ?? "").includes(title)) everShown.add(title); };
    const watcher = new window.MutationObserver(look);
    watcher.observe(document.body, { childList: true, subtree: true, characterData: true });
    render(<QueryClientProvider client={client}><FirstCallSetup /></QueryClientProvider>);
    look();
    return { reads, everShown, client, stop: () => { look(); watcher.disconnect(); } };
}

/** [number shown, step title] for every listed step. */
function steps(): Array<[string, string]> {
    return Array.from(document.querySelectorAll("ol > li")).map((item) => [
        item.querySelector("span")?.textContent ?? "",
        item.querySelector("a")?.textContent ?? "",
    ]);
}
const numbered = (titles: string[]) => titles.map((title, index) => [String(index + 1), title]);

async function settled(client: QueryClient) {
    await waitFor(() => assert.equal(screen.queryByRole("heading", { name: "Prepare your first campaign" }) !== null, true));
    await waitFor(() => assert.equal(client.isFetching(), 0));
}

test("an active AppSumo license: no plan step, the others numbered 1 to 5, and the plan step never shows first", async () => {
    let answer: (value: unknown) => void = () => undefined;
    const view = mount(() => new Promise((resolve) => { answer = resolve; }));
    await waitFor(() => assert.equal(view.reads.includes("/billing/subscription"), true));
    // The plan has not arrived: nothing of the card is shown yet.
    assert.equal(screen.queryByRole("heading", { name: "Prepare your first campaign" }), null);
    assert.deepEqual(steps(), []);
    answer(subscription("appsumo-tier-1"));
    await settled(view.client);
    assert.deepEqual(steps(), numbered(ALL.slice(1)));
    assert.equal(screen.queryByRole("link", { name: "Choose your plan" }), null);
    view.stop();
    assert.equal(view.everShown.has("Choose your plan"), false, "the plan step was never in the document");
    assert.deepEqual([...view.everShown].sort(), ALL.slice(1).sort());
});

for (const [name, planId] of [["a paid plan", "starter"], ["Pay as you go", "payg"], ["no plan id", null]] as Array<[string, string | null]>) {
    test(`a normal customer (${name}) sees the six steps as before`, async () => {
        const view = mount(async () => subscription(planId));
        await settled(view.client);
        assert.deepEqual(steps(), numbered(ALL));
        assert.equal(screen.getByRole("link", { name: "Choose your plan" }).getAttribute("href")?.replace(/\/$/, ""), "/billing");
    });
}

test("a customer with no subscription at all sees the six steps", async () => {
    const view = mount(async () => null);
    await settled(view.client);
    assert.deepEqual(steps(), numbered(ALL));
});

test("an ended AppSumo license sees the six steps", async () => {
    const view = mount(async () => subscription("appsumo:paused"));
    await settled(view.client);
    assert.deepEqual(steps(), numbered(ALL));
});

for (const [name, failure] of [
    ["a server error", () => new ApiClientError({ status: 500, code: "server_error", message: "Server error", url: "/billing/subscription", method: "GET" })],
    ["no billing permission", () => new ApiClientError({ status: 403, code: "forbidden", message: "Forbidden", url: "/billing/subscription", method: "GET" })],
    ["an answer in the wrong shape", () => null],
] as Array<[string, () => Error | null]>) {
    test(`a plan that cannot be read (${name}) keeps the six steps and asks for no notification`, async () => {
        const view = mount(async () => { const error = failure(); if (error) throw error; return { unexpected: true }; });
        await waitFor(() => assert.equal(screen.queryByRole("heading", { name: "Prepare your first campaign" }) !== null, true));
        assert.deepEqual(steps(), numbered(ALL));
        // The app's query client (src/lib/app-query-client.ts) raises no notification for a read that declares this.
        const read = view.client.getQueryCache().getAll().find((query) => query.queryKey[1] === "plan");
        assert.equal(read?.state.status, "error");
        const inlineError = read?.meta?.inlineError as ((error: unknown) => boolean) | undefined;
        assert.equal(inlineError?.(read?.state.error), true);
    });
}

test("the Billing page's own plan read keeps its own entry and still reports an ended sign-in", async () => {
    // The dashboard's read is silent for every failure. The Billing page's read shows its failure in place
    // (B-04: no second pop-up) but an ended sign-in still gets the app's notice. The two never share an entry.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    clients.push(client);
    api.request = (async () => { throw new ApiClientError({ status: 500, code: "server_error", message: "Server error", url: "/billing/subscription", method: "GET" }); }) as typeof api.request;
    function Reader({ scope }: { scope?: string }) { const plan = useBillingPlan(scope); return <p>{plan.isError ? "failed" : "reading"}</p>; }
    render(<QueryClientProvider client={client}><Reader scope="tenant:user" /><Reader /><FirstCallSetup /></QueryClientProvider>);
    await waitFor(() => assert.equal(screen.queryAllByText("failed").length, 2));
    const reads = client.getQueryCache().getAll().filter((query) => query.queryKey[1] === "plan");
    const ended = new ApiClientError({ status: 401, code: "unauthorized", message: "Unauthorized", url: "/billing/subscription", method: "GET" });
    const silentFor = (query: (typeof reads)[number], error: unknown) => (query.meta?.inlineError as (error: unknown) => boolean)(error);
    assert.deepEqual(reads.map((query) => [query.queryKey[2], silentFor(query, query.state.error), silentFor(query, ended)]).sort(), [["legacy", true, false], ["quiet", true, true], ["tenant:user", true, false]]);
});
