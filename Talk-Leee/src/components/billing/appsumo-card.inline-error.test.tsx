/**
 * A failed license read is shown once. The AppSumo card on Billing and the
 * /appsumo page both print the failure in place with a way to retry, so the
 * app raises no pop-up for it. An ended sign-in keeps the app's own notice.
 */
import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";
import React from "react";
import { QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { api } from "@/lib/api";
import { ApiClientError } from "@/lib/http-client";
import { createAppQueryClient } from "@/lib/app-query-client";
import { notificationsStore } from "@/lib/notifications";
import { DealBillingCard } from "@/components/billing/appsumo-card";

const TENANT = "5d8c1a7e-2b3f-4c6a-9e0d-7a1b2c3d4e5f";
const SCOPE = `${TENANT}:person-one`;
const original = { request: api.request };
const popUps = () => notificationsStore.getSnapshot().toasts.map((toast) => `${toast.title}: ${toast.message}`);

beforeEach(() => {
    window.localStorage.clear();
    notificationsStore.setIdentity(null);
    notificationsStore.setIdentity({ tenantId: TENANT, userId: "person-one" });
});
afterEach(() => {
    cleanup();
    api.request = original.request;
    notificationsStore.setIdentity(null);
    window.localStorage.clear();
});

function failure(status: number, code: string, message: string) {
    return new ApiClientError({ status, code, message, url: "/billing/appsumo", method: "GET" });
}

async function mountWith(error: Error) {
    let reads = 0;
    api.request = (async (options: { path: string }) => {
        if (options.path === "/billing/appsumo") { reads += 1; throw error; }
        return {};
    }) as typeof api.request;
    const client = createAppQueryClient(() => {});
    render(<QueryClientProvider client={client}><DealBillingCard scope={SCOPE} /></QueryClientProvider>);
    await waitFor(() => assert.equal(screen.queryByRole("alert") !== null, true));
    await waitFor(() => assert.equal(client.isFetching(), 0));
    return { client, reads: () => reads };
}

for (const [name, error] of [
    ["the license service is unavailable (503)", failure(503, "license_unavailable", "License details are temporarily unavailable.")],
    ["a server error (500)", failure(500, "server_error", "Internal error")],
    ["the license cannot be matched (409)", failure(409, "deal_unavailable", "Your license could not be matched to the workspace plan. Contact support.")],
    ["no billing access (403)", failure(403, "forbidden", "Forbidden")],
] as Array<[string, Error]>) {
    test(`a failed license read (${name}) is shown in the card and raises no pop-up`, async () => {
        const view = await mountWith(error);
        assert.equal(screen.getByRole("alert").textContent !== "", true);
        assert.equal(screen.getByRole("button", { name: "Check again" }) !== null, true);
        assert.deepEqual(popUps(), [], "the card's own message is the only one");
        view.client.clear();
    });
}

test("an ended sign-in during the license read still raises the app's notice", async () => {
    const view = await mountWith(failure(401, "unauthorized", "Authorization required"));
    assert.deepEqual(popUps(), ["Session expired: Please log in again."]);
    view.client.clear();
});
