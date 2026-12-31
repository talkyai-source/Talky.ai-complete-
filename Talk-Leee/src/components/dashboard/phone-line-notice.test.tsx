import assert from "node:assert/strict";
import { afterEach, mock, test } from "node:test";
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { api } from "@/lib/api";
import { FirstCallSetup } from "@/components/dashboard/first-call-setup";

const clients: QueryClient[] = [];
afterEach(() => { cleanup(); mock.restoreAll(); clients.splice(0).forEach((client) => client.clear()); });

const HEADING = "Your account can't make outbound calls yet.";
const NO_LINE = "No phone line is ready to dial out. Connect or switch on a line in Settings → Telephony.";

/** The panel a new customer sees, with the server's answer about the outbound line. */
async function mount(answer: () => Promise<unknown>) {
    const reads: string[] = [];
    mock.method(api, "request", async (options: { path: string }) => { reads.push(options.path); return answer(); });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    clients.push(client);
    render(<QueryClientProvider client={client}><FirstCallSetup /></QueryClientProvider>);
    // The panel also reads the plan (first-call-setup.plan.test.tsx); here that read gets the same answer and is not what is tested.
    await waitFor(() => assert.deepEqual([...reads].sort(), ["/billing/subscription", "/telephony/sip/trunks/outbound-route"]));
    await waitFor(() => assert.equal(client.isFetching(), 0));
}

test("a new customer without a working line is told so, with the server's reason and the way to Settings", async () => {
    await mount(async () => ({ ready: false, reason_code: "no_ready_trunk", reason: NO_LINE }));
    await waitFor(() => assert.equal(screen.queryByText(HEADING) !== null, true));
    const notice = screen.getByRole("status");
    assert.equal(notice.textContent?.includes(NO_LINE), true);
    assert.equal(screen.getByRole("link", { name: "Open Settings" }).getAttribute("href")?.replace(/\/$/, ""), "/settings");
    assert.equal(screen.queryByRole("heading", { name: "Prepare your first campaign" }) !== null, true, "the steps stay");
});

test("a ready line, a cloud provider account and an unreadable check show no notice", async () => {
    const answers: Array<() => Promise<unknown>> = [
        async () => ({ ready: true, reason_code: "own_trunk", caller_id: "+441234567890" }),
        async () => ({ ready: true, reason_code: "sip_not_required" }),
        async () => { throw new Error("503"); },
        async () => ({}),
    ];
    for (const answer of answers) {
        await mount(answer);
        assert.equal(screen.queryByRole("status") === null, true);
        cleanup();
        mock.restoreAll();
    }
});
