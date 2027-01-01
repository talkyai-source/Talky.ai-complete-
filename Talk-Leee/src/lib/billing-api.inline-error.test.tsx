/**
 * B-04: a failed Billing read is shown once. Every Billing screen prints the
 * failure in place with a way to retry, so the app raises no pop-up for it (the
 * pop-up sat over the bell and menu buttons). An ended sign-in keeps the app's
 * own notice.
 */
import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";
import React from "react";
import { QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, waitFor } from "@testing-library/react";
import { api } from "@/lib/api";
import { ApiClientError } from "@/lib/http-client";
import { createAppQueryClient } from "@/lib/app-query-client";
import { notificationsStore } from "@/lib/notifications";
import { useBillingAdjustments, useBillingInvoice, useBillingInvoices, useBillingPlan, useBillingPlans, useBillingUsage, useDailyUsage, useOverageAlerts } from "@/lib/billing-api";
import { useReturnedTopupOrder, useTopupBalance, useTopupOrders, useTopupPackages } from "@/lib/topup-api";

const TENANT = "5d8c1a7e-2b3f-4c6a-9e0d-7a1b2c3d4e5f";
const ORDER = "0d5f8f2a-1b2c-4d3e-8f9a-0b1c2d3e4f5a";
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

/** Every read the Billing pages make, as the pages make them. */
function BillingReads() {
    useBillingPlan(`${TENANT}:person-one`);
    useBillingPlans(`${TENANT}:person-one`);
    useBillingUsage();
    useDailyUsage();
    useBillingInvoices();
    useBillingInvoice("inv-1");
    useBillingAdjustments();
    useOverageAlerts();
    useTopupPackages();
    useTopupBalance();
    useTopupOrders();
    useReturnedTopupOrder(ORDER);
    return null;
}

async function failEveryRead(status: number, code: string, message: string) {
    const paths: string[] = [];
    api.request = (async (options: { path: string }) => {
        paths.push(options.path);
        throw new ApiClientError({ status, code, message, url: options.path, method: "GET" });
    }) as typeof api.request;
    // No retries here: the app's retry waits are not what is under test.
    const client = createAppQueryClient(() => {});
    client.setDefaultOptions({ queries: { retry: false, gcTime: 0 } });
    render(<QueryClientProvider client={client}><BillingReads /></QueryClientProvider>);
    await waitFor(() => assert.equal(client.getQueryCache().getAll().filter((query) => query.state.status === "error").length, 12), { timeout: 10_000 });
    client.clear();
    return [...new Set(paths)].sort();
}

for (const [name, status, code, message] of [
    ["the billing service is unavailable (503)", 503, "server_error", "Server error"],
    ["a role without billing access (403)", 403, "forbidden", "Forbidden"],
    ["a refused request (400)", 400, "http_error", "Billing could not be read."],
] as Array<[string, number, string, string]>) {
    test(`all twelve Billing reads failing with ${name} raise no pop-up`, async () => {
        const paths = await failEveryRead(status, code, message);
        assert.equal(paths.length, 12, paths.join(", "));
        assert.deepEqual(popUps(), []);
    });
}

test("an ended sign-in on a Billing read still raises the app's notice", async () => {
    await failEveryRead(401, "unauthorized", "Unauthorized");
    assert.ok(popUps().length >= 1);
    assert.ok(popUps().every((line) => line.startsWith("Session expired")), popUps().join(" | "));
});
