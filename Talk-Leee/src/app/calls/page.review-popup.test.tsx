import React from "react";
import Module from "node:module";
import assert from "node:assert/strict";
import { afterEach, beforeEach, mock, test } from "node:test";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { sharedHttpClient } from "@/lib/api";
import type { HttpRequestOptions } from "@/lib/http-client";
import type { Call } from "@/lib/dashboard-api";

/*
 * Call history: when a call ends, the "Call review" popup opens by itself only
 * for a person who can save a review (calls:create). The list is the page's
 * own; the call list hook is answered here so a call can be made to end.
 */

const call = (status: string): Call => ({
    id: "cccccccc-cccc-4ccc-8ccc-cccccccccccc", campaign_id: "dddddddd-dddd-4ddd-8ddd-dddddddddddd", campaign_name: "Review popup check",
    lead_id: "", phone_number: "+15550001111", status, created_at: "2026-11-06T10:00:00.000Z",
});
let callsData: { calls: Call[]; complete: boolean } = { calls: [call("in_progress")], complete: true };
const refetch = async () => undefined;
const idle = { data: undefined, isLoading: false, isError: false };
const user = { id: "user-a", tenant_id: "tenant-a" };
let permissionResult = { isSuccess: true, data: { permissions: ["calls:read"] } };
const loader = Module as unknown as { _load: (id: string, ...args: unknown[]) => unknown };
const originalLoad = loader._load;
loader._load = function (id, ...args) {
    if (id.includes("components/layout/dashboard-layout")) return { DashboardLayout: ({ children }: { children: React.ReactNode }) => <main>{children}</main> };
    if (id.endsWith("components/calls/dial-again-button")) return { DialAgainButton: () => null };
    if (id.endsWith("components/calls/call-issues-banner")) return { CallIssuesBanner: () => null };
    if (id.endsWith("lib/auth-context")) return { useAuth: () => ({ user, isLoading: false }) };
    if (id.endsWith("lib/queries/inbound-queries")) return { useEffectivePermissions: () => permissionResult };
    if (id.endsWith("lib/api-hooks")) {
        return {
            useCalls: () => ({ data: callsData, isLoading: false, isError: false, refetch }),
            useCallSummary: () => idle,
            useCallTranscript: () => idle,
        };
    }
    return originalLoad.call(this, id, ...args);
};
let CallsPage: React.ComponentType;
try {
    // eslint-disable-next-line @typescript-eslint/no-require-imports -- scoped unrelated dependency stubs above
    CallsPage = require("./page").default;
} finally {
    loader._load = originalLoad;
}
if (!Element.prototype.scrollIntoView) Element.prototype.scrollIntoView = () => {};

let qc: QueryClient;
beforeEach(() => {
    callsData = { calls: [call("in_progress")], complete: true };
    localStorage.clear();
    window.history.replaceState({}, "", "/calls");
    mock.method(globalThis, "fetch", async () => { throw new Error("Unexpected external request"); });
    // The saved notes read ({ workflow: null }) and the popup's read of an earlier review (null: none yet).
    mock.method(sharedHttpClient(), "request", async (options: HttpRequestOptions) => (options.path.endsWith("/review") ? null : { workflow: null }));
    qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false, gcTime: 0 } } });
});
afterEach(() => { cleanup(); qc.clear(); mock.restoreAll(); localStorage.clear(); });

const page = () => <QueryClientProvider client={qc}><CallsPage /></QueryClientProvider>;
const popups = () => screen.queryAllByRole("dialog").filter((dialog) => (dialog.textContent ?? "").includes("Call review"));
const rowsShown = () => screen.getAllByRole("textbox", { name: "Notes for +15550001111" }).length > 0;

/** The page with one call in progress, then the same call ended. */
async function aCallEnds(permissions: string[]) {
    permissionResult = { isSuccess: true, data: { permissions } };
    const view = render(page());
    await waitFor(() => assert.equal(rowsShown(), true));
    assert.equal(popups().length, 0);
    callsData = { calls: [call("completed")], complete: true };
    view.rerender(page());
}

test("a call ends: the Call review popup opens for a person with calls:create", async () => {
    await aCallEnds(["calls:read", "calls:create"]);
    await waitFor(() => assert.equal(popups().length, 1));
    assert.match(popups()[0].textContent ?? "", /How did the AI handle the call with \+15550001111\?/);
    assert.equal(screen.getAllByRole("button", { name: "Maybe later" }).length, 1);
    await waitFor(() => assert.equal(screen.getAllByRole("button", { name: "Rate this conversation good" }).length, 1));
});

test("a call ends: no popup opens for a read-only member", async () => {
    await aCallEnds(["calls:read"]);
    await new Promise((resolve) => setTimeout(resolve, 150));
    assert.equal(popups().length, 0);
    assert.equal(screen.queryAllByRole("button", { name: "Maybe later" }).length, 0);
    // The page did take the ended call in: its row is still there.
    assert.equal(rowsShown(), true);
});
