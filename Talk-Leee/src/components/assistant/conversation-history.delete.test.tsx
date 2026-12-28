/** Deleting a saved assistant conversation asks first, and the button can be found without a mouse. */
import assert from "node:assert/strict";
import { afterEach, mock, test } from "node:test";
import React from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { ConversationHistory } from "@/components/assistant/conversation-history";
import { api } from "@/lib/api";

afterEach(() => { cleanup(); mock.restoreAll(); });

async function mount() {
    const sent: string[] = [];
    mock.method(api, "request", async (call: { path: string; method: string }) => {
        if (call.method !== "GET") sent.push(`${call.method} ${call.path}`);
        return { conversations: [{ id: "c-1", title: "October numbers", message_count: 4, last_message_at: "2026-11-06T12:00:00Z" }] };
    });
    render(<ConversationHistory activeId={null} onOpen={() => {}} />);
    await screen.findByText("October numbers");
    return sent;
}
const bin = () => screen.getByRole("button", { name: "Delete conversation" });

test("the bin button is visible without a mouse over the row", async () => {
    await mount();
    assert.doesNotMatch(bin().className, /(^|\s)opacity-0/);
});

test("the bin asks first; Keep sends nothing and Delete sends one delete", async () => {
    const sent = await mount();
    fireEvent.click(bin());
    assert.deepEqual(sent, [], "nothing is deleted by the first press");
    assert.equal(screen.queryByText("Delete this conversation?") !== null, true);
    fireEvent.click(screen.getByRole("button", { name: "Keep" }));
    assert.equal(screen.queryByText("Delete this conversation?") === null, true);
    assert.deepEqual(sent, []);

    fireEvent.click(bin());
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => assert.equal(screen.queryByText("October numbers") === null, true));
    assert.deepEqual(sent, ["DELETE /assistant/conversations/c-1"]);
});
