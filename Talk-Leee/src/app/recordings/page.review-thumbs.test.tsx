/**
 * C2 — Recordings shows feedback controls only to someone who can save a review
 * (getReviewCapabilities(...).canWrite: calls:create, or platform:admin).
 * Loading or unreadable permissions show no feedback controls. The feedback bar is the
 * real one; only the page's surroundings are replaced.
 */
import Module from "node:module";
import assert from "node:assert/strict";
import { afterEach, beforeEach, mock, test } from "node:test";
import React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { sharedHttpClient } from "@/lib/api";
import { extendedApi } from "@/lib/extended-api";

type Q = { isSuccess?: boolean; isLoading?: boolean; isPending?: boolean; isError?: boolean; error?: unknown; data?: { permissions: string[] }; refetch?: () => void };
let permissions: Q = {};
const loader = Module as unknown as { _load: (id: string, ...args: unknown[]) => unknown };
const originalLoad = loader._load;
const nothing = () => null;
loader._load = function (id, ...args) {
    if (id.includes("components/layout/dashboard-layout")) return { DashboardLayout: ({ children }: { children: React.ReactNode }) => <>{children}</> };
    if (id.includes("components/recordings/recording-media-controls")) return { RecordingMediaControls: nothing };
    if (id.includes("lib/auth-context")) return { useAuth: () => ({ user: { id: "user-1", tenant_id: "tenant-1" } }) };
    if (id.includes("lib/queries/inbound-queries")) return { useEffectivePermissions: () => permissions };
    return originalLoad.call(this, id, ...args);
};
let Page: React.ComponentType;
try {
    // eslint-disable-next-line @typescript-eslint/no-require-imports -- synchronous scoped boundary stubs above
    Page = require("./page").default;
} finally {
    loader._load = originalLoad;
}

const SLOW = 15_000;
const NUMBER = "+447400123001";
let qc: QueryClient;
let listed = 0;

beforeEach(() => {
    listed = 0;
    mock.method(extendedApi, "listRecordings", async () => {
        listed += 1;
        return {
            items: [{ id: "rec-1", call_id: "call-00000001", phone_number: NUMBER, created_at: "2026-01-01T00:00:00Z", duration_seconds: 65, file_size_bytes: 1000, status: "ready", legal_hold: false }],
            total: 1, page: 1, page_size: 20,
        } as never;
    });
    // GET /calls/{id}/review: no earlier review.
    mock.method(sharedHttpClient(), "request", async () => null);
    qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false, gcTime: 0 } } });
});
afterEach(() => { cleanup(); qc.clear(); mock.restoreAll(); permissions = {}; });

const show = () => render(<QueryClientProvider client={qc}><Page /></QueryClientProvider>);
const thumbCount = () => screen.queryAllByRole("button", { name: /conversation (good|poor)|^Rated (good|poor)/ }).length;
const listShown = () => screen.queryByText(NUMBER) !== null;
const pause = () => new Promise((resolve) => setTimeout(resolve, 80));
const granted = (...names: string[]): Q => ({ isSuccess: true, data: { permissions: names } });

const assertNoFeedback = () => {
    assert.equal(thumbCount(), 0);
    assert.equal(screen.queryByRole("group", { name: "Rate how the agent handled this call" }), null);
    assert.equal(screen.queryAllByRole("button", { name: "Record a voice note" }).length, 0, "Record a voice note");
    assert.equal(screen.queryAllByRole("button", { name: "Write feedback" }).length, 0, "Write feedback");
    assert.equal(screen.queryByRole("textbox", { name: "Written feedback about this call" }), null);
    assert.equal(screen.queryByRole("button", { name: /^Record$/ }), null);
};

test("C2: a read-only member (no calls:create) sees no feedback buttons or panels", async () => {
    permissions = granted("recordings:read", "calls:read");
    show();
    await waitFor(() => assert.equal(listShown(), true), { timeout: SLOW });
    assertNoFeedback();
});

for (const [who, names] of [
    ["a member with calls:create", ["recordings:read", "calls:read", "calls:create"]],
    ["a platform admin", ["platform:admin"]],
] as const) {
    test(`C2: ${who} sees the feedback buttons`, async () => {
        permissions = granted(...names);
        show();
        await waitFor(() => assert.equal(listShown(), true), { timeout: SLOW });
        await waitFor(() => assert.equal(thumbCount(), 2), { timeout: SLOW });
        assert.equal(screen.getAllByRole("button", { name: "Record a voice note" }).length, 1);
        assert.equal(screen.getAllByRole("button", { name: "Write feedback" }).length, 1);
    });
}

test("C2: while permissions are loading there are no feedback buttons or panels", async () => {
    permissions = { isLoading: true, isPending: true };
    show();
    await pause();
    assertNoFeedback();
    assert.equal(listed, 0);
});

test("C2: when permissions cannot be read there are no feedback buttons or panels", async () => {
    permissions = { isError: true, error: new Error("down"), refetch: () => {} };
    show();
    await pause();
    assertNoFeedback();
    assert.equal(screen.queryByText("Recording permissions could not be verified. Please refresh and try again.") !== null, true);
});
