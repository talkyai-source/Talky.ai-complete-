/**
 * FX1a Task 6.2 — a failed devices read shows only the shared ErrorState with
 * Retry, without "No active devices".
 */
import assert from "node:assert/strict";
import { afterEach, mock, test } from "node:test";
import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import DeviceList from "@/components/auth/device-list";
import { api } from "@/lib/api";

const SLOW = 15_000;
afterEach(() => { cleanup(); mock.restoreAll(); });

const shown = (text: string | RegExp) => screen.queryByText(text) !== null;

test("a failed devices read shows the server's message with Retry and never 'No active devices'", async () => {
    let fail = true;
    const read = mock.method(api, "getActiveSessions", async () => {
        if (fail) throw new Error("Sessions could not be read.");
        return { sessions: [] };
    });
    render(<DeviceList token="" />);
    await waitFor(() => assert.equal(shown("Sessions could not be read."), true), { timeout: SLOW });
    assert.equal(shown("Something went wrong"), true, "the shared ErrorState");
    assert.equal(shown("No active devices"), false);
    assert.equal(shown("Active Devices"), false, "only the error state is shown");

    fail = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => assert.equal(shown("No active devices"), true), { timeout: SLOW });
    assert.equal(read.mock.callCount(), 2);
    assert.equal(shown("Sessions could not be read."), false);
});

test("a successful empty devices read still says 'No active devices'", async () => {
    mock.method(api, "getActiveSessions", async () => ({ sessions: [] }));
    render(<DeviceList token="" />);
    await waitFor(() => assert.equal(shown("No active devices"), true), { timeout: SLOW });
    assert.equal(screen.queryByRole("button", { name: "Retry" }) === null, true);
});

const session = (id: string, extra: Record<string, unknown> = {}) => ({
    id, device_name: `Laptop ${id}`, ip_address: "192.0.2.1", user_agent: "", is_current: false, created_at: "2026-11-06T12:00:00Z", last_active_at: "2026-11-06T12:00:00Z", ...extra,
});

test("a failed sign-out is no longer shown once the next one worked", async () => {
    let fail = true;
    mock.method(api, "getActiveSessions", async () => ({ sessions: [session("here", { is_current: true }), session("two")] }) as never);
    mock.method(api, "revokeSession", async () => { if (fail) throw new Error("That device could not be signed out."); return {} as never; });
    render(<DeviceList token="" />);
    const signOut = async () => fireEvent.click(await screen.findByRole("button", { name: /^Logout from/ }, { timeout: SLOW }));
    await signOut();
    await waitFor(() => assert.equal(shown("That device could not be signed out."), true), { timeout: SLOW });
    fail = false;
    await signOut();
    await waitFor(() => assert.equal(screen.queryAllByText(/Last active/).length, 1), { timeout: SLOW });
    assert.equal(shown("That device could not be signed out."), false);
});

test("signing out all others when one fails lists the devices that are still signed in", async () => {
    const left = new Set(["two", "three"]);
    mock.method(api, "getActiveSessions", async () => ({ sessions: [session("here", { is_current: true }), ...Array.from(left, (id) => session(id))] }) as never);
    mock.method(api, "revokeSession", async (id: string) => { if (id === "three") throw new Error("refused"); left.delete(id); return {} as never; });
    render(<DeviceList token="" />);
    await waitFor(() => assert.equal(screen.queryAllByText(/Last active/).length, 3), { timeout: SLOW });
    fireEvent.click(screen.getAllByRole("button").find((button) => /all/i.test(button.textContent ?? ""))!);
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.click(dialog.getAllByRole("button").find((button) => !/cancel/i.test(button.textContent ?? ""))!);
    await waitFor(() => assert.equal(screen.queryAllByText(/Last active/).length, 2), { timeout: SLOW });
    await waitFor(() => assert.equal(screen.queryByRole("dialog") === null, true), { timeout: SLOW });
    const message = screen.getByRole("alert").textContent ?? "";
    assert.match(message, /1 of 2 devices was not confirmed/);
    assert.doesNotMatch(message, /revocation/);
});
