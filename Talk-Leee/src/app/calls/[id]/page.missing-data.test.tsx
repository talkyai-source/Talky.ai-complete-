/**
 * Call page: a call that has ended without a recording or a summary says so.
 * Before, both cards were left out and nothing told the person they are missing.
 * Same boundary stubs as page.caller-gave.test.tsx.
 */
import Module from "node:module";
import assert from "node:assert/strict";
import { afterEach, beforeEach, mock, test } from "node:test";
import React from "react";
import { cleanup, render } from "@testing-library/react";

type Q = Record<string, unknown>;
let callState: Q = {};
let transcriptState: Q = {};
const call = {
    id: "call-1", status: "completed", direction: "inbound", phone_number: "+447400123456", to_number: "+442079460999",
    created_at: "2026-01-01T00:00:00Z", duration_seconds: 65, outcome: "no_answer",
};

const loader = Module as unknown as { _load: (id: string, ...args: unknown[]) => unknown };
const originalLoad = loader._load;
const nothing = () => null;
loader._load = function (id, ...args) {
    // The call page now saves notes through this hook and reads lead details with useQuery; neither is under test here.
    if (id.endsWith("lib/use-call-history-workflow")) return { useCallHistoryWorkflow: () => ({ workflow: {}, update: () => {}, retry: () => {}, busy: false, failed: false, backupUnavailable: false }) };
    if (id === "@tanstack/react-query") return { ...(originalLoad.call(this, id, ...args) as object), useQuery: () => ({ data: undefined }) };
    if (id.includes("lib/auth-context")) return { useAuth: () => ({ user: { id: "user-1", tenant_id: "tenant-1" } }) };
    if (id === "next/navigation") return { useParams: () => ({ id: "call-1" }), useRouter: () => ({ push: () => {}, back: () => {} }) };
    if (id.includes("components/layout/dashboard-layout")) return { DashboardLayout: ({ children }: { children: React.ReactNode }) => <>{children}</> };
    if (id.includes("components/calls/voice-feedback-recorder")) return { VoiceFeedbackRecorder: nothing };
    if (id.includes("components/calls/conversation-review-panel")) return { ConversationReviewPanel: nothing };
    if (id.includes("components/calls/lead-details-panel")) return { LeadDetailsPanel: nothing };
    if (id.includes("lib/queries/inbound-queries")) return { useEffectivePermissions: () => ({ isSuccess: true, isError: false, data: { permissions: [] } }) };
    if (id.endsWith("lib/api-hooks")) return { useCall: () => callState, useCallTranscript: () => transcriptState };
    return originalLoad.call(this, id, ...args);
};
let Page: React.ComponentType;
try {
    // eslint-disable-next-line @typescript-eslint/no-require-imports -- synchronous scoped boundary stubs above
    Page = require("./page").default;
} finally {
    loader._load = originalLoad;
}

const originalRequestAnimationFrame = window.requestAnimationFrame;
const originalCancelAnimationFrame = window.cancelAnimationFrame;
const originalScrollTo = window.Element.prototype.scrollTo;
beforeEach(() => {
    window.requestAnimationFrame = (callback) => window.setTimeout(() => callback(performance.now()), 0);
    window.cancelAnimationFrame = (handle) => window.clearTimeout(handle);
    window.Element.prototype.scrollTo = () => {};
});
afterEach(() => {
    cleanup(); mock.restoreAll(); callState = {}; transcriptState = {};
    window.requestAnimationFrame = originalRequestAnimationFrame;
    window.cancelAnimationFrame = originalCancelAnimationFrame;
    window.Element.prototype.scrollTo = originalScrollTo;
});

function mount(extra: Q) {
    callState = { data: { ...call, ...extra }, isLoading: false, isError: false };
    transcriptState = { data: { turns: [] }, isLoading: false, isError: false, error: null, refetch: () => {} };
    return render(<Page />);
}


const missing = (container: HTMLElement, name: string) => container.querySelector(`[data-testid="call-${name}-missing"]`)?.textContent ?? null;

test("an ended call with no recording and no summary says both are missing", () => {
    const { container } = mount({ status: "completed", recording_id: null, summary: undefined });
    assert.equal(missing(container, "recording"), "No recording for this call.");
    assert.equal(missing(container, "summary"), "No summary available");
});

test("a failed call says the same", () => {
    const { container } = mount({ status: "failed", outcome: "failed", duration_seconds: 0 });
    assert.equal(missing(container, "recording"), "No recording for this call.");
    assert.equal(missing(container, "summary"), "No summary available");
});

test("a call with a recording and a summary shows them and no missing line", () => {
    const { container } = mount({ status: "completed", recording_id: "rec-1", summary: "Wants a quote" });
    assert.equal(missing(container, "recording"), null);
    assert.equal(missing(container, "summary"), null);
    assert.equal((container.textContent ?? "").includes("Wants a quote"), true);
});

test("a call still in progress does not say anything is missing yet", () => {
    for (const status of ["in_progress", "ringing", "in_call"]) {
        const { container } = mount({ status, recording_id: null, summary: undefined });
        assert.equal(missing(container, "recording"), null, status);
        assert.equal(missing(container, "summary"), null, status);
        cleanup();
    }
});

test("M-04: the Download and Print row wraps under Back on a narrow screen instead of running off it", () => {
    const { container } = mount({ status: "completed", recording_id: "rec-1", summary: "Wants a quote" });
    const actions = container.querySelector<HTMLElement>("[data-call-detail-actions]");
    assert.equal(actions !== null, true);
    assert.equal(actions!.className.split(/\s+/).includes("flex-wrap"), true);
    assert.equal(actions!.parentElement!.className.split(/\s+/).includes("flex-wrap"), true);
    assert.equal((actions!.textContent ?? "").includes("Print"), true);
});
