/**
 * Call History list: when a recording cannot be played, the row says so.
 * Before, the button went back to idle and nothing was shown.
 * Same boundary stubs as page.caller-gave.test.tsx.
 */
import Module from "node:module";
import assert from "node:assert/strict";
import { afterEach, beforeEach, mock, test } from "node:test";
import React from "react";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";

import { dashboardApi, type Call } from "@/lib/dashboard-api";
import { extendedApi } from "@/lib/extended-api";
import { renderWithQueryClient } from "@/test-utils/render";

const loader = Module as unknown as { _load: (id: string, ...args: unknown[]) => unknown };
const originalLoad = loader._load;
const nothing = () => null;
loader._load = function (id, ...args) {
    if (id.includes("components/layout/dashboard-layout")) return { DashboardLayout: ({ children }: { children: React.ReactNode }) => <>{children}</> };
    if (id.includes("components/calls/call-issues-banner")) return { CallIssuesBanner: nothing };
    if (id.includes("components/calls/dial-again-button")) return { DialAgainButton: nothing };
    if (id.includes("lib/queries/inbound-queries")) return { useEffectivePermissions: () => ({ isSuccess: true, isError: false, data: { permissions: ["recordings:read", "calls:read"] } }) };
    if (id.endsWith("lib/auth-context")) return { useAuth: () => ({ user: { id: "user-a", tenant_id: "tenant-a" } }) };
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
const base = {
    campaign_id: "camp-1", campaign_name: "Main campaign", lead_id: "", status: "completed", duration_seconds: 30,
    created_at: "2026-01-01T00:00:00Z", direction: "outbound",
};
const given = { ...base, id: "call-1", phone_number: "+447400000001", to_number: "+447400000001", captured_email: "gave@example.com", captured_phone: "+923085397539" } as Call;
const none = { ...base, id: "call-2", phone_number: "+447400000002", to_number: "+447400000002", captured_email: null, captured_phone: null } as Call;
type Listing = Awaited<ReturnType<typeof dashboardApi.listCallsCursor>>;

const originalRequestAnimationFrame = window.requestAnimationFrame;
const originalCancelAnimationFrame = window.cancelAnimationFrame;
const originalPause = window.HTMLMediaElement.prototype.pause;
const originalScrollIntoView = window.Element.prototype.scrollIntoView;
beforeEach(() => {
    window.history.replaceState(null, "", "/calls");
    window.requestAnimationFrame = (callback) => window.setTimeout(() => callback(performance.now()), 0);
    window.cancelAnimationFrame = (handle) => window.clearTimeout(handle);
    window.HTMLMediaElement.prototype.pause = () => {};
    window.Element.prototype.scrollIntoView = () => {};
});
afterEach(() => {
    cleanup();
    mock.restoreAll();
    window.requestAnimationFrame = originalRequestAnimationFrame;
    window.cancelAnimationFrame = originalCancelAnimationFrame;
    window.HTMLMediaElement.prototype.pause = originalPause;
    window.Element.prototype.scrollIntoView = originalScrollIntoView;
    window.history.replaceState(null, "", "/");
});


const recorded = { ...given, recording_id: "rec-1" } as Call;

async function mount() {
    mock.method(dashboardApi, "listCallsCursor", async () => ({ calls: [recorded, none], nextCursor: null } as Listing));
    renderWithQueryClient(<Page />);
    await waitFor(() => assert.equal(document.querySelectorAll('[data-call-grid="row"]').length === 2, true), { timeout: SLOW });
}

test("a recording that cannot be fetched says 'Couldn't play this recording.' in its row", async () => {
    const fetched = mock.method(extendedApi, "fetchRecordingPlaybackBlob", async () => { throw new Error("Recording file is missing."); });
    await mount();
    assert.equal(screen.queryByTestId("call-play-error"), null);
    fireEvent.click(screen.getAllByRole("button", { name: "Play recording" })[0]);
    const line = await screen.findByTestId("call-play-error", undefined, { timeout: SLOW });
    assert.equal(line.textContent, "Couldn't play this recording.");
    assert.equal(line.getAttribute("role"), "alert");
    assert.deepEqual(fetched.mock.calls[0].arguments, ["rec-1"]);
    // Only the row whose recording failed carries the line.
    assert.equal(screen.getAllByTestId("call-play-error").length, 1);
});

test("pressing Play again clears the line while the recording is fetched again", async () => {
    let attempt = 0;
    let release!: () => void;
    mock.method(extendedApi, "fetchRecordingPlaybackBlob", async () => {
        attempt += 1;
        if (attempt === 1) throw new Error("Recording file is missing.");
        await new Promise<void>((resolve) => { release = resolve; });
        throw new Error("still missing");
    });
    await mount();
    fireEvent.click(screen.getAllByRole("button", { name: "Play recording" })[0]);
    await screen.findByTestId("call-play-error", undefined, { timeout: SLOW });
    fireEvent.click(screen.getAllByRole("button", { name: "Play recording" })[0]);
    await waitFor(() => assert.equal(screen.queryByTestId("call-play-error"), null));
    release();
    await screen.findByTestId("call-play-error", undefined, { timeout: SLOW });
});

test("M-01: on a phone card the lead-type list may move under the number, so the number keeps room to be read in full", async () => {
    mock.method(extendedApi, "fetchRecordingPlaybackBlob", async () => { throw new Error("unused"); });
    await mount();
    const heads = Array.from(document.querySelectorAll<HTMLElement>("[data-call-card-head]"));
    assert.equal(heads.length, 2);
    for (const head of heads) {
        assert.equal(head.className.split(/\s+/).includes("flex-wrap"), true);
        const numberSide = head.firstElementChild as HTMLElement;
        const classes = numberSide.className.split(/\s+/);
        // 11rem holds the icon and a full international number; min-w-0 let the list squeeze it to "+4420…".
        assert.equal(classes.includes("min-w-[11rem]"), true);
        assert.equal(classes.includes("min-w-0"), false);
        assert.equal((numberSide.textContent ?? "").includes("+44740000000"), true);
    }
});
