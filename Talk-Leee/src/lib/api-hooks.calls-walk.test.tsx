import React from "react";
import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";
import { cleanup, waitFor } from "@testing-library/react";
import { dashboardApi, type Call } from "@/lib/dashboard-api";
import { renderWithQueryClient } from "@/test-utils/render";
import { CALL_HISTORY_MAX_CALLS, CALL_HISTORY_READ_SIZE, useCalls, type AllCalls } from "@/lib/api-hooks";

// The all-calls walk of Call History: how big each read is, and how it ends.
const original = dashboardApi.listCallsCursor;
let sizes: number[] = [];
let latest: AllCalls | undefined;

const makeCall = (id: string) => ({ id, campaign_id: "", lead_id: "", phone_number: "+15550001111", status: "completed", created_at: "2026-11-06T10:00:00.000Z" }) as Call;

function Probe({ pageSize }: { pageSize: number }) {
    const result = useCalls("tenant-a", pageSize);
    React.useEffect(() => { latest = result.data; });
    return null;
}

beforeEach(() => { sizes = []; latest = undefined; });
afterEach(() => { cleanup(); dashboardApi.listCallsCursor = original; });

test("the walk reads 100 calls per request whatever the page's display size", async () => {
    dashboardApi.listCallsCursor = async (_cursor: string | null, pageSize = 20) => {
        sizes.push(pageSize);
        return { calls: [makeCall("c-1")], nextCursor: null };
    };
    renderWithQueryClient(<Probe pageSize={50} />);
    await waitFor(() => assert.equal(latest?.complete, true));
    assert.equal(CALL_HISTORY_READ_SIZE, 100);
    assert.deepEqual(sizes, [100]);
});

test("a server that always has more stops after 50 pages: not complete, limited", async () => {
    let pages = 0;
    dashboardApi.listCallsCursor = async (cursor: string | null, pageSize = 20) => {
        pages += 1;
        sizes.push(pageSize);
        return { calls: Array.from({ length: 100 }, (_, i) => makeCall(`p${pages}-${i}`)), nextCursor: `cursor-${pages + 1}` };
    };
    renderWithQueryClient(<Probe pageSize={50} />);
    await waitFor(() => assert.equal(latest?.limited, true), { timeout: 20_000 });
    assert.equal(pages, 50);
    assert.equal(CALL_HISTORY_MAX_CALLS / CALL_HISTORY_READ_SIZE, 50);
    assert.equal(latest?.complete, false);
    assert.equal(latest?.calls.length, 5000);
    assert.equal(sizes.every((size) => size === 100), true);
});

test("a walk that ends is complete and not limited", async () => {
    dashboardApi.listCallsCursor = async (cursor: string | null) => (cursor === null
        ? { calls: [makeCall("a")], nextCursor: "next" }
        : { calls: [makeCall("b")], nextCursor: null });
    renderWithQueryClient(<Probe pageSize={50} />);
    await waitFor(() => assert.equal(latest?.complete, true));
    assert.equal(latest?.limited, false);
    assert.equal(latest?.calls.length, 2);
});
