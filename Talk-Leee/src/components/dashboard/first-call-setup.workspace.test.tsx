/**
 * The setup card's plan read belongs to one workspace and one person, as on
 * the Billing page: after a workspace switch the card never shows the steps
 * of the workspace that was left.
 */
import assert from "node:assert/strict";
import Module from "node:module";
import { afterEach, test } from "node:test";
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { api } from "@/lib/api";
import { ApiClientError } from "@/lib/http-client";

type Person = { id: string; email: string; role: string; tenant_id?: string | null };
let signedIn: Person | null = null;

const loader = Module as unknown as { _load: (id: string, ...args: unknown[]) => unknown };
const originalLoad = loader._load;
loader._load = function (id, ...args) {
    if (id.endsWith("lib/auth-context")) return { useAuth: () => ({ user: signedIn }), useSignedInUser: () => signedIn };
    return originalLoad.call(this, id, ...args);
};
let FirstCallSetup: React.ComponentType;
try {
    // eslint-disable-next-line @typescript-eslint/no-require-imports -- synchronous scoped boundary stub above
    ({ FirstCallSetup } = require("./first-call-setup"));
} finally {
    loader._load = originalLoad;
}

const original = { request: api.request };
const clients: QueryClient[] = [];
afterEach(() => { cleanup(); api.request = original.request; signedIn = null; clients.splice(0).forEach((client) => client.clear()); });

const PLAN_STEP = "Choose your plan";
const subscription = (planId: string) => ({
    status: "active", plan_id: planId, plan_name: "Example", cancel_at_period_end: false,
    minutes_state: "known", minutes_allocated: 300, minutes_used: 0, minutes_remaining: 300,
});
const person = (tenant: string, id: string): Person => ({ id, email: `${id}@example.test`, role: "user", tenant_id: tenant });
const stepTitles = () => Array.from(document.querySelectorAll("ol > li a")).map((link) => link.textContent ?? "");
const planReads = (client: QueryClient) => client.getQueryCache().getAll().filter((query) => query.queryKey[1] === "plan").map((query) => query.queryKey.slice(2));

function mount(answers: Array<() => Promise<unknown>>) {
    // The app's cache keeps an answer after the card is gone, so the default cache time is used here.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    clients.push(client);
    let reads = 0;
    api.request = (async (options: { path: string }) => {
        if (options.path === "/billing/subscription") return answers[reads++]();
        return { ready: true, reason_code: "own_trunk" };
    }) as typeof api.request;
    const ui = () => <QueryClientProvider client={client}><FirstCallSetup /></QueryClientProvider>;
    const view = render(ui());
    return { client, reads: () => reads, again: () => view.rerender(ui()) };
}

test("a workspace switch reads the plan again and never shows the other workspace's steps", async () => {
    let answerSecond: (value: unknown) => void = () => undefined;
    signedIn = person("workspace-one", "person-one");
    const view = mount([
        async () => subscription("appsumo-tier-1"),
        () => new Promise((resolve) => { answerSecond = resolve; }),
    ]);
    await waitFor(() => assert.equal(stepTitles().length, 5));
    assert.equal(stepTitles().includes(PLAN_STEP), false);

    // The same person opens a workspace on a normal plan; its answer has not arrived.
    signedIn = person("workspace-two", "person-one");
    view.again();
    await waitFor(() => assert.equal(view.reads(), 2));
    assert.deepEqual(stepTitles(), [], "the first workspace's five steps are not shown for the second workspace");
    assert.equal(screen.queryByRole("heading", { name: "Prepare your first campaign" }), null);

    answerSecond(subscription("starter"));
    await waitFor(() => assert.equal(stepTitles().length, 6));
    assert.equal(stepTitles()[0], PLAN_STEP);
    assert.deepEqual(planReads(view.client).sort(), [["workspace-one:person-one", "quiet"], ["workspace-two:person-one", "quiet"]]);
});

test("another person in the same workspace has their own read", async () => {
    signedIn = person("workspace-one", "person-one");
    const view = mount([async () => subscription("appsumo-tier-1"), async () => subscription("appsumo-tier-1")]);
    await waitFor(() => assert.equal(stepTitles().length, 5));
    signedIn = person("workspace-one", "person-two");
    view.again();
    await waitFor(() => assert.equal(view.reads(), 2));
    await waitFor(() => assert.equal(stepTitles().length, 5));
    assert.deepEqual(planReads(view.client).sort(), [["workspace-one:person-one", "quiet"], ["workspace-one:person-two", "quiet"]]);
});

test("the dashboard's read and the Billing page's read of one workspace are separate entries", async () => {
    signedIn = person("workspace-one", "person-one");
    // eslint-disable-next-line @typescript-eslint/no-require-imports -- loaded after the stub, like the card
    const { useBillingPlan } = require("@/lib/billing-api") as typeof import("@/lib/billing-api");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    clients.push(client);
    api.request = (async (options: { path: string }) => options.path === "/billing/subscription" ? subscription("starter") : { ready: true, reason_code: "own_trunk" }) as typeof api.request;
    function BillingRead() { useBillingPlan("workspace-one:person-one"); return null; }
    render(<QueryClientProvider client={client}><BillingRead /><FirstCallSetup /></QueryClientProvider>);
    await waitFor(() => assert.equal(stepTitles().length, 6));
    const entries = client.getQueryCache().getAll().filter((query) => query.queryKey[1] === "plan");
    // Two entries with different rules: the dashboard's read is silent even for an ended sign-in, the Billing page's is not.
    const ended = new ApiClientError({ status: 401, code: "unauthorized", message: "Unauthorized", url: "/billing/subscription", method: "GET" });
    assert.deepEqual(entries.map((query) => [query.queryKey.slice(2).join("|"), (query.meta?.inlineError as (error: unknown) => boolean)(ended)]).sort(), [
        ["workspace-one:person-one", false],
        ["workspace-one:person-one|quiet", true],
    ]);
});
