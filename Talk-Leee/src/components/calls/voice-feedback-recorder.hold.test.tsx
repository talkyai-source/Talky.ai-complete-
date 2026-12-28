/**
 * Holding the microphone button: the button itself leaves the page the moment
 * recording begins, so the release and the slide are heard by the window, and
 * every recording that is not being held has a Stop button.
 */
import Module from "node:module";
import assert from "node:assert/strict";
import { afterEach, mock, test } from "node:test";
import React, { useState } from "react";
import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";

import { extendedApi } from "@/lib/extended-api";
import { renderWithQueryClient } from "@/test-utils/render";
import type { RecorderPhase, VoiceRecorderApi } from "@/components/calls/use-voice-recorder";

let calls: string[] = [];
/** Resolves the microphone permission; null means the browser answers at once. */
let allow: (() => void) | null = null;
let askPermission = false;

function useStubRecorder(): VoiceRecorderApi {
    const [phase, setPhase] = useState<RecorderPhase>("idle");
    return {
        phase, clip: null, levels: [], seconds: 0, error: null,
        start: async () => {
            calls.push("start");
            if (askPermission) {
                setPhase("starting");
                await new Promise<void>((resolve) => { allow = resolve; });
            }
            setPhase("recording");
        },
        stop: () => { calls.push("stop"); setPhase("idle"); },
        cancel: () => { calls.push("cancel"); setPhase("idle"); },
        discard: () => {}, clearError: () => {},
    };
}

const loader = Module as unknown as { _load: (id: string, ...args: unknown[]) => unknown };
const originalLoad = loader._load;
loader._load = function (id, ...args) {
    if (id.includes("components/calls/use-voice-recorder")) return { useVoiceRecorder: useStubRecorder };
    return originalLoad.call(this, id, ...args);
};
let VoiceFeedbackRecorder: React.ComponentType<{ callId: string }>;
try {
    // eslint-disable-next-line @typescript-eslint/no-require-imports -- synchronous scoped boundary stub above
    VoiceFeedbackRecorder = require("./voice-feedback-recorder").VoiceFeedbackRecorder;
} finally {
    loader._load = originalLoad;
}

let now = 1_000_000;
afterEach(() => { cleanup(); mock.restoreAll(); calls = []; allow = null; askPermission = false; });

const pointer = (type: string, clientX = 200) => new MouseEvent(type, { bubbles: true, clientX });
const stopButton = () => screen.queryByRole("button", { name: "Stop" });

async function press() {
    mock.method(extendedApi, "getCallFeedback", async () => null);
    mock.method(Date, "now", () => now);
    renderWithQueryClient(<VoiceFeedbackRecorder callId="call-1" />);
    const mic = await screen.findByRole("button", { name: "Hold to record feedback" });
    await act(async () => { fireEvent(mic, pointer("pointerdown")); });
    assert.deepEqual(calls, ["start"]);
}

test("letting go after holding stops the recording", async () => {
    await press();
    now += 3_000;
    await act(async () => { fireEvent(window, pointer("pointerup")); });
    assert.deepEqual(calls, ["start", "stop"]);
});

test("sliding left while holding throws the recording away, and letting go afterwards does nothing more", async () => {
    await press();
    now += 1_000;
    await act(async () => { fireEvent(window, pointer("pointermove", 150)); });
    assert.deepEqual(calls, ["start"], "a short slide does not cancel");
    await act(async () => { fireEvent(window, pointer("pointermove", 110)); });
    await act(async () => { fireEvent(window, pointer("pointerup", 110)); });
    assert.deepEqual(calls, ["start", "cancel"]);
});

test("a tap records hands-free and shows a Stop button", async () => {
    await press();
    now += 100;
    await act(async () => { fireEvent(window, pointer("pointerup")); });
    assert.deepEqual(calls, ["start"]);
    await act(async () => { fireEvent.click(stopButton()!); });
    assert.deepEqual(calls, ["start", "stop"]);
});

test("letting go to answer the browser's microphone question leaves a recording with a Stop button", async () => {
    askPermission = true;
    await press();
    now += 5_000;
    await act(async () => { fireEvent(window, pointer("pointerup")); });
    await act(async () => { allow!(); });
    assert.deepEqual(calls, ["start"]);
    assert.equal(stopButton() !== null, true);
});

test("the keyboard can record too: Enter on the button starts hands-free", async () => {
    mock.method(extendedApi, "getCallFeedback", async () => null);
    renderWithQueryClient(<VoiceFeedbackRecorder callId="call-1" />);
    const mic = await screen.findByRole("button", { name: "Hold to record feedback" });
    // A key press on a button reaches the page as a click with no pointer behind it.
    await act(async () => { fireEvent.click(mic, { detail: 0 }); });
    assert.deepEqual(calls, ["start"]);
    assert.equal(stopButton() !== null, true);
});

test("recording a new note over a saved one shows a Stop button", async () => {
    mock.method(extendedApi, "getCallFeedback", async () => ({
        id: "note-1", call_id: "call-1", duration_seconds: 4, mime_type: "audio/webm", transcript: "Good call", transcript_status: "completed",
        transcript_error: null, created_at: "2026-11-06T12:00:00Z", updated_at: "2026-11-06T12:00:00Z",
    }) as never);
    renderWithQueryClient(<VoiceFeedbackRecorder callId="call-1" />);
    fireEvent.click(await screen.findByRole("button", { name: /record (again|a new)|replace/i }));
    fireEvent.click(await screen.findByRole("button", { name: "Record a new note" }));
    await waitFor(() => assert.deepEqual(calls, ["start"]));
    assert.equal(stopButton() !== null, true);
});
